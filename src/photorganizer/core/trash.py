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
before any file moves (:func:`begin`), then re-persisted after each file as it lands
(:func:`commit`), so the manifest on disk is always an accurate record of what has
actually happened: a crash leaves pending entries untouched at their original path and
trashed entries safely in the trash, never a state where a file is neither. Checksums are
recorded only when the caller already knows one (typically from the content index) —
:func:`trash` never hashes a file just to delete it.

Moves are a same-filesystem rename by default; crossing filesystems (e.g. trash on another
drive) falls back to copy + fsync + verify-by-hash + delete-original, so a disk-full or
crashed cross-filesystem move never touches the original until the copy is confirmed
byte-identical.

Undo
----
:func:`undo` restores a whole operation, idempotently — already-restored entries are
skipped, so re-running after a crash or calling it twice is safe. If the original path is
occupied by a newer file, the restore lands alongside it with a `` (restored)`` suffix
rather than overwriting.

:func:`purge` permanently deletes operations older than a retention window; it is never
called automatically without a caller-supplied ``older_than`` — the frontends gate it on a
user-configured retention setting.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal, Protocol

from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report

logger = logging.getLogger(__name__)

_SCHEMA_VERSION: Final = 1
_PHOTORGANIZER_DIR: Final = ".photorganizer"
_TRASH_DIR: Final = "trash"
_MANIFEST_NAME: Final = "manifest.json"
_TMP_SUFFIX: Final = ".trash-tmp"
_HASH_CHUNK: Final = 1 << 20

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

    def to_json(self) -> dict[str, object]:
        return {
            "original_path": str(self.original_path),
            "trash_path": str(self.trash_path) if self.trash_path is not None else None,
            "size": self.size,
            "checksum": self.checksum,
            "status": self.status,
            "restored_path": str(self.restored_path) if self.restored_path is not None else None,
            "error": self.error,
        }

    @staticmethod
    def from_json(data: dict[str, object]) -> TrashedFile:
        trash_path = data.get("trash_path")
        restored_path = data.get("restored_path")
        return TrashedFile(
            original_path=Path(str(data["original_path"])),
            trash_path=Path(str(trash_path)) if trash_path else None,
            size=int(data.get("size", 0)),  # type: ignore[call-overload]
            checksum=data.get("checksum"),  # type: ignore[arg-type]
            status=data.get("status", "pending"),  # type: ignore[arg-type]
            restored_path=Path(str(restored_path)) if restored_path else None,
            error=data.get("error"),  # type: ignore[arg-type]
        )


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
            "files": [f.to_json() for f in self.files],
        }

    @staticmethod
    def from_json(root: Path, data: dict[str, object]) -> TrashManifest:
        files_data = data.get("files", [])
        assert isinstance(files_data, list)
        return TrashManifest(
            operation_id=str(data["operation_id"]),
            kind=str(data["kind"]),
            root=root,
            backend=data.get("backend", "managed"),  # type: ignore[arg-type]
            created_at=datetime.fromisoformat(str(data["created_at"])),
            files=[TrashedFile.from_json(f) for f in files_data],
            finalized=bool(data.get("finalized", False)),
            schema_version=int(
                data.get("schema_version", _SCHEMA_VERSION)  # type: ignore[call-overload]
            ),
        )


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
    """Atomically (write-tmp, then replace) persist the manifest — never a partial write."""
    manifest.operation_dir.mkdir(parents=True, exist_ok=True)
    tmp = manifest.manifest_path.with_name(_MANIFEST_NAME + _TMP_SUFFIX)
    tmp.write_text(json.dumps(manifest.to_json(), indent=2), encoding="utf-8")
    tmp.replace(manifest.manifest_path)


