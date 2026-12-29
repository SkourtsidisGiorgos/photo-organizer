"""Drive-to-drive library sync engine: compare, plan, execute, verify.

The owner keeps multiple copies of the photo library on different hard drives and
needs certainty that they are identical — plus a safe way to reconcile them when they
drift. Equality is decided by **content** (size + checksum from the prompt-01 index),
never by mtime, because the drives may sit on filesystems with different timestamp
precision (ext4 vs NTFS/exFAT).

Follows the project's plan/execute split: :func:`compare` and :func:`plan` never touch a photo;
:func:`execute` is the only function that does. Every copy goes through
:func:`photorganizer.core.fileops.copy_verified`, and nothing is ever hard-deleted: files a
mirror run removes, and old versions it overwrites, go to the managed trash
(:mod:`photorganizer.core.trash`), so a sync is undoable like any other destructive operation.

The purpose of all this is to survive a failing disk, so the engine is built around one rule:
**absence of evidence is not evidence of absence.** A file or folder that can't be read is
``unreadable`` — never "missing", never "identical", and never a reason to remove or overwrite
the other drive's copy. A plan that looks like a mistake (an empty source, mass removal, a
mirror running backwards) lists its :attr:`~SyncPlan.risks`, and :func:`execute` refuses it
until the caller explicitly accepts them.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal, get_args

from photorganizer.core import disks, history, index, library, phone, trash
from photorganizer.core.busy import one_at_a_time
from photorganizer.core.fileops import (
    LandedFiles,
    VerifyFailedError,
    check_free_space,
    copy_verified,
)
from photorganizer.core.index import CancellableToken, IndexDB, IndexEntry
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import MediaKind, OperationResult

logger = logging.getLogger(__name__)

#: Suffix for in-flight copies. Files with this suffix are never valid library
#: content; execute() removes any leftovers from interrupted runs before starting.
_TMP_SUFFIX: Final = ".psync-tmp"

#: How every relative path in a diff is classified.
#:
#: * ``moved`` — the same content on both drives under a different path (re-foldered/renamed);
#: * ``deleted_in_a``/``deleted_in_b`` — on one drive only because the user cleaned or
#:   deduplicated it away on the other, as opposed to a copy that never happened;
#: * ``unreadable`` — exists on at least one side but can't be read there.
DiffStatus = Literal[
    "identical",
    "missing_in_b",
    "missing_in_a",
    "mismatch",
    "corrupt_a",
    "corrupt_b",
    "unreadable",
    "moved",
    "deleted_in_a",
    "deleted_in_b",
]

SyncMode = Literal["mirror", "additive"]

#: Per-file decision supplied by the caller: which drive is right about this file. For a moved
#: file that means whose location wins; for a deleted one, whether the deletion does.
Resolution = Literal["keep_a", "keep_b", "skip"]

#: Whose folder arrangement wins for *all* moved files.
Layout = Literal["keep_a", "keep_b"]

#: What to do with *all* files deleted on one drive only: remove them from the other drive too,
#: or bring them back.
DeletionPolicy = Literal["apply", "restore"]

#: What execute() will do for one plan item.
SyncAction = Literal["copy", "overwrite", "move", "quarantine", "needs_decision", "skip"]

#: Removing at least this many files *and* this share of B is treated as a likely mistake.
_MASS_REMOVAL_MIN_FILES: Final = 20
_MASS_REMOVAL_FRACTION: Final = 0.10


class SyncRootError(ValueError):
    """The two roots can't be synced with each other (same folder, nested, or not there)."""


class RiskyPlanError(RuntimeError):
    """The plan looks like a mistake and the caller has not accepted :attr:`risks`."""

    def __init__(self, risks: Sequence[str]) -> None:
        super().__init__(" ".join(risks))
        self.risks = list(risks)


class _ChangedSinceCompareError(Exception):
    """A file is no longer what the plan was made for."""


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
    """Classification of a single relative path across two library roots.

    ``a``/``b`` are ``None`` when the file is absent *or unreadable* on that side.
    """

    relative_path: str
    status: DiffStatus
    a: FileState | None
    b: FileState | None
    #: For ``moved`` entries, where the file is on B (``relative_path`` is where it is on A).
    path_in_b: str | None = None
    #: For ``unreadable`` entries, which side(s) could not be read: ``"A"``, ``"B"``, ``"AB"``.
    unreadable_on: str = ""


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
    #: Files that came in later are not in here.
    compared_at: datetime | None = None
    #: Folders that could not be listed. Files below them are missing from ``entries`` unless
    #: the other drive has them, so an empty-looking diff can still be hiding something.
    unreadable_dirs_a: list[str] = field(default_factory=list)
    unreadable_dirs_b: list[str] = field(default_factory=list)
    #: A was last mirrored *from* B, so mirroring A onto B would run backwards.
    mirrors_backwards: bool = False

    def by_status(self, status: DiffStatus) -> list[DiffEntry]:
        """All entries with the given classification."""
        return [e for e in self.entries if e.status == status]

    @property
    def counts(self) -> dict[DiffStatus, int]:
        """Entry count per classification (zero-count classes included)."""
        result: dict[DiffStatus, int] = dict.fromkeys(get_args(DiffStatus), 0)
        for entry in self.entries:
            result[entry.status] += 1
        return result

    @property
    def is_identical(self) -> bool:
        """True iff everything on both drives was read and is the same, path for path."""
        return (
            self.complete
            and not self.case_conflicts
            and not self.unreadable_dirs_a
            and not self.unreadable_dirs_b
            and all(e.status == "identical" for e in self.entries)
        )


