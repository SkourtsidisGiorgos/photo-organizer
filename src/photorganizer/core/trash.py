"""Managed trash: every destructive operation in this app routes through here.

For a library of irreplaceable memories, an outright ``unlink()`` is never acceptable —
one bad blur threshold or a mis-clicked dedupe run must always be recoverable. This module
is the single place core code removes a file; ``core/dedupe.py``, ``core/clean.py``, and
the sync engine's mirror-mode quarantine all call :func:`trash` instead of deleting.

Mechanics
---------
Each call to :func:`trash` is one *operation*, identified by ``<timestamp>_<kind>`` (e.g.
``2026-07-08T21-14-03_dedupe``), stored at ``<root>/.photorganizer/trash/<operation-id>/``
with the files' original relative structure preserved underneath so restores are
unambiguous. A ``manifest.json`` is written as *intent* — every entry ``"pending"`` —
before any file moves (:func:`begin`), and rewritten once with the outcome when the batch ends
(:func:`commit`). If the process dies in between, :func:`_load_manifest` works out what really
happened from where each file is now, so a crash never leaves a file unaccounted for.

Paths in the manifest are stored **relative** to the library root and the operation folder.
External drives come back under a different mount point all the time; an undo must keep working
when they do.

Checksums are recorded only when the caller already knows one (typically from the content
index) — :func:`trash` never hashes a file just to delete it.

Moves are a same-filesystem rename by default; crossing filesystems (e.g. trash on another
drive) falls back to copy + fsync + verify-by-hash + delete-original, so a disk-full or
crashed cross-filesystem move never touches the original until the copy is confirmed
byte-identical.

Operations that *replace* files one at a time (sync overwriting an old version, organize with
the "replace" policy) use a :class:`TrashSession`, which adds files to a single operation as it
goes.

Undo
----
:func:`undo` restores a whole operation, idempotently — already-restored entries are
skipped, so re-running after a crash or calling it twice is safe. If the original path is
occupied by a newer file, the restore lands alongside it with a `` (restored)`` suffix
rather than overwriting. A file that can't be restored now stays eligible for a later attempt.

:func:`purge` permanently deletes operations older than a retention window; it is never
called automatically without a caller-supplied ``older_than`` — the frontends gate it on a
user-configured retention setting. A one-line record of each purged file survives in
``deleted.jsonl`` so sync still knows the deletion was deliberate (:func:`deleted_files`), until
the file is back in the library (:func:`forget_deletions`).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import shutil
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal, Protocol

import humanize

from photorganizer.core import history, library, records
from photorganizer.core.busy import one_at_a_time
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report

logger = logging.getLogger(__name__)

#: v1 stored absolute paths; v2 stores them relative (see the module docstring). v1 manifests
#: are still read, and rebased onto wherever the library is mounted now.
_SCHEMA_VERSION: Final = 2
_PHOTORGANIZER_DIR: Final = ".photorganizer"
_TRASH_DIR: Final = "trash"
_MANIFEST_NAME: Final = "manifest.json"
#: Entries a :class:`TrashSession` added since the manifest was last written, one per line.
_JOURNAL_NAME: Final = "added.jsonl"
#: Per-library record of files whose trash operation has been purged.
_DELETED_LOG: Final = "deleted.jsonl"
_TMP_SUFFIX: Final = ".trash-tmp"
_HASH_CHUNK: Final = 1 << 20
#: Checksums in the manifest are compared with the content index's, so they must match its size.
_INDEX_DIGEST_SIZE: Final = 32

TrashFileStatus = Literal["pending", "trashed", "failed", "restored"]
TrashBackendName = Literal["managed", "os"]

#: Given a file's path, return a known checksum (hex) or ``None`` — never hashes itself.
IndexLookup = Callable[[Path], "str | None"]


class TrashOperationNotFoundError(FileNotFoundError):
    """No trash operation with the given id (or no operations at all) under this root."""


class TrashRestoreUnsupported(RuntimeError):
    """The backend that trashed this file cannot restore it automatically."""


# --- Manifest models -------------------------------------------------------------------


@dataclass(slots=True)
class TrashedFile:
    """One file's record within a trash operation manifest."""

    original_path: Path
    trash_path: Path | None
    size: int
    checksum: str | None
    status: TrashFileStatus = "pending"
    restored_path: Path | None = None
    error: str | None = None

    def to_json(self, root: Path, operation_dir: Path) -> dict[str, object]:
        return {
            "original_path": _portable(self.original_path, root),
            "trash_path": _portable(self.trash_path, operation_dir),
            "size": self.size,
            "checksum": self.checksum,
            "status": self.status,
            "restored_path": _portable(self.restored_path, root),
            "error": self.error,
        }

    @staticmethod
    def from_json(data: dict[str, object], root: Path, operation_dir: Path) -> TrashedFile:
        original = str(data["original_path"])
        trashed = data.get("trash_path")
        restored = data.get("restored_path")
        if trashed and Path(str(trashed)).is_absolute():  # schema v1
            old_root, inside = _split_v1_trash_path(str(trashed), operation_dir.name)
            if old_root is not None:
                trashed = inside
                original = _strip_prefix(original, old_root)
                restored = _strip_prefix(str(restored), old_root) if restored else None
        # Joining an absolute path onto a base yields the absolute path unchanged, which is
        # what files that never belonged to the library need.
        return TrashedFile(
            original_path=root / original,
            trash_path=operation_dir / str(trashed) if trashed else None,
            size=int(data.get("size", 0)),  # type: ignore[call-overload]
            checksum=data.get("checksum"),  # type: ignore[arg-type]
            status=data.get("status", "pending"),  # type: ignore[arg-type]
            restored_path=root / str(restored) if restored else None,
            error=data.get("error"),  # type: ignore[arg-type]
        )


