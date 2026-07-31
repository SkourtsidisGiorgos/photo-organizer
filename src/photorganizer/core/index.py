"""Persistent content index for photo libraries: checksums, integrity verification.

Provides incremental indexing (hash only new/changed files), bitrot detection
(re-hash and compare), and cheap status queries. Uses SQLite stored under
``<root>/.photorganizer/index.sqlite3`` with paths relative to the library root
for portability across mount points and OSes.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Protocol, runtime_checkable

from photorganizer.core.dates import resolve_taken_date
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import SUPPORTED, DateSource, OperationResult

logger = logging.getLogger(__name__)

#: Index schema version — increment on breaking changes.
#:
#: v2 adds ``taken_at``/``date_source`` columns so the dashboard (prompt 07) gets capture
#: dates for free from the index instead of re-reading EXIF on every stats refresh. v1 ->
#: v2 is a live migration (see :meth:`IndexDB._ensure_schema`): existing rows simply gain
#: NULL date columns, backfilled lazily by :func:`update` the next time it runs.
_INDEX_VERSION: Final = 2

#: Current hash algorithm (stored per-entry so it can evolve).
_HASH_ALGORITHM: Final = "blake2b"

#: Hash digest length for BLAKE2b (256 bits = 32 bytes).
_DIGEST_SIZE: Final = 32

#: Bytes read per chunk while hashing — keeps memory flat regardless of file size.
_CHUNK_SIZE: Final = 64 * 1024

#: Rows written per SQLite commit — bounds the work lost if a run is killed mid-batch.
_BATCH_SIZE: Final = 100

#: State directory name, created at the library root.
_PHOTORGANIZER_DIR: Final = ".photorganizer"

#: Index filename, relative to the library root.
_INDEX_FILENAME: Final = f"{_PHOTORGANIZER_DIR}/index.sqlite3"


@runtime_checkable
class CancellableToken(Protocol):
    """A token polled during long operations to support cooperative cancellation."""

    def is_cancelled(self) -> bool:
        """Return True if the operation should abort."""
        ...


class _NullCancellableToken:
    """A token that never cancels — the default when a caller doesn't care."""

    def is_cancelled(self) -> bool:
        return False


_null_token: CancellableToken = _NullCancellableToken()


class _Cancelled(Exception):
    """Raised internally to unwind out of a hash operation on cancellation."""


# --- Result models -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IndexEntry:
    """A single file's record in the content index.

    Paths are stored relative to the library root (``/``-separated) so the index
    survives the library being remounted at a different absolute path.
    """

    relative_path: str
    size: int
    mtime_ns: int
    hash_algo: str
    digest: bytes
    hashed_at: datetime
    verified_at: datetime | None
    #: Cached capture date + source (see :mod:`photorganizer.core.dates`), populated by
    #: :func:`update` when it hashes a file. ``None`` on rows indexed before this field
    #: existed and not yet backfilled — callers (e.g. ``core/stats.py``) must handle that.
    taken_at: datetime | None = None
    date_source: DateSource | None = None


@dataclass(slots=True)
class UpdateReport:
    """Summary of an index update operation."""

    added: int = 0
    updated: int = 0
    removed: int = 0
    failed: int = 0
    failed_files: list[str] = field(default_factory=list)
    total_bytes: int = 0
    duration_seconds: float = 0.0

    @property
    def processed(self) -> int:
        """Total files hashed (added or updated)."""
        return self.added + self.updated


@dataclass(frozen=True, slots=True)
class CorruptedFile:
    """A file whose checksum changed despite unchanged size/mtime — bitrot."""

    relative_path: str
    stored_digest: bytes
    actual_digest: bytes


@dataclass(slots=True)
class VerifyReport:
    """Summary of a bitrot verification run."""

    verified: int = 0
    corrupted: int = 0
    unreadable: int = 0
    skipped: int = 0
    corrupted_files: list[CorruptedFile] = field(default_factory=list)
    unreadable_files: list[str] = field(default_factory=list)
    duration_seconds: float = 0.0


@dataclass(slots=True)
class IndexStatus:
    """Cheap status summary without hashing."""

    total_files: int = 0
    indexed_files: int = 0
    pending_new: int = 0
    pending_changed: int = 0
    missing_files: int = 0
    last_update: datetime | None = None
    last_verify: datetime | None = None


# --- Index database ------------------------------------------------------------