# --- Plan models ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SyncPlanItem:
    """A single intended sync operation, produced by :func:`plan`.

    ``copy``/``overwrite`` items carry the source's digest so execute can verify the
    copied bytes without consulting the index again. ``needs_decision`` items have no
    roots — they are inert until the caller re-plans with a resolution.

    ``replaces`` is the file an overwrite, move or quarantine displaces, as seen by compare;
    execute refuses to touch it if it has changed since. ``move`` items rename
    ``moved_from`` to ``relative_path`` within ``dest_root``.
    """

    relative_path: str
    action: SyncAction
    source_root: Path | None
    dest_root: Path | None
    size: int
    expected_digest: bytes | None
    reason: DiffStatus
    resolution: Resolution | None = None
    replaces: FileState | None = None
    moved_from: str | None = None


@dataclass(slots=True)
class SyncPlan:
    """The full set of operations to reconcile two roots, produced by :func:`plan`."""

    mode: SyncMode
    root_a: Path
    root_b: Path
    items: list[SyncPlanItem] = field(default_factory=list)
    case_conflicts: list[CaseConflict] = field(default_factory=list)
    #: Plain-language reasons this plan may be a mistake. Non-empty means :func:`execute`
    #: refuses to run it without ``accept_risks=True``.
    risks: list[str] = field(default_factory=list)
    #: See :attr:`LibraryDiff.compared_at`.
    compared_at: datetime | None = None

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
    moved: int = 0
    quarantined: int = 0
    skipped: int = 0
    needs_decision: int = 0
    failed: int = 0
    total_bytes: int = 0
    cancelled: bool = False
    duration_seconds: float = 0.0
    failed_files: list[FailedSync] = field(default_factory=list)
    #: Files left alone because one side can't be read. The drives still differ on these.
    unreadable: int = 0
    quarantine_dir: Path | None = None
    #: ``(library root, operation id)`` of every trash operation this run created.
    trash_operations: list[tuple[Path, str]] = field(default_factory=list)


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
    #: Files and folders (the latter with a trailing ``/``) that could not be read.
    unreadable: list[str] = field(default_factory=list)
    #: ``(path on A, path on B)`` of files both drives have, in different places.
    moved: list[tuple[str, str]] = field(default_factory=list)
    deleted_in_a: list[str] = field(default_factory=list)
    deleted_in_b: list[str] = field(default_factory=list)
    case_conflicts: list[CaseConflict] = field(default_factory=list)
    complete: bool = True
    duration_seconds: float = 0.0

    @property
    def difference_count(self) -> int:
        """How many paths are not confirmed identical."""
        return sum(
            len(paths)
            for paths in (
                self.missing_in_a,
                self.missing_in_b,
                self.mismatched,
                self.corrupt_a,
                self.corrupt_b,
                self.unreadable,
                self.moved,
                self.deleted_in_a,
                self.deleted_in_b,
                self.case_conflicts,
            )
        )

    @property
    def is_identical(self) -> bool:
        return self.complete and self.difference_count == 0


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
    """Group paths that collide when case is folded (unsafe on NTFS/exFAT).

    If both drives already hold the same set of variants there is nothing to clobber.
    """
    by_fold: dict[str, set[str]] = {}
    for rel in paths_a | paths_b:
        by_fold.setdefault(rel.casefold(), set()).add(rel)

    conflicts = []
    for variants in by_fold.values():
        if len(variants) > 1 and variants & paths_a != variants & paths_b:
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


def _check_roots(root_a: Path, root_b: Path) -> None:
    """Refuse pairs that can't be two independent copies of a library."""
    for root in (root_a, root_b):
        if not root.is_dir():
            raise SyncRootError(f"Not a folder: {root} — is the drive connected?")
    if root_a.samefile(root_b):
        raise SyncRootError(
            f"{root_a} and {root_b} are the same folder. Comparing it with itself would always "
            f"say 'identical' without there being a second copy."
        )
    a, b = root_a.resolve(), root_b.resolve()
    if a.is_relative_to(b) or b.is_relative_to(a):
        raise SyncRootError(f"One folder is inside the other: {root_a} and {root_b}")


@dataclass(slots=True)
class _Side:
    """Everything compare() learned about one library."""

    root: Path
    entries: dict[str, IndexEntry] = field(default_factory=dict)
    corrupt: dict[str, bytes] = field(default_factory=dict)
    unreadable_files: set[str] = field(default_factory=set)
    unreadable_dirs: list[str] = field(default_factory=list)

    def is_unreadable(self, rel: str) -> bool:
        return rel in self.unreadable_files or any(
            rel.startswith(f"{folder}/") for folder in self.unreadable_dirs
        )

    def state(self, rel: str) -> FileState | None:
        if self.is_unreadable(rel):
            return None
        return _state_from(self.entries.get(rel), self.corrupt.get(rel))