def _portable(path: Path | None, base: Path) -> str | None:
    """``path`` relative to ``base`` with ``/`` separators, or absolute if it isn't below it."""
    if path is None:
        return None
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return str(path)


def _split_v1_trash_path(path: str, operation_id: str) -> tuple[str | None, str]:
    """Split an absolute v1 trash path into ``(library root at the time, path inside op)``."""
    marker = f"/{_PHOTORGANIZER_DIR}/{_TRASH_DIR}/{operation_id}/"
    old_root, found, inside = path.replace("\\", "/").partition(marker)
    return (old_root, inside) if found else (None, path)


def _strip_prefix(path: str, old_root: str) -> str:
    normalized = path.replace("\\", "/")
    prefix = f"{old_root}/"
    return normalized[len(prefix) :] if normalized.startswith(prefix) else path


@dataclass(slots=True)
class TrashManifest:
    """The full record of one trash operation, mirrored 1:1 to ``manifest.json``."""

    operation_id: str
    kind: str
    root: Path
    backend: TrashBackendName
    created_at: datetime
    files: list[TrashedFile] = field(default_factory=list)
    finalized: bool = False
    schema_version: int = _SCHEMA_VERSION

    @property
    def operation_dir(self) -> Path:
        return self.root / _PHOTORGANIZER_DIR / _TRASH_DIR / self.operation_id

    @property
    def manifest_path(self) -> Path:
        return self.operation_dir / _MANIFEST_NAME

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)

    def to_json(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "operation_id": self.operation_id,
            "kind": self.kind,
            "backend": self.backend,
            "created_at": self.created_at.isoformat(),
            "finalized": self.finalized,
            "files": [f.to_json(self.root, self.operation_dir) for f in self.files],
        }

    @staticmethod
    def from_json(root: Path, data: dict[str, object]) -> TrashManifest:
        files_data = data.get("files", [])
        assert isinstance(files_data, list)
        manifest = TrashManifest(
            operation_id=str(data["operation_id"]),
            kind=str(data["kind"]),
            root=root,
            backend=data.get("backend", "managed"),  # type: ignore[arg-type]
            created_at=datetime.fromisoformat(str(data["created_at"])),
            finalized=bool(data.get("finalized", False)),
        )
        manifest.files = [
            TrashedFile.from_json(f, root, manifest.operation_dir) for f in files_data
        ]
        return manifest


