"""Drive-to-drive library sync engine: compare, plan, execute, verify.

The owner keeps multiple copies of the photo library on different hard drives and
needs certainty that they are identical — plus a safe way to reconcile them when they
drift. Equality is decided by **content** (size + checksum from the prompt-01 index),
never by mtime, because the drives may sit on filesystems with different timestamp
precision (ext4 vs NTFS/exFAT).

Follows the project's plan/execute split: :func:`compare` and :func:`plan` are pure
(no writes); :func:`execute` is the only function that touches destination files.
Every copy lands via a temp file that is fsynced, re-hashed against the source digest,
and only then atomically renamed into place — a failed verify never disturbs the
existing destination file. Nothing is ever hard-deleted: mirror-mode removals are routed
through the managed trash (:mod:`photorganizer.core.trash`), the same mechanism dedupe and
the cleaners use, so a mirror run is undoable exactly like any other destructive operation.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from photorganizer.core import index, trash
from photorganizer.core.index import CancellableToken, IndexDB, IndexEntry
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import OperationResult

logger = logging.getLogger(__name__)

#: Suffix for in-flight copies. Files with this suffix are never valid library
#: content; execute() removes any leftovers from interrupted runs before starting.
_TMP_SUFFIX: Final = ".psync-tmp"

#: How every relative path in a diff is classified.
DiffStatus = Literal[
    "identical", "missing_in_b", "missing_in_a", "mismatch", "corrupt_a", "corrupt_b"
]

SyncMode = Literal["mirror", "additive"]

#: Per-file decision supplied by the caller for mismatches/corruption.
Resolution = Literal["keep_a", "keep_b", "skip"]

#: What execute() will do for one plan item.
SyncAction = Literal["copy", "overwrite", "quarantine", "needs_decision", "skip"]


class InsufficientSpaceError(RuntimeError):
    """The destination drive lacks the free space the plan requires."""


class _VerifyFailed(Exception):
    """Copied bytes did not hash to the source digest."""


# --- Diff models ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FileState:
    """One side's on-disk state for a relative path, as recorded by the index.

    For a file flagged corrupt by verify, ``digest`` is the *actual* (bad) digest of
    the bytes currently on disk, not the stored good one — so a plan that copies this
    file verifies against what will really be read.
    """

    size: int
    mtime_ns: int
    digest: bytes


@dataclass(frozen=True, slots=True)
class DiffEntry:
    """Classification of a single relative path across two library roots."""

    relative_path: str
    status: DiffStatus
    a: FileState | None
    b: FileState | None


@dataclass(frozen=True, slots=True)
class CaseConflict:
    """Paths that differ only by letter case — unsafe on case-insensitive drives.

    Copying both variants to an NTFS/exFAT destination would silently clobber one, so
    the plan excludes them and the caller must rename manually.
    """

    variants: tuple[str, ...]
    in_a: tuple[str, ...]
    in_b: tuple[str, ...]


@dataclass(slots=True)
class LibraryDiff:
    """Typed diff between two library roots, produced by :func:`compare`.

    Carries sizes, hashes and mtimes so a UI can render a review table and
    :func:`plan` can act without re-reading either disk. ``complete`` is False when
    the compare was cancelled mid-way — an incomplete diff must not be planned from,
    because it silently understates the differences.
    """

    root_a: Path
    root_b: Path
    entries: list[DiffEntry] = field(default_factory=list)
    case_conflicts: list[CaseConflict] = field(default_factory=list)
    complete: bool = True

    def by_status(self, status: DiffStatus) -> list[DiffEntry]:
        """All entries with the given classification."""
        return [e for e in self.entries if e.status == status]

    @property
    def counts(self) -> dict[DiffStatus, int]:
        """Entry count per classification (zero-count classes included)."""
        result: dict[DiffStatus, int] = {
            "identical": 0,
            "missing_in_b": 0,
            "missing_in_a": 0,
            "mismatch": 0,
            "corrupt_a": 0,
            "corrupt_b": 0,
        }
        for entry in self.entries:
            result[entry.status] += 1
        return result

    @property
    def is_identical(self) -> bool:
        """True iff the compare completed and found no differences of any kind."""
        return (
            self.complete
            and not self.case_conflicts
            and all(e.status == "identical" for e in self.entries)
        )


# --- Plan models ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SyncPlanItem:
    """A single intended sync operation, produced by :func:`plan`.

    ``copy``/``overwrite`` items carry the source's digest so execute can verify the
    copied bytes without consulting the index again. ``needs_decision`` items have no
    roots — they are inert until the caller re-plans with a resolution.
    """

    relative_path: str
    action: SyncAction
    source_root: Path | None
    dest_root: Path | None
    size: int
    expected_digest: bytes | None
    reason: DiffStatus
    resolution: Resolution | None = None


@dataclass(slots=True)
class SyncPlan:
    """The full set of operations to reconcile two roots, produced by :func:`plan`."""

    mode: SyncMode
    root_a: Path
    root_b: Path
    items: list[SyncPlanItem] = field(default_factory=list)
    case_conflicts: list[CaseConflict] = field(default_factory=list)

    @property
    def needs_decision(self) -> list[SyncPlanItem]:
        """Items awaiting a per-file resolution from the caller."""
        return [i for i in self.items if i.action == "needs_decision"]

    @property
    def total_copy_bytes(self) -> int:
        """Bytes that execute() will write (copies and overwrites)."""
        return sum(i.size for i in self.items if i.action in ("copy", "overwrite"))

    def bytes_into(self, root: Path) -> int:
        """Bytes the plan will write under the given root."""
        return sum(
            i.size for i in self.items if i.action in ("copy", "overwrite") and i.dest_root == root
        )


# --- Report models ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FailedSync:
    """A single plan item that could not be executed."""

    relative_path: str
    error: str


@dataclass(slots=True)
class SyncReport:
    """Outcome of :func:`execute`."""

    copied: int = 0
    overwritten: int = 0
    quarantined: int = 0
    skipped: int = 0
    needs_decision: int = 0
    failed: int = 0
    total_bytes: int = 0
    cancelled: bool = False
    duration_seconds: float = 0.0
    failed_files: list[FailedSync] = field(default_factory=list)
    quarantine_dir: Path | None = None


@dataclass(slots=True)
class VerifyIdenticalReport:
    """Outcome of :func:`verify_identical` — the "are my backups the same?" answer.

    ``is_identical`` is True **iff** the two trees are content-identical: every
    difference list is empty and the underlying compare ran to completion.
    """

    identical: int = 0
    missing_in_a: list[str] = field(default_factory=list)
    missing_in_b: list[str] = field(default_factory=list)
    mismatched: list[str] = field(default_factory=list)
    corrupt_a: list[str] = field(default_factory=list)
    corrupt_b: list[str] = field(default_factory=list)
    case_conflicts: list[CaseConflict] = field(default_factory=list)
    complete: bool = True
    duration_seconds: float = 0.0

    @property
    def is_identical(self) -> bool:
        return (
            self.complete
            and not self.missing_in_a
            and not self.missing_in_b
            and not self.mismatched
            and not self.corrupt_a
            and not self.corrupt_b
        )


# --- Compare ---------------------------------------------------------------------------


def _load_entries(root: Path) -> dict[str, IndexEntry]:
    with IndexDB(root) as db:
        return {e.relative_path: e for e in db.get_all_entries()}


def _state_from(entry: IndexEntry | None, actual_digest: bytes | None) -> FileState | None:
    if entry is None:
        return None
    return FileState(
        size=entry.size,
        mtime_ns=entry.mtime_ns,
        digest=actual_digest if actual_digest is not None else entry.digest,
    )


def _find_case_conflicts(paths_a: set[str], paths_b: set[str]) -> list[CaseConflict]:
    """Group paths that collide when case is folded (unsafe on NTFS/exFAT)."""
    by_fold: dict[str, set[str]] = {}
    for rel in paths_a | paths_b:
        by_fold.setdefault(rel.casefold(), set()).add(rel)

    conflicts = []
    for variants in by_fold.values():
        if len(variants) > 1:
            ordered = tuple(sorted(variants))
            conflicts.append(
                CaseConflict(
                    variants=ordered,
                    in_a=tuple(v for v in ordered if v in paths_a),
                    in_b=tuple(v for v in ordered if v in paths_b),
                )
            )
    conflicts.sort(key=lambda c: c.variants)
    return conflicts


def compare(
    root_a: Path,
    root_b: Path,
    *,
    deep_verify: bool = False,
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> LibraryDiff:
    """Compare two library roots by content and classify every relative path.

    Both indexes are brought up to date first — comparing stale indexes silently
    lies. With ``deep_verify=True`` every indexed file is additionally re-hashed
    (prompt 01's bitrot check), which is the only way silent corruption can surface
    as ``corrupt_a``/``corrupt_b``; without it, a corrupted file whose index entry
    still holds the old digest classifies as ``identical``. A file flagged corrupt on
    *both* sides is classified ``corrupt_a`` — neither side is a safe repair source,
    so any resolution copies whatever bytes are currently on the other disk.

    For more than two drives, call :func:`compare_many`.
    """
    token = is_cancelled if is_cancelled is not None else index._null_token

    for root in (root_a, root_b):
        log_and_report(logger, progress, logging.INFO, f"Refreshing index: {root}")
        index.update(root, progress=progress, is_cancelled=token)

    corrupt_a: dict[str, bytes] = {}
    corrupt_b: dict[str, bytes] = {}
    if deep_verify and not token.is_cancelled():
        for root, target in ((root_a, corrupt_a), (root_b, corrupt_b)):
            log_and_report(logger, progress, logging.INFO, f"Deep-verifying: {root}")
            verify_report = index.verify(root, progress=progress, is_cancelled=token)
            target.update({c.relative_path: c.actual_digest for c in verify_report.corrupted_files})

    entries_a = _load_entries(root_a)
    entries_b = _load_entries(root_b)

    diff = LibraryDiff(root_a=root_a, root_b=root_b, complete=not token.is_cancelled())
    diff.case_conflicts = _find_case_conflicts(set(entries_a), set(entries_b))

    for rel in sorted(set(entries_a) | set(entries_b)):
        ea = entries_a.get(rel)
        eb = entries_b.get(rel)

        status: DiffStatus
        if rel in corrupt_a:
            status = "corrupt_a"
        elif rel in corrupt_b:
            status = "corrupt_b"
        elif ea is not None and eb is None:
            status = "missing_in_b"
        elif eb is not None and ea is None:
            status = "missing_in_a"
        else:
            assert ea is not None and eb is not None
            status = "identical" if ea.digest == eb.digest else "mismatch"

        diff.entries.append(
            DiffEntry(
                relative_path=rel,
                status=status,
                a=_state_from(ea, corrupt_a.get(rel)),
                b=_state_from(eb, corrupt_b.get(rel)),
            )
        )

    if not diff.complete:
        log_and_report(logger, progress, logging.WARNING, "Compare cancelled — diff is incomplete")
    return diff


def compare_many(
    reference: Path,
    others: Sequence[Path],
    *,
    deep_verify: bool = False,
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> list[LibraryDiff]:
    """Compare a reference root pairwise against each other root (N-drive support)."""
    return [
        compare(
            reference, other, deep_verify=deep_verify, progress=progress, is_cancelled=is_cancelled
        )
        for other in others
    ]


# --- Plan ---------------------------------------------------------------------------------


def _transfer_item(
    entry: DiffEntry,
    state: FileState,
    source_root: Path,
    dest_root: Path,
    *,
    overwrite: bool,
    resolution: Resolution | None = None,
) -> SyncPlanItem:
    """Build a copy/overwrite item, downgrading zero-byte sources to a reported skip."""
    if state.size == 0:
        return SyncPlanItem(
            relative_path=entry.relative_path,
            action="skip",
            source_root=None,
            dest_root=None,
            size=0,
            expected_digest=None,
            reason=entry.status,
            resolution=resolution,
        )
    return SyncPlanItem(
        relative_path=entry.relative_path,
        action="overwrite" if overwrite else "copy",
        source_root=source_root,
        dest_root=dest_root,
        size=state.size,
        expected_digest=state.digest,
        reason=entry.status,
        resolution=resolution,
    )


def _inert_item(
    entry: DiffEntry, action: SyncAction, resolution: Resolution | None = None
) -> SyncPlanItem:
    return SyncPlanItem(
        relative_path=entry.relative_path,
        action=action,
        source_root=None,
        dest_root=None,
        size=0,
        expected_digest=None,
        reason=entry.status,
        resolution=resolution,
    )


def _resolve_item(
    entry: DiffEntry, resolution: Resolution | None, root_a: Path, root_b: Path
) -> SyncPlanItem:
    """Apply a caller-supplied resolution to a mismatch/corruption entry.

    ``keep_a`` means A's current bytes win (copied/overwritten onto B), ``keep_b`` the
    reverse. Without a resolution the entry stays ``needs_decision`` — corruption and
    divergence are never auto-resolved in additive mode.
    """
    if resolution is None:
        return _inert_item(entry, "needs_decision")
    if resolution == "skip":
        return _inert_item(entry, "skip", resolution)

    if resolution == "keep_a":
        winner, loser_root, source_root = entry.a, root_b, root_a
        overwrite = entry.b is not None
    else:
        winner, loser_root, source_root = entry.b, root_a, root_b
        overwrite = entry.a is not None
    if winner is None:
        raise ValueError(
            f"Resolution {resolution!r} impossible for {entry.relative_path}: "
            f"file does not exist on that side"
        )
    return _transfer_item(
        entry, winner, source_root, loser_root, overwrite=overwrite, resolution=resolution
    )


def plan(
    diff: LibraryDiff,
    mode: SyncMode = "additive",
    *,
    allow_delete: bool = False,
    resolutions: Mapping[str, Resolution] | None = None,
) -> SyncPlan:
    """Turn a diff into an executable sync plan. Pure — touches no files.

    ``mirror`` makes B an exact copy of A: missing files are copied to B, mismatches
    and corruption on B are overwritten from A, and B-only files are quarantined
    (never deleted) when ``allow_delete=True``. A file corrupt on *A* is the one case
    mirror does not auto-resolve — A is authoritative but its bytes are bad, so it
    needs an explicit resolution (``keep_b`` repairs A from B).

    ``additive`` (default) copies missing files in both directions and touches
    nothing that exists; mismatches and corruption become ``needs_decision`` unless a
    per-file resolution is supplied.

    Paths involved in case conflicts are excluded from execution and carried on the
    plan for display. Zero-byte sources are reported as skips, never copied.
    """
    if not diff.complete:
        raise ValueError("Cannot plan from an incomplete (cancelled) diff; re-run compare()")

    res = dict(resolutions or {})
    known = {e.relative_path for e in diff.entries}
    unknown = set(res) - known
    if unknown:
        raise ValueError(f"Resolutions reference unknown paths: {sorted(unknown)}")

    conflicted = {v for c in diff.case_conflicts for v in c.variants}
    result = SyncPlan(
        mode=mode, root_a=diff.root_a, root_b=diff.root_b, case_conflicts=diff.case_conflicts
    )

    for entry in diff.entries:
        if entry.status == "identical" or entry.relative_path in conflicted:
            continue
        resolution = res.get(entry.relative_path)

        if entry.status == "missing_in_b":
            assert entry.a is not None
            item = _transfer_item(entry, entry.a, diff.root_a, diff.root_b, overwrite=False)
        elif entry.status == "missing_in_a":
            if mode == "additive":
                assert entry.b is not None
                item = _transfer_item(entry, entry.b, diff.root_b, diff.root_a, overwrite=False)
            elif allow_delete:
                assert entry.b is not None
                item = SyncPlanItem(
                    relative_path=entry.relative_path,
                    action="quarantine",
                    source_root=diff.root_b,
                    dest_root=diff.root_b,
                    size=entry.b.size,
                    expected_digest=None,
                    reason=entry.status,
                )
            else:
                item = _inert_item(entry, "skip")
        elif mode == "mirror" and entry.status in ("mismatch", "corrupt_b"):
            # A is authoritative and its bytes are good — overwrite B, no decision needed.
            assert entry.a is not None
            item = _transfer_item(entry, entry.a, diff.root_a, diff.root_b, overwrite=True)
        else:
            # mismatch/corruption needing a decision (all of additive, corrupt_a in mirror).
            item = _resolve_item(entry, resolution, diff.root_a, diff.root_b)

        result.items.append(item)

    return result


# --- Execute ---------------------------------------------------------------------------


def _cleanup_stale_tmp(root: Path) -> int:
    """Remove leftover ``.psync-tmp`` files from a previously interrupted run."""
    removed = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.endswith(_TMP_SUFFIX):
                with contextlib.suppress(OSError):
                    (Path(dirpath) / name).unlink()
                    removed += 1
    return removed


def _check_free_space(sync_plan: SyncPlan) -> None:
    """Fail early if any destination lacks room for the bytes headed its way."""
    for root in (sync_plan.root_a, sync_plan.root_b):
        needed = sync_plan.bytes_into(root)
        if needed == 0:
            continue
        free = shutil.disk_usage(root).free
        if free < needed:
            raise InsufficientSpaceError(
                f"Not enough free space on {root}: plan needs "
                f"{needed:,} bytes but only {free:,} are free"
            )


def _fsync_dir(path: Path) -> None:
    """Best-effort fsync of a directory (may be unsupported on FAT-family mounts)."""
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _copy_verified(
    source: Path, dest: Path, expected_digest: bytes, token: CancellableToken
) -> None:
    """Copy source→dest via a temp file: write, fsync, re-hash, atomic rename.

    The re-hash reads the copied bytes back from disk and compares against the
    source's digest, so a stale plan (source changed since compare) or a bad write
    fails loudly instead of installing wrong bytes. On any failure the temp file is
    removed and an existing destination file is left untouched.
    """
    tmp = dest.with_name(dest.name + _TMP_SUFFIX)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        src_stat = source.stat()
        with source.open("rb") as fsrc, tmp.open("wb") as fdst:
            while True:
                if token.is_cancelled():
                    raise index._Cancelled()
                chunk = fsrc.read(index._CHUNK_SIZE)
                if not chunk:
                    break
                fdst.write(chunk)
            fdst.flush()
            os.fsync(fdst.fileno())

        actual = index._hash_file(tmp, token)
        if actual != expected_digest:
            raise _VerifyFailed(
                f"Verification failed for {source.name}: copied bytes do not match the "
                f"source checksum recorded at compare time (source changed or write error). "
                f"Destination untouched; re-run compare + sync."
            )

        # Preserve the source timestamp; best effort (exFAT truncates precision).
        with contextlib.suppress(OSError):
            os.utime(tmp, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))

        tmp.replace(dest)
        _fsync_dir(dest.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def execute(
    sync_plan: SyncPlan,
    *,
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> SyncReport:
    """Execute a sync plan. The only function in this module that writes files.

    Safety ordering per file: temp copy → fsync → re-hash against source digest →
    atomic rename. The destination's index is updated as files land so a post-sync
    verify does not re-hash everything. Quarantine moves (mirror mode) go through the
    managed trash as one ``sync-quarantine`` operation — nothing is hard-deleted, and the
    run is undoable like any other destructive operation.

    Free space is checked against the plan before any file is touched
    (:class:`InsufficientSpaceError`). Cancellation between (or during) files leaves
    both libraries valid: completed files are complete, and the in-flight temp file
    is removed. Per-file errors (disk full mid-run, unreadable source, names invalid
    on the destination filesystem) are recorded and the run continues; re-running
    compare + plan + execute finishes the remainder.
    """
    token = is_cancelled if is_cancelled is not None else index._null_token
    report = SyncReport()
    start = time.time()

    for root in (sync_plan.root_a, sync_plan.root_b):
        removed = _cleanup_stale_tmp(root)
        if removed:
            log_and_report(
                logger,
                progress,
                logging.INFO,
                f"Removed {removed} leftover temp file(s) from an interrupted sync in {root}",
            )

    _check_free_space(sync_plan)

    for item in sync_plan.items:
        if item.action == "skip":
            report.skipped += 1
        elif item.action == "needs_decision":
            report.needs_decision += 1
    if report.needs_decision:
        log_and_report(
            logger,
            progress,
            logging.WARNING,
            f"{report.needs_decision} file(s) need a decision (mismatch/corruption) and "
            f"were not touched — re-plan with per-file resolutions",
        )

    actionable = [i for i in sync_plan.items if i.action in ("copy", "overwrite", "quarantine")]
    progress.on_start(len(actionable), sync_plan.total_copy_bytes)

    with contextlib.ExitStack() as stack:
        dbs: dict[Path, IndexDB] = {}

        def db_for(root: Path) -> IndexDB:
            if root not in dbs:
                index._ensure_index_dir(root)
                dbs[root] = stack.enter_context(IndexDB(root))
            return dbs[root]

        # Quarantine is trashed as one batch operation up front (rather than per-item
        # inside the loop below) so a mirror run produces a single undoable trash
        # operation instead of one per file.
        quarantine_items = [i for i in sync_plan.items if i.action == "quarantine"]
        quarantined_ok: set[Path] = set()
        quarantine_op_dir: Path | None = None
        if quarantine_items and not token.is_cancelled():
            source_root = quarantine_items[0].source_root
            assert source_root is not None
            source_db = db_for(source_root)
            digest_by_rel = {e.relative_path: e.digest.hex() for e in source_db.get_all_entries()}

            def _known_digest(path: Path, root: Path = source_root) -> str | None:
                return digest_by_rel.get(path.relative_to(root).as_posix())

            manifest = trash.trash(
                source_root,
                "sync-quarantine",
                [source_root / i.relative_path for i in quarantine_items],
                index_lookup=_known_digest,
                reporter=progress,
            )
            for tf in manifest.files:
                if tf.status != "trashed":
                    continue
                quarantined_ok.add(tf.original_path)
                source_db.remove(tf.original_path.relative_to(source_root).as_posix())
            source_db.commit()
            if quarantined_ok:
                quarantine_op_dir = manifest.operation_dir

        for item in actionable:
            if token.is_cancelled():
                report.cancelled = True
                break

            try:
                if item.action == "quarantine":
                    assert item.source_root is not None
                    victim = item.source_root / item.relative_path
                    if victim in quarantined_ok:
                        report.quarantined += 1
                        report.quarantine_dir = quarantine_op_dir
                    else:
                        report.failed += 1
                        report.failed_files.append(
                            FailedSync(relative_path=item.relative_path, error="failed to trash")
                        )
                else:
                    assert item.source_root is not None and item.dest_root is not None
                    assert item.expected_digest is not None
                    source = item.source_root / item.relative_path
                    dest = item.dest_root / item.relative_path
                    _copy_verified(source, dest, item.expected_digest, token)

                    dest_stat = dest.stat()
                    now = datetime.now(UTC)
                    db = db_for(item.dest_root)
                    db.upsert(
                        IndexEntry(
                            relative_path=item.relative_path,
                            size=dest_stat.st_size,
                            mtime_ns=dest_stat.st_mtime_ns,
                            hash_algo=index._HASH_ALGORITHM,
                            digest=item.expected_digest,
                            hashed_at=now,
                            verified_at=now,
                        )
                    )
                    db.commit()

                    if item.action == "copy":
                        report.copied += 1
                    else:
                        report.overwritten += 1
                    report.total_bytes += item.size
                    progress.on_file(dest, item.size)
            except index._Cancelled:
                report.cancelled = True
                break
            except (OSError, _VerifyFailed) as exc:
                report.failed += 1
                report.failed_files.append(
                    FailedSync(relative_path=item.relative_path, error=str(exc))
                )
                log_and_report(
                    logger,
                    progress,
                    logging.WARNING,
                    f"Sync failed for {item.relative_path}: {exc}",
                )

    report.duration_seconds = time.time() - start
    if report.cancelled:
        log_and_report(
            logger,
            progress,
            logging.WARNING,
            "Sync cancelled — completed files are intact; re-run to finish the remainder",
        )
    progress.on_done(
        OperationResult(
            processed=report.copied + report.overwritten + report.quarantined,
            skipped=report.skipped + report.needs_decision,
            failed=report.failed,
            total_bytes=report.total_bytes,
            duration_seconds=report.duration_seconds,
            failed_files=[Path(f.relative_path) for f in report.failed_files],
        )
    )
    return report


# --- Verify ---------------------------------------------------------------------------


def verify_identical(
    root_a: Path,
    root_b: Path,
    *,
    deep_verify: bool = False,
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> VerifyIdenticalReport:
    """Answer "are my two backups really the same?" with a typed report.

    Refreshes both indexes and compares by content. The report's ``is_identical`` is
    True **iff** the trees are content-identical. ``deep_verify=True`` additionally
    re-hashes every file (bitrot check) — slower, but the strongest guarantee.
    """
    start = time.time()
    diff = compare(
        root_a, root_b, deep_verify=deep_verify, progress=progress, is_cancelled=is_cancelled
    )

    report = VerifyIdenticalReport(complete=diff.complete, case_conflicts=diff.case_conflicts)
    for entry in diff.entries:
        if entry.status == "identical":
            report.identical += 1
        elif entry.status == "missing_in_a":
            report.missing_in_a.append(entry.relative_path)
        elif entry.status == "missing_in_b":
            report.missing_in_b.append(entry.relative_path)
        elif entry.status == "mismatch":
            report.mismatched.append(entry.relative_path)
        elif entry.status == "corrupt_a":
            report.corrupt_a.append(entry.relative_path)
        else:
            report.corrupt_b.append(entry.relative_path)
    report.duration_seconds = time.time() - start

    if report.is_identical:
        log_and_report(
            logger,
            progress,
            logging.INFO,
            f"Libraries are identical: {report.identical} file(s) match by content",
        )
    else:
        differences = (
            len(report.missing_in_a)
            + len(report.missing_in_b)
            + len(report.mismatched)
            + len(report.corrupt_a)
            + len(report.corrupt_b)
        )
        log_and_report(
            logger,
            progress,
            logging.WARNING,
            f"Libraries DIFFER: {differences} difference(s) "
            f"({len(report.missing_in_a)} missing in A, {len(report.missing_in_b)} missing "
            f"in B, {len(report.mismatched)} mismatched, "
            f"{len(report.corrupt_a) + len(report.corrupt_b)} corrupt)",
        )
    return report