class _StopTogether:
    """Cancels two jobs that run side by side: on request, or because one of them failed."""

    def __init__(self, requested: CancellableToken) -> None:
        self._requested = requested
        self._failed = threading.Event()

    def fail(self) -> None:
        self._failed.set()

    def is_cancelled(self) -> bool:
        return self._failed.is_set() or self._requested.is_cancelled()


class _SharedProgress:
    """Shows two jobs that run side by side as one: totals added up, reported once."""

    def __init__(self, target: ProgressReporter) -> None:
        self._target = target
        self._lock = threading.Lock()
        self._starts: list[tuple[int, int]] = []
        self._early: list[tuple[Path, int]] = []
        self._results: list[OperationResult] = []

    def on_start(self, total_files: int, total_bytes: int) -> None:
        with self._lock:
            self._starts.append((total_files, total_bytes))
            if len(self._starts) == 2:
                (files_a, bytes_a), (files_b, bytes_b) = self._starts
                self._target.on_start(files_a + files_b, bytes_a + bytes_b)
                for path, size in self._early:
                    self._target.on_file(path, size)

    def on_file(self, path: Path, bytes_done: int) -> None:
        with self._lock:
            if len(self._starts) < 2:  # the other job is still counting its files
                self._early.append((path, bytes_done))
            else:
                self._target.on_file(path, bytes_done)

    def on_log(self, level: int, message: str) -> None:
        with self._lock:
            self._target.on_log(level, message)

    def on_done(self, result: OperationResult) -> None:
        with self._lock:
            self._results.append(result)
            if len(self._results) == 2:
                a, b = self._results
                self._target.on_done(
                    OperationResult(
                        processed=a.processed + b.processed,
                        skipped=a.skipped + b.skipped,
                        failed=a.failed + b.failed,
                        total_bytes=a.total_bytes + b.total_bytes,
                        duration_seconds=max(a.duration_seconds, b.duration_seconds),
                        failed_files=a.failed_files + b.failed_files,
                    )
                )


def _on_both(
    job: Callable[[_Side, ProgressReporter, CancellableToken], None],
    sides: tuple[_Side, _Side],
    *,
    progress: ProgressReporter,
    token: CancellableToken,
    together: bool,
) -> None:
    """Run ``job`` for each library, at the same time if they are on different disks."""
    if not together:
        for side in sides:
            job(side, progress, token)
        return

    stop = _StopTogether(token)
    shared = _SharedProgress(progress)

    def run(side: _Side) -> None:
        try:
            job(side, shared, stop)
        except BaseException:
            stop.fail()  # no point in reading the other drive for another hour
            raise

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="compare") as pool:
        # Each thread with a context of its own, so that both belong to this job (see `busy`).
        running = [pool.submit(copy_context().run, run, side) for side in sides]
        try:
            for future in running:
                future.result()
        except BaseException:  # including Ctrl+C, which only the main thread sees
            stop.fail()
            raise


def _refresh(side: _Side, progress: ProgressReporter, token: CancellableToken) -> None:
    """Bring one library's index up to date and note what could not be read."""
    log_and_report(logger, progress, logging.INFO, f"Refreshing index: {side.root}")
    report = index.update(side.root, progress=progress, is_cancelled=token)
    side.unreadable_files.update(report.failed_files)
    side.unreadable_dirs = report.unreadable_dirs


def _deep_verify(
    side: _Side,
    progress: ProgressReporter,
    token: CancellableToken,
    *,
    since: timedelta | None = None,
) -> None:
    """Re-hash one library and note which files no longer match their checksum."""
    log_and_report(logger, progress, logging.INFO, f"Deep-verifying: {side.root}")
    report = index.verify(side.root, since=since, progress=progress, is_cancelled=token)
    side.corrupt = {c.relative_path: c.actual_digest for c in report.corrupted_files}
    side.unreadable_files.update(report.unreadable_files)


def _pair_moves(only_a: Iterable[str], only_b: Iterable[str], a: _Side, b: _Side) -> dict[str, str]:
    """Match files that exist under different paths by content: ``{path on A: path on B}``.

    Copies with the same file name are paired first, so re-foldering a set of duplicates maps
    each one to its obvious counterpart.
    """
    candidates: defaultdict[bytes, list[str]] = defaultdict(list)
    for rel in sorted(only_b):
        entry = b.entries[rel]
        if entry.size > 0 and rel not in b.corrupt:
            candidates[entry.digest].append(rel)

    sources = [
        rel
        for rel in sorted(only_a)
        if rel not in a.corrupt and a.entries[rel].digest in candidates
    ]
    moves: dict[str, str] = {}
    for same_name in (True, False):
        for rel in sources:
            if rel in moves:
                continue
            options = candidates[a.entries[rel].digest]
            match = next(
                (
                    c
                    for c in options
                    if not same_name or c.rpartition("/")[2] == rel.rpartition("/")[2]
                ),
                None,
            )
            if match is not None:
                options.remove(match)
                moves[rel] = match
    return moves