@dataclass(frozen=True, slots=True)
class TrashOperationSummary:
    """Cheap listing entry for :func:`list_operations` — no per-file detail."""

    operation_id: str
    kind: str
    created_at: datetime
    file_count: int
    total_bytes: int
    finalized: bool


@dataclass(slots=True)
class UndoReport:
    """Outcome of :func:`undo`."""

    restored: int = 0
    renamed: int = 0
    already_restored: int = 0
    failed: int = 0
    failed_files: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PurgeReport:
    """Outcome of :func:`purge`."""

    purged_operations: int = 0
    #: Files that were still in the trash, and their size. Not those that were put back before.
    purged_files: int = 0
    freed_bytes: int = 0
    failed: list[str] = field(default_factory=list)


# --- Backends ----------------------------------------------------------------------------


class TrashBackend(Protocol):
    """Where trashed bytes actually go, and how (if at all) they come back."""

    name: TrashBackendName

    def send(self, source: Path, trash_root: Path, relative: str) -> Path | None:
        """Move ``source`` into the trash; return the path bytes now live at, or ``None``
        if the backend does not track one (e.g. the OS trash)."""
        ...

    def restore(self, trash_path: Path, target: Path) -> None:
        """Move a previously-trashed file to ``target`` (collisions already resolved)."""
        ...