def _load_manifest(root: Path, operation_id: str) -> TrashManifest:
    manifest_path = root / _PHOTORGANIZER_DIR / _TRASH_DIR / operation_id / _MANIFEST_NAME
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise TrashOperationNotFoundError(
            f"No trash operation {operation_id!r} under {root}"
        ) from exc
    return TrashManifest.from_json(root, data)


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
    """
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

    Re-persists the manifest after *each* file, so the file on disk is always an accurate
    record of what has actually moved — safe to interrupt and safe to call again
    (:func:`resume`): already-settled entries (``"trashed"``, ``"failed"``, ``"restored"``)
    are skipped.
    """
    backend = _get_backend(manifest.backend)
    for entry in manifest.files:
        if entry.status != "pending":
            continue
        try:
            if not entry.original_path.exists():
                raise FileNotFoundError(entry.original_path)
            relative = (
                entry.trash_path.relative_to(manifest.operation_dir).as_posix()
                if entry.trash_path is not None
                else entry.original_path.name
            )
            actual = backend.send(entry.original_path, manifest.operation_dir, relative)
            entry.trash_path = actual
            entry.status = "trashed"
            reporter.on_file(entry.original_path, entry.size)
        except OSError as exc:
            entry.status = "failed"
            entry.error = str(exc)
            log_and_report(
                logger, reporter, logging.WARNING, f"Failed to trash {entry.original_path}: {exc}"
            )
        _write_manifest(manifest)
    manifest.finalized = True
    _write_manifest(manifest)
    return manifest


def resume(
    root: Path, operation_id: str, *, reporter: ProgressReporter = NULL_REPORTER
) -> TrashManifest:
    """Finish an operation interrupted mid-:func:`commit` (a no-op if already finalized)."""
    return commit(_load_manifest(root, operation_id), reporter=reporter)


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


# --- Public API: list / undo / purge ----------------------------------------------------


def list_operations(root: Path) -> list[TrashOperationSummary]:
    """List every trash operation under ``root``, newest first."""
    trash_dir = root / _PHOTORGANIZER_DIR / _TRASH_DIR
    if not trash_dir.is_dir():
        return []
    summaries: list[TrashOperationSummary] = []
    for op_dir in trash_dir.iterdir():
        manifest_path = op_dir / _MANIFEST_NAME
        if not manifest_path.is_file():
            continue
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Could not read trash manifest %s: %s", manifest_path, exc)
            continue
        manifest = TrashManifest.from_json(root, data)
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
    if operation_id is None:
        ops = list_operations(root)
        if not ops:
            raise TrashOperationNotFoundError(f"No trash operations found under {root}")
        operation_id = ops[0].operation_id

    manifest = _load_manifest(root, operation_id)
    backend = _get_backend(manifest.backend)
    report = UndoReport()

    for entry in manifest.files:
        if entry.status == "restored":
            report.already_restored += 1
            continue
        if entry.status != "trashed":
            continue
        if entry.trash_path is None or not entry.trash_path.exists():
            entry.status = "failed"
            entry.error = "trash file missing"
            report.failed += 1
            report.failed_files.append(str(entry.original_path))
            _write_manifest(manifest)
            continue

        target = _resolve_collision(entry.original_path)
        try:
            backend.restore(entry.trash_path, target)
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
            _write_manifest(manifest)
            continue

        entry.status = "restored"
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
        _write_manifest(manifest)

    return report


def purge(
    root: Path, *, older_than: timedelta, reporter: ProgressReporter = NULL_REPORTER
) -> PurgeReport:
    """Permanently delete trash operations older than ``older_than``. Irreversible.

    Never invoked automatically without a caller-supplied retention — the CLI requires
    confirmation and the GUI gates this on the user-configured Settings retention.
    """
    cutoff = datetime.now(UTC) - older_than
    report = PurgeReport()
    for summary in list_operations(root):
        if summary.created_at >= cutoff:
            continue
        op_dir = root / _PHOTORGANIZER_DIR / _TRASH_DIR / summary.operation_id
        try:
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
        report.freed_bytes += summary.total_bytes
        log_and_report(
            logger,
            reporter,
            logging.INFO,
            f"Purged trash operation {summary.operation_id} ({summary.file_count} file(s), "
            f"{summary.total_bytes} bytes)",
        )
    return report


def trash_size(root: Path) -> int:
    """Total bytes of trashed *content* currently held under ``root`` (manifests excluded)."""
    trash_dir = root / _PHOTORGANIZER_DIR / _TRASH_DIR
    if not trash_dir.is_dir():
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(trash_dir):
        for name in filenames:
            if name == _MANIFEST_NAME:
                continue
            with contextlib.suppress(OSError):
                total += (Path(dirpath) / name).stat().st_size
    return total