@one_at_a_time("a comparison of the drives", "root_a", "root_b")
def compare(
    root_a: Path,
    root_b: Path,
    *,
    deep_verify: bool = False,
    trust_checks_within: timedelta | None = None,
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
    ``trust_checks_within`` leaves out files that were found good that recently, so a deep
    verify that was stopped can go on where it was.

    Raises :class:`SyncRootError` for roots that can't be compared, and ``OSError`` if a root
    itself can't be listed. For more than two drives, call :func:`compare_many`.
    """
    token = is_cancelled if is_cancelled is not None else index._null_token
    _check_roots(root_a, root_b)
    id_a, id_b = library.identify_pair(root_a, root_b)

    same_disk = disks.on_same_disk(root_a, root_b)
    if same_disk:
        log_and_report(
            logger,
            progress,
            logging.WARNING,
            "Both folders are on the same disk. If it fails, both copies are gone.",
        )

    a, b = _Side(root_a), _Side(root_b)
    deep = functools.partial(_deep_verify, since=trust_checks_within)
    for job in (_refresh, deep) if deep_verify else (_refresh,):
        if not token.is_cancelled():
            _on_both(job, (a, b), progress=progress, token=token, together=same_disk is False)
    a.entries, b.entries = _load_entries(root_a), _load_entries(root_b)

    diff = LibraryDiff(
        root_a=root_a,
        root_b=root_b,
        complete=not token.is_cancelled(),
        compared_at=datetime.now(UTC),
        unreadable_dirs_a=a.unreadable_dirs,
        unreadable_dirs_b=b.unreadable_dirs,
        mirrors_backwards=id_a.mirror_of == id_b.library_id,
    )
    paths_a, paths_b = set(a.entries), set(b.entries)
    all_paths = paths_a | paths_b | a.unreadable_files | b.unreadable_files
    diff.case_conflicts = _find_case_conflicts(paths_a, paths_b)
    conflicted = {v for c in diff.case_conflicts for v in c.variants}

    unreadable = {rel for rel in all_paths if a.is_unreadable(rel) or b.is_unreadable(rel)}
    only_a = paths_a - paths_b - unreadable
    only_b = paths_b - paths_a - unreadable
    moves = _pair_moves(only_a - conflicted, only_b - conflicted, a, b)
    moved_away = set(moves.values())
    deleted_a = trash.deleted_files(root_a) if diff.complete else set()
    deleted_b = trash.deleted_files(root_b) if diff.complete else set()

    returned_a: list[tuple[str, str]] = []
    returned_b: list[tuple[str, str]] = []
    for rel in sorted(all_paths - moved_away):
        ea, eb = a.entries.get(rel), b.entries.get(rel)
        path_in_b: str | None = None
        unreadable_on = ""

        status: DiffStatus
        if rel in unreadable:
            status = "unreadable"
            unreadable_on = "A" * a.is_unreadable(rel) + "B" * b.is_unreadable(rel)
        elif rel in a.corrupt:
            status = "corrupt_a"
        elif rel in b.corrupt:
            status = "corrupt_b"
        elif rel in moves:
            status = "moved"
            path_in_b = moves[rel]
        elif eb is None:
            assert ea is not None
            deleted = (rel, ea.digest.hex()) in deleted_b
            status = "deleted_in_b" if deleted else "missing_in_b"
        elif ea is None:
            deleted = (rel, eb.digest.hex()) in deleted_a
            status = "deleted_in_a" if deleted else "missing_in_a"
        else:
            status = "identical" if ea.digest == eb.digest else "mismatch"
            if (key := (rel, ea.digest.hex())) in deleted_a:
                returned_a.append(key)
            if (key := (rel, eb.digest.hex())) in deleted_b:
                returned_b.append(key)

        diff.entries.append(
            DiffEntry(
                relative_path=rel,
                status=status,
                a=a.state(rel),
                b=b.state(path_in_b or rel),
                path_in_b=path_in_b,
                unreadable_on=unreadable_on,
            )
        )

    # Deleted once, but back since: if it disappears again, that is a loss, not a decision.
    trash.forget_deletions(root_a, returned_a)
    trash.forget_deletions(root_b, returned_b)

    unreadable_total = len(unreadable) + len(a.unreadable_dirs) + len(b.unreadable_dirs)
    if unreadable_total:
        log_and_report(
            logger,
            progress,
            logging.ERROR,
            f"{unreadable_total} file(s)/folder(s) could not be read. They will not be synced, "
            f"and the drives can't be called identical. This can be an early sign of a failing "
            f"disk.",
        )
    if not diff.complete:
        log_and_report(logger, progress, logging.WARNING, "Compare cancelled — diff is incomplete")
    elif diff.is_identical and diff.entries:
        _record_sync(root_a, root_b)
        _share_records(root_a, root_b)
    return diff


def _record_sync(root_a: Path, root_b: Path) -> None:
    """Remember when the drives had everything in common, for :mod:`photorganizer.core.care`."""
    try:
        library.record_sync(root_a, root_b)
    except OSError as exc:  # only a reminder will come too early
        logger.warning("Can't write down the time of this sync: %s", exc)


def _share_records(root_a: Path, root_b: Path, *, both_ways: bool = True) -> None:
    """Give each drive what the other one remembers, so that either can replace the other.

    A drive that was mirrored onto gives nothing back: what only it had is no longer wanted.
    """
    for source, dest in ((root_a, root_b), (root_b, root_a)):
        try:
            history.copy_missing(source, dest)
            if both_ways or source == root_a:
                phone.copy_missing_records(source, dest)
        except OSError as exc:  # the photos are fine; the next sync tries again
            logger.warning("Can't share what %s remembers with %s: %s", source, dest, exc)


def _note(sync_plan: SyncPlan, report: SyncReport) -> None:
    """Add a line to the history of both drives if this sync did anything."""
    done = [
        f"{number:,} {what}"
        for number, what in (
            (report.copied, "copied"),
            (report.overwritten, "replaced"),
            (report.moved, "moved to another folder"),
            (report.quarantined, "deleted (moved to the trash)"),
            (report.failed, "failed"),
        )
        if number
    ]
    if not done:
        return
    roots = (sync_plan.root_a, sync_plan.root_b)
    text = f"Sync of {history.names(*roots)}. Files: {', '.join(done)}."
    if report.cancelled:
        text += " Stopped before the end."
    history.note(text, *roots, problem=report.failed > 0)


def _came_in_since(root: Path, moment: datetime | None) -> bool:
    if moment is None:
        return True
    with IndexDB(root) as db:
        return db.summary(moment.isoformat())[1] > 0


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
    *,
    to_b: bool,
    root_a: Path,
    root_b: Path,
    resolution: Resolution | None = None,
) -> SyncPlanItem:
    """Build a copy/overwrite item from one side's bytes onto the other.

    A zero-byte photo or video is a symptom, not content: it is reported as a skip, never
    copied. So is a zero-byte anything if it would replace a file that has content.
    """
    winner, loser = (entry.a, entry.b) if to_b else (entry.b, entry.a)
    source_root, dest_root = (root_a, root_b) if to_b else (root_b, root_a)
    if winner is None:
        side = "A" if to_b else "B"
        raise ValueError(
            f"Resolution {resolution!r} impossible for {entry.relative_path}: "
            f"there is no readable copy on {side}"
        )
    is_media = MediaKind.from_suffix(Path(entry.relative_path).suffix) is not None
    if winner.size == 0 and (is_media or loser is not None):
        return _inert_item(entry, "skip", resolution)
    overwrite = loser is not None or entry.status == "unreadable"
    return SyncPlanItem(
        relative_path=entry.relative_path,
        action="overwrite" if overwrite else "copy",
        source_root=source_root,
        dest_root=dest_root,
        size=winner.size,
        expected_digest=winner.digest,
        reason=entry.status,
        resolution=resolution,
        replaces=loser,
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


def _quarantine_item(
    entry: DiffEntry, root: Path, state: FileState | None, resolution: Resolution | None = None
) -> SyncPlanItem:
    assert state is not None
    return SyncPlanItem(
        relative_path=entry.relative_path,
        action="quarantine",
        source_root=root,
        dest_root=root,
        size=state.size,
        expected_digest=None,
        reason=entry.status,
        resolution=resolution,
        replaces=state,
    )


def _move_item(entry: DiffEntry, winner: Resolution, root_a: Path, root_b: Path) -> SyncPlanItem:
    """Rename the losing side's copy to where the winning side keeps it."""
    assert entry.path_in_b is not None
    if winner == "keep_a":
        root, moved_from, target, state = root_b, entry.path_in_b, entry.relative_path, entry.b
    else:
        root, moved_from, target, state = root_a, entry.relative_path, entry.path_in_b, entry.a
    assert state is not None
    return SyncPlanItem(
        relative_path=target,
        action="move",
        source_root=root,
        dest_root=root,
        size=state.size,
        expected_digest=state.digest,
        reason=entry.status,
        resolution=winner,
        replaces=state,
        moved_from=moved_from,
    )


def _resolve_item(
    entry: DiffEntry, resolution: Resolution | None, root_a: Path, root_b: Path
) -> SyncPlanItem:
    """Apply a caller-supplied resolution to an entry the engine won't decide by itself.

    ``keep_a`` means A is right (its bytes, its location, or its absence win), ``keep_b`` the
    reverse. Without one, divergence and corruption stay ``needs_decision``, while entries that
    are safe to leave as they are (moved, deleted on one side, unreadable) are skipped.
    """
    if resolution is None:
        if entry.status in ("moved", "deleted_in_a", "deleted_in_b", "unreadable"):
            return _inert_item(entry, "skip")
        return _inert_item(entry, "needs_decision")
    if resolution == "skip":
        return _inert_item(entry, "skip", resolution)
    if entry.status == "moved":
        return _move_item(entry, resolution, root_a, root_b)
    if entry.status == "deleted_in_a" and resolution == "keep_a":
        return _quarantine_item(entry, root_b, entry.b, resolution)
    if entry.status == "deleted_in_b" and resolution == "keep_b":
        return _quarantine_item(entry, root_a, entry.a, resolution)
    return _transfer_item(
        entry, to_b=resolution == "keep_a", root_a=root_a, root_b=root_b, resolution=resolution
    )


def _mirror_item(
    entry: DiffEntry, resolution: Resolution | None, diff: LibraryDiff, *, allow_delete: bool
) -> SyncPlanItem:
    """Plan one entry with A as the authority. An explicit per-file resolution still wins."""
    if entry.status in ("missing_in_a", "deleted_in_a"):
        if allow_delete and resolution in (None, "keep_a"):
            return _quarantine_item(entry, diff.root_b, entry.b, resolution)
        return _inert_item(entry, "skip", resolution)
    if resolution is None and entry.status in (
        "missing_in_b",
        "deleted_in_b",
        "mismatch",
        "corrupt_b",
        "moved",
    ):
        resolution = "keep_a"
    return _resolve_item(entry, resolution, diff.root_a, diff.root_b)


def _find_risks(result: SyncPlan, diff: LibraryDiff) -> list[str]:
    """Reasons to believe this plan is not what the user wants."""
    risks: list[str] = []
    removals = [i for i in result.items if i.action == "quarantine"]

    if result.mode == "mirror":
        displacing = [i for i in result.items if i.action in ("overwrite", "move", "quarantine")]
        if diff.mirrors_backwards and displacing:
            risks.append(
                f"This runs backwards: {diff.root_a} was last made as a mirror OF "
                f"{diff.root_b}, not the other way round. The drives may have swapped mount "
                f"points since."
            )
        unreadable_on_a = len(diff.unreadable_dirs_a) + sum(
            1 for e in diff.entries if "A" in e.unreadable_on
        )
        if unreadable_on_a and removals:
            risks.append(
                f"{unreadable_on_a} file(s)/folder(s) on {diff.root_a} can't be read, so some "
                f"of the {len(removals)} file(s) to be removed from {diff.root_b} may be the "
                f"last good copy."
            )

    for root in (diff.root_a, diff.root_b):
        count = sum(1 for i in removals if i.dest_root == root)
        on_side = (e.b if root == diff.root_b else e.a for e in diff.entries)
        total = sum(1 for state in on_side if state is not None)
        if count and (
            count == total
            or (count >= _MASS_REMOVAL_MIN_FILES and count >= total * _MASS_REMOVAL_FRACTION)
        ):
            risks.append(
                f"{count:,} of the {total:,} files on {root} would be moved to its trash. If "
                f"that is unexpected, check that the other folder is the right one and complete."
            )
    return risks


def plan(
    diff: LibraryDiff,
    mode: SyncMode = "additive",
    *,
    allow_delete: bool = False,
    resolutions: Mapping[str, Resolution] | None = None,
    layout: Layout | None = None,
    deletions: DeletionPolicy | None = None,
) -> SyncPlan:
    """Turn a diff into an executable sync plan. Pure — touches no files.

    ``mirror`` makes B an exact copy of A: missing files are copied to B, mismatches
    and corruption on B are overwritten from A, files B keeps elsewhere are renamed, and
    B-only files are quarantined (never deleted) when ``allow_delete=True``. A file corrupt on
    *A* is the one case mirror does not auto-resolve — A is authoritative but its bytes are
    bad, so it needs an explicit resolution (``keep_b`` repairs A from B).

    ``additive`` (default) copies missing files in both directions and touches
    nothing that exists; mismatches and corruption become ``needs_decision`` unless a
    per-file resolution is supplied. Files the user deleted from one drive are *not* copied
    back, and files that merely live in different folders are *not* copied again: both are
    left alone unless resolved. ``deletions`` and ``layout`` resolve all of each kind at once
    (``deletions`` has no effect in mirror mode, where A decides).

    Paths involved in case conflicts are excluded from execution and carried on the
    plan for display. Unreadable files are skipped unless explicitly resolved. Check
    :attr:`SyncPlan.risks` before executing.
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
        mode=mode,
        root_a=diff.root_a,
        root_b=diff.root_b,
        case_conflicts=diff.case_conflicts,
        compared_at=diff.compared_at,
    )

    for entry in diff.entries:
        if entry.status == "identical" or entry.relative_path in conflicted:
            continue
        resolution = res.get(entry.relative_path)
        if resolution is None:
            if entry.status == "moved":
                resolution = layout
            elif mode == "additive" and deletions is not None:
                if entry.status == "deleted_in_a":
                    resolution = "keep_a" if deletions == "apply" else "keep_b"
                elif entry.status == "deleted_in_b":
                    resolution = "keep_b" if deletions == "apply" else "keep_a"

        if mode == "mirror":
            item = _mirror_item(entry, resolution, diff, allow_delete=allow_delete)
        elif entry.status in ("missing_in_a", "missing_in_b"):
            item = _transfer_item(
                entry,
                to_b=entry.status == "missing_in_b",
                root_a=diff.root_a,
                root_b=diff.root_b,
            )
        else:
            item = _resolve_item(entry, resolution, diff.root_a, diff.root_b)
        result.items.append(item)

    result.risks = _find_risks(result, diff)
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


def _check_unchanged(path: Path, expected: FileState) -> None:
    """Refuse to displace a file that isn't the one the user saw in the compare."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        raise _ChangedSinceCompareError(
            f"{path.name} disappeared since the compare; re-run compare"
        ) from None
    if stat.st_size != expected.size or stat.st_mtime_ns != expected.mtime_ns:
        raise _ChangedSinceCompareError(
            f"{path.name} was modified since the compare; left untouched, re-run compare"
        )