def _hash_file(path: Path) -> str:
    h = hashlib.blake2b(digest_size=16)
    with path.open("rb") as f:
        while chunk := f.read(_HASH_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _copy_verify_delete(source: Path, dest: Path) -> None:
    """Cross-filesystem move: copy, fsync, re-hash, then delete the original.

    The original is untouched until the copy is confirmed byte-identical, so a disk-full
    or interrupted copy never loses data — it just leaves a ``.trash-tmp`` leftover next to
    ``dest``, cleaned up here on any failure.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + _TMP_SUFFIX)
    try:
        with source.open("rb") as fsrc, tmp.open("wb") as fdst:
            shutil.copyfileobj(fsrc, fdst)
            fdst.flush()
            os.fsync(fdst.fileno())
        if _hash_file(tmp) != _hash_file(source):
            raise OSError(f"Verification failed copying {source} -> {dest}")
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    else:
        source.unlink()


def _move(source: Path, dest: Path) -> None:
    """Same-filesystem rename, falling back to copy-verify-delete across filesystems."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        source.rename(dest)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        _copy_verify_delete(source, dest)


class ManagedTrashBackend:
    """Default backend: files live under ``<root>/.photorganizer/trash/<operation-id>/``,
    preserving each file's original relative path underneath — the fast path (same
    filesystem) is a plain rename; the default trash location is on the library's own
    filesystem, so this is what runs in practice."""

    name: TrashBackendName = "managed"

    def send(self, source: Path, trash_root: Path, relative: str) -> Path:
        dest = trash_root / relative
        _move(source, dest)
        return dest

    def restore(self, trash_path: Path, target: Path) -> None:
        _move(trash_path, target)


class OSTrashBackend:
    """Sends files to the operating system's trash/recycle bin via ``send2trash``.

    The managed backend remains the default because *this* backend cannot support precise
    undo: once a file is handed to the OS trash, this app no longer controls where it lives
    or how it comes back.
    """

    name: TrashBackendName = "os"

    def send(self, source: Path, trash_root: Path, relative: str) -> None:
        from send2trash import send2trash

        send2trash(str(source))
        return None

    def restore(self, trash_path: Path, target: Path) -> None:
        raise TrashRestoreUnsupported(
            "Files sent to the OS trash cannot be restored automatically here — "
            "recover them from your operating system's Trash/Recycle Bin."
        )


def _get_backend(name: TrashBackendName) -> TrashBackend:
    return OSTrashBackend() if name == "os" else ManagedTrashBackend()


# --- Path helpers --------------------------------------------------------------------------


def _new_operation_id(root: Path, kind: str) -> str:
    trash_dir = root / _PHOTORGANIZER_DIR / _TRASH_DIR
    base = f"{datetime.now().strftime('%Y-%m-%dT%H-%M-%S')}_{kind}"
    candidate = base
    n = 1
    while (trash_dir / candidate).exists():
        candidate = f"{base}-{n}"
        n += 1
    return candidate


def _relative_key(root: Path, path: Path, seen: set[str]) -> str:
    """Path for ``path`` inside the operation folder, unique within this operation.

    Preserves the original relative structure when ``path`` is under ``root`` (the normal
    case); files outside ``root`` — which callers should not pass, but a broken caller
    should not corrupt the trash — fall back to a flat name, de-duplicated on collision.
    """
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError:
        rel = f"_external/{path.name}"
    key = rel
    n = 1
    while key in seen:
        key = f"{rel}.{n}"
        n += 1
    seen.add(key)
    return key


def _resolve_collision(target: Path) -> Path:
    """``target`` if free, else ``target (restored)``, ``target (restored 2)``, ..."""
    if not target.exists():
        return target
    candidate = target.with_name(f"{target.stem} (restored){target.suffix}")
    n = 2
    while candidate.exists():
        candidate = target.with_name(f"{target.stem} (restored {n}){target.suffix}")
        n += 1
    return candidate


def _write_manifest(manifest: TrashManifest) -> None:
    """Atomically (write-tmp, fsync, then replace) persist the manifest."""
    manifest.operation_dir.mkdir(parents=True, exist_ok=True)
    tmp = manifest.manifest_path.with_name(_MANIFEST_NAME + _TMP_SUFFIX)
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(manifest.to_json(), fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(manifest.manifest_path)
    # Everything the journal held is now in the manifest itself.
    (manifest.operation_dir / _JOURNAL_NAME).unlink(missing_ok=True)


def _read_manifest(root: Path, operation_dir: Path) -> TrashManifest:
    """The manifest as recorded on disk, including entries still in the session journal."""
    data = json.loads((operation_dir / _MANIFEST_NAME).read_text(encoding="utf-8"))
    data["operation_id"] = operation_dir.name  # purge deletes the folder this names
    manifest = TrashManifest.from_json(root, data)
    for record in records.read(operation_dir / _JOURNAL_NAME):
        manifest.files.append(TrashedFile.from_json(record, root, operation_dir))
    return manifest


def _load_manifest(root: Path, operation_id: str) -> TrashManifest:
    """Load an operation and correct each status against where the file actually is.

    Statuses are persisted once per batch, so after a crash the record can lag behind the
    disk. A file sitting in the trash with nothing at its original path *is* trashed, whatever
    was last written — including files an older version wrongly gave up on ("trash file
    missing") because the drive was mounted somewhere else at the time.
    """
    operation_dir = root / _PHOTORGANIZER_DIR / _TRASH_DIR / operation_id
    try:
        manifest = _read_manifest(root, operation_dir)
    except FileNotFoundError as exc:
        raise TrashOperationNotFoundError(
            f"No trash operation {operation_id!r} under {root}"
        ) from exc

    for entry in manifest.files:
        if entry.trash_path is None:
            continue
        in_trash = entry.trash_path.exists()
        if entry.status in ("pending", "failed") and in_trash:
            if not entry.original_path.exists():
                entry.status, entry.error = "trashed", None
        elif entry.status == "trashed" and not in_trash:
            with contextlib.suppress(OSError):
                if entry.original_path.stat().st_size == entry.size:
                    entry.status = "restored"  # undo was interrupted after this file
    return manifest


# --- Public API: trash -----------------------------------------------------------------


def begin(
    root: Path,
    kind: str,
    files: Sequence[Path],
    *,
    backend: TrashBackendName = "managed",
    index_lookup: IndexLookup | None = None,
) -> TrashManifest:
    """Build and persist the *intent* manifest for a trash operation. Moves nothing.

    Every entry's size (and checksum, only if ``index_lookup`` already knows one) is
    recorded, its destination inside the trash is assigned, and the whole manifest is
    written to disk with every entry ``"pending"`` *before* :func:`commit` moves anything —
    so a crash between :func:`begin` and :func:`commit` leaves every original file exactly
    where it was.

    ``root`` can be a folder inside a library. The trash is the library's then: a sync has to find
    out what was deleted, or it brings the files back.
    """
    root = library.home_of(root)
    manifest = TrashManifest(
        operation_id=_new_operation_id(root, kind),
        kind=kind,
        root=root,
        backend=backend,
        created_at=datetime.now(UTC),
    )
    seen: set[str] = set()
    for path in files:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        relative = _relative_key(root, path, seen)
        trash_path = manifest.operation_dir / relative if backend == "managed" else None
        checksum = index_lookup(path) if index_lookup is not None else None
        manifest.files.append(
            TrashedFile(original_path=path, trash_path=trash_path, size=size, checksum=checksum)
        )
    _write_manifest(manifest)
    return manifest


def commit(manifest: TrashManifest, *, reporter: ProgressReporter = NULL_REPORTER) -> TrashManifest:
    """Move every ``"pending"`` file in ``manifest`` into the trash.

    The manifest is written once at the end (or on the way out if interrupted), not after
    every file: rewriting it each time made large batches quadratic. That is safe because the
    intent is already on disk and :func:`_load_manifest` reconciles it with reality. Safe to
    call again (:func:`resume`): already-settled entries are skipped.
    """
    backend = _get_backend(manifest.backend)
    try:
        for entry in manifest.files:
            if entry.status != "pending":
                continue
            try:
                _send_entry(manifest, entry, backend)
                reporter.on_file(entry.original_path, entry.size)
            except OSError as exc:
                log_and_report(
                    logger,
                    reporter,
                    logging.WARNING,
                    f"Failed to trash {entry.original_path}: {exc}",
                )
        manifest.finalized = True
    finally:
        _write_manifest(manifest)
    return manifest


def _send_entry(manifest: TrashManifest, entry: TrashedFile, backend: TrashBackend) -> None:
    """Move one entry's file into the trash, recording the outcome on the entry."""
    try:
        if not entry.original_path.exists():
            raise FileNotFoundError(entry.original_path)
        relative = (
            entry.trash_path.relative_to(manifest.operation_dir).as_posix()
            if entry.trash_path is not None
            else entry.original_path.name
        )
        entry.trash_path = backend.send(entry.original_path, manifest.operation_dir, relative)
        entry.status = "trashed"
    except OSError as exc:
        entry.status = "failed"
        entry.error = str(exc)
        raise


@one_at_a_time("a deletion", "root")
def resume(
    root: Path, operation_id: str, *, reporter: ProgressReporter = NULL_REPORTER
) -> TrashManifest:
    """Finish an operation interrupted mid-:func:`commit` (a no-op if already finalized)."""
    return commit(_load_manifest(_with_trash(root), operation_id), reporter=reporter)


@one_at_a_time("a deletion", "root")
def trash(
    root: Path,
    kind: str,
    files: Sequence[Path],
    *,
    backend: TrashBackendName = "managed",
    index_lookup: IndexLookup | None = None,
    reporter: ProgressReporter = NULL_REPORTER,
) -> TrashManifest:
    """Move ``files`` into the managed trash as one operation: :func:`begin` + :func:`commit`.

    This is the only sanctioned way core code removes a file from a library. Every entry
    that fails to move is recorded with ``status="failed"`` rather than raising, so one bad
    file (permissions, vanished mid-run) never aborts the rest of the batch — callers should
    check ``manifest.files`` (or the returned manifest's per-file ``status``) to see what
    actually landed in the trash.
    """
    manifest = begin(root, kind, files, backend=backend, index_lookup=index_lookup)
    if not manifest.files:
        manifest.finalized = True
        _write_manifest(manifest)
        return manifest
    return commit(manifest, reporter=reporter)


class TrashSession:
    """One trash operation that files are added to as a longer job runs.

    For work that replaces files one by one: each old version is moved here at the last
    moment, just before its replacement takes its place, and all of them can be undone
    together. Nothing is created on disk until the first :meth:`send`. Use as a context
    manager so the manifest is finalized when the job ends, however it ends.
    """

    def __init__(self, root: Path, kind: str) -> None:
        self._root = library.home_of(root)
        self._kind = kind
        self._seen: set[str] = set()
        self._backend = ManagedTrashBackend()
        self.manifest: TrashManifest | None = None

    @property
    def operation_id(self) -> str | None:
        """The operation's id, or ``None`` if nothing was sent."""
        return self.manifest.operation_id if self.manifest is not None else None

    def __enter__(self) -> TrashSession:
        return self

    def __exit__(self, *exc: object) -> None:
        if self.manifest is not None:
            self.manifest.finalized = True
            _write_manifest(self.manifest)

    def send(self, path: Path, *, checksum: str | None = None) -> None:
        """Move ``path`` into this operation. Raises ``OSError`` (file untouched) on failure."""
        if self.manifest is None:
            self.manifest = begin(self._root, self._kind, [])
        entry = TrashedFile(
            original_path=path,
            trash_path=self.manifest.operation_dir / _relative_key(self._root, path, self._seen),
            size=path.stat().st_size,
            checksum=checksum,
        )
        records.append(
            self.manifest.operation_dir / _JOURNAL_NAME,
            [entry.to_json(self._root, self.manifest.operation_dir)],
        )
        self.manifest.files.append(entry)
        _send_entry(self.manifest, entry, self._backend)


# --- Public API: list / undo / purge ----------------------------------------------------


def _with_trash(root: Path) -> Path:
    """The folder whose trash is meant by ``root``: its own, or that of the library around it."""
    own = root / _PHOTORGANIZER_DIR / _TRASH_DIR
    return root if own.is_dir() else library.home_of(root)


def list_operations(root: Path) -> list[TrashOperationSummary]:
    """List every trash operation under ``root``, newest first."""
    root = _with_trash(root)
    trash_dir = root / _PHOTORGANIZER_DIR / _TRASH_DIR
    if not trash_dir.is_dir():
        return []
    summaries: list[TrashOperationSummary] = []
    for op_dir in trash_dir.iterdir():
        manifest_path = op_dir / _MANIFEST_NAME
        if not manifest_path.is_file():
            continue
        try:
            manifest = _read_manifest(root, op_dir)
        except (OSError, ValueError, KeyError) as exc:
            logger.warning("Could not read trash manifest %s: %s", manifest_path, exc)
            continue
        summaries.append(
            TrashOperationSummary(
                operation_id=manifest.operation_id,
                kind=manifest.kind,
                created_at=manifest.created_at,
                file_count=len(manifest.files),
                total_bytes=manifest.total_bytes,
                finalized=manifest.finalized,
            )
        )
    summaries.sort(key=lambda s: s.created_at, reverse=True)
    return summaries


@one_at_a_time("an undo", "root")
def undo(
    root: Path,
    operation_id: str | None = None,
    *,
    reporter: ProgressReporter = NULL_REPORTER,
) -> UndoReport:
    """Restore every file from a trash operation to its original path.

    ``operation_id`` defaults to the most recent operation. Idempotent: entries already
    ``"restored"`` are skipped, so re-running after a crash (or calling it twice) is safe —
    the manifest, not memory, is the source of truth, so this also works after a restart.
    If the original path is now occupied by a different file, the restore lands alongside
    it with a `` (restored)`` suffix rather than overwriting, and is reported via
    :attr:`UndoReport.renamed`.
    """
    root = _with_trash(root)
    if operation_id is None:
        ops = list_operations(root)
        if not ops:
            raise TrashOperationNotFoundError(f"No trash operations found under {root}")
        operation_id = ops[0].operation_id

    manifest = _load_manifest(root, operation_id)
    backend = _get_backend(manifest.backend)
    report = UndoReport()

    try:
        for entry in manifest.files:
            if entry.status == "restored":
                report.already_restored += 1
            elif entry.status == "trashed":
                _restore_entry(entry, backend, report, reporter)
    finally:
        _write_manifest(manifest)
        if report.restored or report.failed:
            failed = f" {history.count(report.failed)} failed." if report.failed else ""
            history.note(
                f"{history.count(report.restored)} put back from the trash of "
                f"{history.names(root)}.{failed}",
                root,
                problem=bool(report.failed),
            )
    return report


def _restore_entry(
    entry: TrashedFile, backend: TrashBackend, report: UndoReport, reporter: ProgressReporter
) -> None:
    """Restore one trashed file. On failure the entry stays ``"trashed"`` so undo can retry."""
    target = _resolve_collision(entry.original_path)
    try:
        if entry.trash_path is not None and not entry.trash_path.exists():
            raise FileNotFoundError(f"not found in the trash: {entry.trash_path}")
        # Only the OS backend tracks no path, and it refuses to restore regardless.
        backend.restore(entry.trash_path or entry.original_path, target)
    except (OSError, TrashRestoreUnsupported) as exc:
        entry.error = str(exc)
        report.failed += 1
        report.failed_files.append(str(entry.original_path))
        log_and_report(
            logger,
            reporter,
            logging.WARNING,
            f"Restore failed for {entry.original_path}: {exc}",
        )
        return

    entry.status, entry.error = "restored", None
    if target != entry.original_path:
        entry.restored_path = target
        report.renamed += 1
        log_and_report(
            logger,
            reporter,
            logging.WARNING,
            f"{entry.original_path} was occupied — restored to {target}",
        )
    report.restored += 1
    reporter.on_file(target, entry.size)


@one_at_a_time("emptying the trash", "root")
def purge(
    root: Path, *, older_than: timedelta, reporter: ProgressReporter = NULL_REPORTER
) -> PurgeReport:
    """Permanently delete trash operations older than ``older_than``. Irreversible.

    Never invoked automatically without a caller-supplied retention — the CLI requires
    confirmation and the GUI gates this on the user-configured Settings retention.
    """
    root = _with_trash(root)
    cutoff = datetime.now(UTC) - older_than
    report = PurgeReport()
    for summary in list_operations(root):
        if summary.created_at >= cutoff:
            continue
        op_dir = root / _PHOTORGANIZER_DIR / _TRASH_DIR / summary.operation_id
        try:
            manifest = _load_manifest(root, summary.operation_id)
            gone = [e.size for e in manifest.files if e.status == "trashed"]
            if _is_deliberate_deletion(summary.kind):
                _add_missing_checksums(manifest)
                _remember_deletions(root, manifest)
            shutil.rmtree(op_dir)
        except OSError as exc:
            report.failed.append(summary.operation_id)
            log_and_report(
                logger,
                reporter,
                logging.WARNING,
                f"Could not purge trash operation {summary.operation_id}: {exc}",
            )
            continue
        report.purged_operations += 1
        report.purged_files += len(gone)
        report.freed_bytes += sum(gone)
        log_and_report(
            logger,
            reporter,
            logging.INFO,
            f"Purged trash operation {summary.operation_id} ({len(gone)} file(s), "
            f"{sum(gone)} bytes)",
        )
    if report.purged_files:
        history.note(
            f"{history.count(report.purged_files)} deleted for good from the trash of "
            f"{history.names(root)}, {humanize.naturalsize(report.freed_bytes)} freed.",
            root,
        )
    return report


def _is_deliberate_deletion(kind: str) -> bool:
    """Whether an operation means "the user wants this file gone".

    Files a sync or a "replace" moved aside don't count: they were superseded, and sync must
    remain free to put that content back.
    """
    return kind.startswith(("clean", "dedupe"))


def _add_missing_checksums(manifest: TrashManifest) -> None:
    """Hash trashed files whose content was unknown when they were deleted, and save that.

    Cleaning up a library before its first index would otherwise go unrecorded, and the next
    sync would bring every deleted file back from the other drive.
    """
    missing = [
        e
        for e in manifest.files
        if e.status == "trashed" and e.checksum is None and e.trash_path is not None
    ]
    if not missing:
        return
    logger.info("Hashing %d file(s) in the trash (%s)", len(missing), manifest.operation_id)
    for entry in missing:
        assert entry.trash_path is not None
        with contextlib.suppress(OSError):
            entry.checksum = _index_checksum(entry.trash_path)
    _write_manifest(manifest)


def _index_checksum(path: Path) -> str:
    """The checksum the content index would record for ``path``."""
    h = hashlib.blake2b(digest_size=_INDEX_DIGEST_SIZE)
    with path.open("rb") as f:
        while chunk := f.read(_HASH_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _remember_deletions(root: Path, manifest: TrashManifest) -> None:
    records.append(
        root / _PHOTORGANIZER_DIR / _DELETED_LOG,
        (
            {
                "path": _portable(entry.original_path, root),
                "checksum": entry.checksum,
                "deleted_at": manifest.created_at.isoformat(),
            }
            for entry in manifest.files
            if entry.status == "trashed" and entry.checksum is not None
        ),
    )


def forget_deletions(root: Path, files: Iterable[tuple[str, str]]) -> None:
    """Record that deleted files, given as ``(relative path, checksum)``, are in the library again.

    From now on :func:`deleted_files` leaves them out, unless they are deleted once more.
    """
    now = datetime.now(UTC).isoformat()
    records.append(
        root / _PHOTORGANIZER_DIR / _DELETED_LOG,
        ({"path": path, "checksum": checksum, "returned_at": now} for path, checksum in files),
    )


def deleted_files(root: Path) -> set[tuple[str, str]]:
    """``(relative path, checksum)`` of every file deliberately deleted from this library.

    Covers operations still in the trash and ones already purged. Files that were restored or
    otherwise came back since (see :func:`forget_deletions`) drop out. A trashed file that can't
    be read is left out too — sync then treats the other drive's copy as something to bring back,
    which is the safe way to be wrong.
    """
    deleted: dict[tuple[str, str], datetime] = {}
    returned: dict[tuple[str, str], datetime] = {}

    def note(times: dict[tuple[str, str], datetime], key: tuple[str, str], when: datetime) -> None:
        times[key] = max(when, times.get(key, when))

    for record in records.read(root / _PHOTORGANIZER_DIR / _DELETED_LOG):
        key = (str(record.get("path")), str(record.get("checksum")))
        if "returned_at" in record:
            note(returned, key, _parse_time(record["returned_at"]))
        else:
            note(deleted, key, _parse_time(record.get("deleted_at")))
    for summary in list_operations(root):
        if not _is_deliberate_deletion(summary.kind):
            continue
        manifest = _load_manifest(root, summary.operation_id)
        _add_missing_checksums(manifest)
        for entry in manifest.files:
            if entry.status == "trashed" and entry.checksum is not None:
                key = (str(_portable(entry.original_path, root)), entry.checksum)
                note(deleted, key, manifest.created_at)
    return {k for k, when in deleted.items() if k not in returned or returned[k] < when}


def _parse_time(value: object) -> datetime:
    """An ISO time from a log line; the distant past if it is missing or unreadable."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def trash_size(root: Path) -> int:
    """Total bytes of trashed *content* currently held under ``root`` (manifests excluded)."""
    root = _with_trash(root)
    trash_dir = root / _PHOTORGANIZER_DIR / _TRASH_DIR
    if not trash_dir.is_dir():
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(trash_dir):
        for name in filenames:
            if name in (_MANIFEST_NAME, _JOURNAL_NAME):
                continue
            with contextlib.suppress(OSError):
                total += (Path(dirpath) / name).stat().st_size
    return total