class IndexDB:
    """SQLite index storage backend.

    One database per library root, stored at ``<root>/.photorganizer/index.sqlite3``.
    All paths are stored relative to the root, normalized to forward slashes.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self._db_path = root / _INDEX_FILENAME
        self._conn: sqlite3.Connection | None = None

    def _require_conn(self) -> sqlite3.Connection:
        """Return the open connection, asserting it has been established.

        Centralizes the ``sqlite3.Connection | None`` narrowing needed by every
        method that touches the database, so mypy sees a concrete ``Connection``.
        """
        assert self._conn is not None
        return self._conn

    def _ensure_schema(self) -> None:
        conn = self._require_conn()
        conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        if row is None:
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (_INDEX_VERSION,))
        elif row[0] == 1:
            self._migrate_v1_to_v2(conn)
        elif row[0] != _INDEX_VERSION:
            raise ValueError(
                f"Index version mismatch: expected {_INDEX_VERSION}, got {row[0]}. "
                f"Rebuild the index by deleting {_INDEX_FILENAME}"
            )

        conn.execute(
            """CREATE TABLE IF NOT EXISTS files (
                relative_path TEXT PRIMARY KEY,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                hash_algo TEXT NOT NULL,
                digest BLOB NOT NULL,
                hashed_at TEXT NOT NULL,
                verified_at TEXT,
                taken_at TEXT,
                date_source TEXT
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_verified_at ON files(verified_at)")
        conn.commit()

    @staticmethod
    def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
        """In-place migration: add nullable date columns, bump the stored version.

        Existing rows get ``taken_at``/``date_source`` = NULL; :func:`update` backfills them
        the next time it runs (a one-time cost per file, same as a first index build).
        """
        existing = {row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
        if "taken_at" not in existing:
            conn.execute("ALTER TABLE files ADD COLUMN taken_at TEXT")
        if "date_source" not in existing:
            conn.execute("ALTER TABLE files ADD COLUMN date_source TEXT")
        conn.execute("UPDATE schema_version SET version = ?", (_INDEX_VERSION,))
        conn.commit()
        logger.info("Migrated index schema v1 -> v2 (added taken_at/date_source columns).")

    def __enter__(self) -> IndexDB:
        self._conn = sqlite3.connect(self._db_path)
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._ensure_schema()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def get_all_entries(self) -> list[IndexEntry]:
        """Load every indexed file."""
        conn = self._require_conn()
        cur = conn.execute(
            "SELECT relative_path, size, mtime_ns, hash_algo, digest, hashed_at, verified_at, "
            "taken_at, date_source FROM files"
        )
        return [
            IndexEntry(
                relative_path=row[0],
                size=row[1],
                mtime_ns=row[2],
                hash_algo=row[3],
                digest=row[4],
                hashed_at=datetime.fromisoformat(row[5]),
                verified_at=datetime.fromisoformat(row[6]) if row[6] else None,
                taken_at=datetime.fromisoformat(row[7]) if row[7] else None,
                date_source=row[8],
            )
            for row in cur.fetchall()
        ]

    def upsert(self, entry: IndexEntry) -> None:
        """Insert or replace an entry."""
        conn = self._require_conn()
        conn.execute(
            """INSERT OR REPLACE INTO files
                (relative_path, size, mtime_ns, hash_algo, digest, hashed_at, verified_at,
                 taken_at, date_source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                entry.relative_path,
                entry.size,
                entry.mtime_ns,
                entry.hash_algo,
                entry.digest,
                entry.hashed_at.isoformat(),
                entry.verified_at.isoformat() if entry.verified_at else None,
                entry.taken_at.isoformat() if entry.taken_at else None,
                entry.date_source,
            ),
        )

    def remove(self, relative_path: str) -> None:
        """Delete an entry by relative path."""
        conn = self._require_conn()
        conn.execute("DELETE FROM files WHERE relative_path = ?", (relative_path,))

    def commit(self) -> None:
        """Commit the pending transaction."""
        if self._conn is not None:
            self._conn.commit()


# --- Hashing ---------------------------------------------------------------------


def _hash_file(path: Path, token: CancellableToken | None = None) -> bytes:
    """Compute the BLAKE2b digest of a file, streamed in chunks.

    Never loads the whole file into memory. Raises ``OSError`` on read failure and
    ``_Cancelled`` if ``token`` reports cancellation mid-read.
    """
    h = hashlib.blake2b(digest_size=_DIGEST_SIZE)
    with path.open("rb") as f:
        while True:
            if token is not None and token.is_cancelled():
                raise _Cancelled()
            data = f.read(_CHUNK_SIZE)
            if not data:
                break
            h.update(data)
    return h.digest()


# --- Discovery ---------------------------------------------------------------------


def _ensure_index_dir(root: Path) -> None:
    (root / _PHOTORGANIZER_DIR).mkdir(exist_ok=True)


def _discover_files(root: Path) -> Iterator[tuple[Path, int, int]]:
    """Yield ``(path, size, mtime_ns)`` for supported files under ``root``.

    Excludes ``.photorganizer/``. Directory symlinks are not followed (loop risk);
    file symlinks are skipped entirely. Unreadable entries are skipped with a warning.
    """
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirpath_p = Path(dirpath)
        if dirpath_p == root:
            dirnames[:] = [d for d in dirnames if d != _PHOTORGANIZER_DIR]

        for name in filenames:
            path = dirpath_p / name
            if path.is_symlink():
                logger.debug("Skipping symlink %s", path)
                continue
            if path.suffix.lower() not in SUPPORTED:
                continue
            try:
                stat = path.stat()
            except OSError as exc:
                logger.warning("Skipping unreadable %s: %s", path, exc)
                continue
            yield path, stat.st_size, stat.st_mtime_ns


def _backfill_missing_dates(db: IndexDB, root: Path, token: CancellableToken) -> int:
    """Resolve capture dates for rows indexed before ``taken_at``/``date_source`` existed.

    A no-op once every row has been backfilled once — after that, :func:`update` already
    resolves the date of every new/changed file as it hashes it, so this only ever has
    work to do right after a v1 -> v2 schema migration (see :meth:`IndexDB._ensure_schema`).
    """
    stale = [e for e in db.get_all_entries() if e.taken_at is None]
    count = 0
    batch = 0
    for entry in stale:
        if token.is_cancelled():
            break
        date_result = resolve_taken_date(root / entry.relative_path)
        db.upsert(
            IndexEntry(
                relative_path=entry.relative_path,
                size=entry.size,
                mtime_ns=entry.mtime_ns,
                hash_algo=entry.hash_algo,
                digest=entry.digest,
                hashed_at=entry.hashed_at,
                verified_at=entry.verified_at,
                taken_at=date_result.taken,
                date_source=date_result.source,
            )
        )
        count += 1
        batch += 1
        if batch >= _BATCH_SIZE:
            db.commit()
            batch = 0
    db.commit()
    if count:
        logger.info("Backfilled capture dates for %d previously-uncached file(s).", count)
    return count


def index_exists(root: Path) -> bool:
    """Whether a content index database exists under ``root``.

    Cheap existence check (no I/O beyond a stat) — used by callers such as
    ``core/stats.py`` that need to choose between the index-backed fast path and a live
    scan without paying for a full :func:`status` walk just to find out.
    """
    return (root / _INDEX_FILENAME).exists()


# --- Public API ----------------------------------------------------------------------


def update(
    root: Path,
    *,
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> UpdateReport:
    """Bring the library's index up to date.

    New files are hashed and added, changed files (size or mtime differs) are
    re-hashed, deleted files are dropped from the index, and unchanged files are
    left alone — the fast path that makes daily use viable on large libraries.
    """
    token = is_cancelled if is_cancelled is not None else _null_token
    _ensure_index_dir(root)
    report = UpdateReport()
    start = time.time()

    disk_files: dict[str, tuple[Path, int, int]] = {}
    for path, size, mtime_ns in _discover_files(root):
        if token.is_cancelled():
            return report
        disk_files[path.relative_to(root).as_posix()] = (path, size, mtime_ns)

    with IndexDB(root) as db:
        indexed = {e.relative_path: e for e in db.get_all_entries()}

        to_hash = [
            rel
            for rel, (_, size, mtime_ns) in disk_files.items()
            if rel not in indexed or indexed[rel].size != size or indexed[rel].mtime_ns != mtime_ns
        ]
        deleted = [rel for rel in indexed if rel not in disk_files]

        progress.on_start(len(to_hash), 0)
        batch = 0

        for rel in to_hash:
            if token.is_cancelled():
                break
            path, size, mtime_ns = disk_files[rel]
            try:
                digest = _hash_file(path, token)
            except _Cancelled:
                break
            except OSError as exc:
                report.failed += 1
                report.failed_files.append(rel)
                log_and_report(logger, progress, logging.WARNING, f"Hash failed for {rel}: {exc}")
                continue

            if rel in indexed:
                report.updated += 1
            else:
                report.added += 1
            report.total_bytes += size

            # Resolved once, here, while the file is already being read for its hash — this
            # is what makes the dashboard's stats "instant" from the index (no per-refresh
            # EXIF re-read). See DateSource for what each source means.
            date_result = resolve_taken_date(path)

            db.upsert(
                IndexEntry(
                    relative_path=rel,
                    size=size,
                    mtime_ns=mtime_ns,
                    hash_algo=_HASH_ALGORITHM,
                    digest=digest,
                    hashed_at=datetime.now(UTC),
                    verified_at=None,
                    taken_at=date_result.taken,
                    date_source=date_result.source,
                )
            )
            progress.on_file(path, size)
            batch += 1
            if batch >= _BATCH_SIZE:
                db.commit()
                batch = 0

        for rel in deleted:
            if token.is_cancelled():
                break
            db.remove(rel)
            report.removed += 1
            batch += 1
            if batch >= _BATCH_SIZE:
                db.commit()
                batch = 0

        db.commit()

        if not token.is_cancelled():
            _backfill_missing_dates(db, root, token)

    report.duration_seconds = time.time() - start
    progress.on_done(
        OperationResult(
            processed=report.processed,
            failed=report.failed,
            total_bytes=report.total_bytes,
            duration_seconds=report.duration_seconds,
            failed_files=[Path(p) for p in report.failed_files],
        )
    )
    return report


def verify(
    root: Path,
    *,
    since: timedelta | None = None,
    progress: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> VerifyReport:
    """Re-hash indexed files and compare against stored checksums (bitrot check).

    A digest mismatch on a file whose size and mtime are unchanged is corruption,
    never auto-repaired here — that is the sync engine's job. ``since`` skips files
    verified within that window, so a periodic "verify anything older than 90 days"
    run stays cheap.
    """
    token = is_cancelled if is_cancelled is not None else _null_token
    report = VerifyReport()
    start = time.time()
    cutoff = datetime.now(UTC) - since if since else None

    with IndexDB(root) as db:
        entries = db.get_all_entries()
        progress.on_start(len(entries), 0)
        batch = 0

        for entry in entries:
            if token.is_cancelled():
                break

            if cutoff and entry.verified_at and entry.verified_at >= cutoff:
                report.skipped += 1
                continue

            path = root / entry.relative_path
            try:
                if path.is_symlink() or not path.is_file():
                    report.unreadable += 1
                    report.unreadable_files.append(entry.relative_path)
                    continue
                stat = path.stat()
            except OSError as exc:
                report.unreadable += 1
                report.unreadable_files.append(entry.relative_path)
                logger.warning("Cannot stat %s: %s", entry.relative_path, exc)
                continue

            if stat.st_size != entry.size or stat.st_mtime_ns != entry.mtime_ns:
                # Changed since indexing — an edit, not corruption. update() handles it.
                report.skipped += 1
                continue

            try:
                actual_digest = _hash_file(path, token)
            except _Cancelled:
                break
            except OSError as exc:
                report.unreadable += 1
                report.unreadable_files.append(entry.relative_path)
                logger.warning("Hash failed during verify %s: %s", entry.relative_path, exc)
                continue

            progress.on_file(path, entry.size)

            if actual_digest != entry.digest:
                report.corrupted += 1
                report.corrupted_files.append(
                    CorruptedFile(
                        relative_path=entry.relative_path,
                        stored_digest=entry.digest,
                        actual_digest=actual_digest,
                    )
                )
                log_and_report(
                    logger,
                    progress,
                    logging.ERROR,
                    f"CORRUPTION detected: {entry.relative_path} "
                    f"(size/mtime unchanged but digest differs)",
                )
                continue

            report.verified += 1
            db.upsert(
                IndexEntry(
                    relative_path=entry.relative_path,
                    size=entry.size,
                    mtime_ns=entry.mtime_ns,
                    hash_algo=entry.hash_algo,
                    digest=entry.digest,
                    hashed_at=entry.hashed_at,
                    verified_at=datetime.now(UTC),
                )
            )
            batch += 1
            if batch >= _BATCH_SIZE:
                db.commit()
                batch = 0

        db.commit()

    report.duration_seconds = time.time() - start
    progress.on_done(
        OperationResult(
            processed=report.verified,
            skipped=report.skipped,
            failed=report.corrupted + report.unreadable,
            duration_seconds=report.duration_seconds,
        )
    )
    return report


def status(root: Path) -> IndexStatus:
    """Return a cheap status summary without hashing anything."""
    st = IndexStatus()

    if not (root / _INDEX_FILENAME).exists():
        return st

    disk_files: dict[str, tuple[int, int]] = {}
    try:
        for path, size, mtime_ns in _discover_files(root):
            disk_files[path.relative_to(root).as_posix()] = (size, mtime_ns)
    except OSError:
        return st
    st.total_files = len(disk_files)

    try:
        with IndexDB(root) as db:
            entries = db.get_all_entries()
    except sqlite3.DatabaseError as exc:
        logger.warning("Cannot read index at %s: %s", root / _INDEX_FILENAME, exc)
        return st

    st.indexed_files = len(entries)
    indexed = {e.relative_path: e for e in entries}

    if entries:
        st.last_update = max(e.hashed_at for e in entries)
        verified_ats = [e.verified_at for e in entries if e.verified_at]
        st.last_verify = max(verified_ats, default=None)

    disk_set = set(disk_files.keys())
    indexed_set = set(indexed.keys())

    st.pending_new = len(disk_set - indexed_set)
    st.missing_files = len(indexed_set - disk_set)
    st.pending_changed = sum(
        1
        for rel in disk_set & indexed_set
        if indexed[rel].size != disk_files[rel][0] or indexed[rel].mtime_ns != disk_files[rel][1]
    )

    return st