class _Executor:
    """State shared by the steps of one :func:`execute` run."""

    def __init__(
        self,
        report: SyncReport,
        progress: ProgressReporter,
        token: CancellableToken,
        stack: contextlib.ExitStack[bool | None],
    ) -> None:
        self._report = report
        self._progress = progress
        self._token = token
        self._stack = stack
        self._dbs: dict[Path, IndexDB] = {}
        self._landed: dict[Path, LandedFiles] = {}
        self._sessions: dict[tuple[Path, str], trash.TrashSession] = {}

    def _db(self, root: Path) -> IndexDB:
        if root not in self._dbs:
            index._ensure_index_dir(root)
            db = self._dbs[root] = self._stack.enter_context(IndexDB(root))
            self._landed[root] = self._stack.enter_context(LandedFiles(root, db))
        return self._dbs[root]

    def _trash(self, root: Path, kind: str, path: Path, state: FileState | None) -> None:
        """Move ``path`` into this run's (single, undoable) ``kind`` operation on ``root``."""
        key = (root, kind)
        if key not in self._sessions:
            self._sessions[key] = self._stack.enter_context(trash.TrashSession(root, kind))
        session = self._sessions[key]
        first = session.operation_id is None
        session.send(path, checksum=state.digest.hex() if state is not None else None)
        if first and session.manifest is not None:
            self._report.trash_operations.append((root, session.manifest.operation_id))
            if kind == "sync-quarantine":
                self._report.quarantine_dir = session.manifest.operation_dir

    def run(self, item: SyncPlanItem) -> None:
        if item.action == "copy":
            self._copy(item)
            return
        # Anything that displaces a file waits until the copies before it are permanent.
        for landed in self._landed.values():
            landed.flush()
        if item.action == "quarantine":
            self._quarantine(item)
        elif item.action == "move":
            self._move(item)
        else:
            self._copy(item)

    def _copy(self, item: SyncPlanItem) -> None:
        assert item.source_root is not None and item.dest_root is not None
        assert item.expected_digest is not None
        source = item.source_root / item.relative_path
        dest_root = item.dest_root
        dest = dest_root / item.relative_path
        overwrite = item.action == "overwrite"
        if overwrite and item.replaces is not None:
            _check_unchanged(dest, item.replaces)

        copy_verified(
            source,
            dest,
            tmp_suffix=_TMP_SUFFIX,
            expected_digest=item.expected_digest,
            token=self._token,
            replace=overwrite,
            before_replace=lambda old: self._trash(dest_root, "sync-overwrite", old, item.replaces),
            sync_folder=overwrite,
        )

        stat = dest.stat()
        now = datetime.now(UTC)
        landed = IndexEntry(
            relative_path=item.relative_path,
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            hash_algo=index._HASH_ALGORITHM,
            digest=item.expected_digest,
            hashed_at=now,
            verified_at=now,
        )
        original = self._db(item.source_root).get(item.relative_path)
        if original is not None and original.digest == item.expected_digest:
            landed = replace(landed, taken_at=original.taken_at, date_source=original.date_source)
        self._db(dest_root)
        self._landed[dest_root].add(landed)
        if item.reason in ("deleted_in_a", "deleted_in_b"):
            trash.forget_deletions(dest_root, [(item.relative_path, item.expected_digest.hex())])

        if overwrite:
            self._report.overwritten += 1
        else:
            self._report.copied += 1
        self._report.total_bytes += item.size
        self._progress.on_file(dest, item.size)

    def _move(self, item: SyncPlanItem) -> None:
        assert item.dest_root is not None and item.moved_from is not None
        assert item.replaces is not None
        old = item.dest_root / item.moved_from
        new = item.dest_root / item.relative_path
        _check_unchanged(old, item.replaces)
        if os.path.lexists(new):
            raise FileExistsError(f"Destination already exists: {new}")
        new.parent.mkdir(parents=True, exist_ok=True)
        old.rename(new)

        db = self._db(item.dest_root)
        entry = db.get(item.moved_from)
        if entry is not None:
            db.upsert(replace(entry, relative_path=item.relative_path))
            db.remove(item.moved_from)
            db.commit()
        # Tidy up folders the move emptied, but never the library itself.
        for folder in old.parents:
            if folder == item.dest_root:
                break
            try:
                folder.rmdir()
            except OSError:
                break
        self._report.moved += 1
        self._progress.on_file(new, item.size)

    def _quarantine(self, item: SyncPlanItem) -> None:
        assert item.dest_root is not None and item.replaces is not None
        victim = item.dest_root / item.relative_path
        _check_unchanged(victim, item.replaces)
        self._trash(item.dest_root, "sync-quarantine", victim, item.replaces)
        db = self._db(item.dest_root)
        db.remove(item.relative_path)
        db.commit()
        self._report.quarantined += 1
        self._progress.on_file(victim, item.size)


@one_at_a_time("a sync", "sync_plan.root_a", "sync_plan.root_b")
def execute(
    sync_plan: SyncPlan,
    *,
    accept_risks: bool = False,
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> SyncReport:
    """Execute a sync plan. The only function in this module that writes photos.

    Per file: temp copy → fsync → re-hash from disk → atomic rename. Old versions of
    overwritten files and quarantined files go to the managed trash as one
    ``sync-overwrite`` and one ``sync-quarantine`` operation, so nothing is hard-deleted and the
    run is undoable. Copies come first and removals last, so an interrupted run has only added.
    The destination's index is updated as files land so a post-sync verify does not re-hash
    everything.

    Raises :class:`RiskyPlanError` if the plan has :attr:`~SyncPlan.risks` and ``accept_risks``
    is not set, and :class:`~photorganizer.core.fileops.InsufficientSpaceError` if the plan
    doesn't fit — both before any file is touched. Cancellation between (or during) files leaves
    both libraries valid: completed files are complete, and the in-flight temp file is removed.
    Per-file errors (disk full mid-run, unreadable source, a destination that changed since the
    compare, names invalid on the destination filesystem) are recorded and the run continues;
    re-running compare + plan + execute finishes the remainder.
    """
    token = is_cancelled if is_cancelled is not None else index._null_token
    report = SyncReport()
    start = time.time()

    _check_roots(sync_plan.root_a, sync_plan.root_b)
    if sync_plan.risks and not accept_risks:
        raise RiskyPlanError(sync_plan.risks)

    for root in (sync_plan.root_a, sync_plan.root_b):
        removed = _cleanup_stale_tmp(root)
        if removed:
            log_and_report(
                logger,
                progress,
                logging.INFO,
                f"Removed {removed} leftover temp file(s) from an interrupted sync in {root}",
            )

    for root in (sync_plan.root_a, sync_plan.root_b):
        check_free_space(root, sync_plan.bytes_into(root))

    late = any(
        _came_in_since(root, sync_plan.compared_at) for root in (sync_plan.root_a, sync_plan.root_b)
    )
    for item in sync_plan.items:
        if item.action == "skip":
            report.skipped += 1
            report.unreadable += item.reason == "unreadable"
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
    if report.unreadable:
        log_and_report(
            logger,
            progress,
            logging.WARNING,
            f"{report.unreadable} file(s) could not be read on one of the drives and were "
            f"not synced",
        )

    order = ("copy", "overwrite", "move", "quarantine")
    actionable = sorted(
        (i for i in sync_plan.items if i.action in order), key=lambda i: order.index(i.action)
    )
    progress.on_start(len(actionable), sync_plan.total_copy_bytes)
    if sync_plan.mode == "mirror":
        library.record_mirror(sync_plan.root_a, sync_plan.root_b)

    with contextlib.ExitStack() as stack:
        executor = _Executor(report, progress, token, stack)
        for item in actionable:
            if token.is_cancelled():
                report.cancelled = True
                break
            try:
                executor.run(item)
            except index._Cancelled:
                report.cancelled = True
                break
            except (OSError, VerifyFailedError, _ChangedSinceCompareError) as exc:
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
    elif not (report.failed or report.unreadable or late):
        _record_sync(sync_plan.root_a, sync_plan.root_b)
    _note(sync_plan, report)
    if not report.cancelled:
        _share_records(sync_plan.root_a, sync_plan.root_b, both_ways=sync_plan.mode != "mirror")
    progress.on_done(
        OperationResult(
            processed=report.copied + report.overwritten + report.moved + report.quarantined,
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
    report.unreadable = [f"{d}/" for d in diff.unreadable_dirs_a + diff.unreadable_dirs_b]
    buckets: dict[DiffStatus, list[str]] = {
        "missing_in_a": report.missing_in_a,
        "missing_in_b": report.missing_in_b,
        "mismatch": report.mismatched,
        "corrupt_a": report.corrupt_a,
        "corrupt_b": report.corrupt_b,
        "unreadable": report.unreadable,
        "deleted_in_a": report.deleted_in_a,
        "deleted_in_b": report.deleted_in_b,
    }
    for entry in diff.entries:
        if entry.status == "identical":
            report.identical += 1
        elif entry.status == "moved":
            assert entry.path_in_b is not None
            report.moved.append((entry.relative_path, entry.path_in_b))
        else:
            buckets[entry.status].append(entry.relative_path)
    report.duration_seconds = time.time() - start

    if report.is_identical:
        log_and_report(
            logger,
            progress,
            logging.INFO,
            f"Libraries are identical: {report.identical} file(s) match by content",
        )
    elif not report.complete:
        log_and_report(logger, progress, logging.WARNING, "Verify cancelled — no conclusion")
    else:
        parts = [
            (len(report.missing_in_a), "missing in A"),
            (len(report.missing_in_b), "missing in B"),
            (len(report.mismatched), "mismatched"),
            (len(report.corrupt_a) + len(report.corrupt_b), "corrupt"),
            (len(report.unreadable), "unreadable"),
            (len(report.moved), "in a different folder"),
            (len(report.deleted_in_a), "deleted from A"),
            (len(report.deleted_in_b), "deleted from B"),
            (len(report.case_conflicts), "case conflicts"),
        ]
        detail = ", ".join(f"{count} {label}" for count, label in parts if count)
        log_and_report(
            logger,
            progress,
            logging.WARNING,
            f"Libraries DIFFER: {report.difference_count} difference(s) ({detail})",
        )
    return report
