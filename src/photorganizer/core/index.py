"""Persistent content index for photo libraries: checksums, integrity verification.

Provides incremental indexing (hash only new/changed files), bitrot detection
(re-hash and compare), and cheap status queries. Uses SQLite stored under
``<root>/.photorganizer/index.sqlite3`` with paths relative to the library root
for portability across mount points and OSes.

The index covers **every** file in the library, not only recognized photo formats: it is what
sync compares, and "your two drives are identical" must not quietly mean "except for the files
I don't know". Only OS litter and the app's own state are left out (see ``core/scan.py``).

A file or folder that cannot be *read* is reported as such and never treated as deleted. The
sync engine depends on that distinction: a failing disk must not look like a cleaned-up one.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

from photorganizer.core import history, library
from photorganizer.core.busy import one_at_a_time
from photorganizer.core.dates import resolve_taken_date
from photorganizer.core.scan import STATE_DIR, walk_files
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import DateSource, MediaKind, OperationResult

logger = logging.getLogger(__name__)

#: Index schema version — increment on breaking changes.
#:
#: v2 adds ``taken_at``/``date_source`` columns so the dashboard (prompt 07) gets capture
#: dates for free from the index instead of re-reading EXIF on every stats refresh. v1 ->
#: v2 is a live migration (see :meth:`IndexDB._ensure_schema`): existing rows simply gain
#: NULL date columns, backfilled lazily by :func:`update` the next time it runs.
#:
#: v3 has the same columns but clears the cached dates: v2 stored capture times shifted by the
#: photo's UTC offset, so they are resolved again (no re-hashing).
_INDEX_VERSION: Final = 3

#: Current hash algorithm (stored per-entry so it can evolve).
_HASH_ALGORITHM: Final = "blake2b"

#: Hash digest length for BLAKE2b (256 bits = 32 bytes).
_DIGEST_SIZE: Final = 32

#: Bytes read per chunk while hashing — keeps memory flat regardless of file size.
_CHUNK_SIZE: Final = 64 * 1024

#: Rows written per SQLite commit — bounds the work lost if a run is killed mid-batch.
_BATCH_SIZE: Final = 100

#: State directory name, created at the library root.
_PHOTORGANIZER_DIR: Final = STATE_DIR

#: Index filename, relative to the library root.
_INDEX_FILENAME: Final = f"{_PHOTORGANIZER_DIR}/{library.INDEX_FILE}"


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


class IndexUnusableError(OSError, ValueError):
    """The index can't be opened: damaged, in use elsewhere, or on a read-only drive.

    The photos themselves are never affected. The message says what to do about it.
    """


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
    #: Files found in another folder than before. Their checksums carried over.
    moved: int = 0
    removed: int = 0
    failed: int = 0
    #: Files that exist but could not be read. Whatever the index holds for them is stale.
    failed_files: list[str] = field(default_factory=list)
    #: Folders that could not be listed; everything below them is unknown, not deleted.
    unreadable_dirs: list[str] = field(default_factory=list)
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
        self._later: list[IndexEntry] = []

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
            self._migrate_v2_to_v3(conn)
        elif row[0] == 2:
            self._migrate_v2_to_v3(conn)
        elif row[0] != _INDEX_VERSION:
            raise IndexUnusableError(
                f"Index version mismatch: expected {_INDEX_VERSION}, got {row[0]}. "
                f"Rebuild the index by deleting {self._db_path}"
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
        conn.execute("UPDATE schema_version SET version = 2")
        conn.commit()
        logger.info("Migrated index schema v1 -> v2 (added taken_at/date_source columns).")

    @staticmethod
    def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
        """Forget cached capture dates (see :data:`_INDEX_VERSION`); checksums are kept."""
        conn.execute("UPDATE files SET taken_at = NULL, date_source = NULL")
        conn.execute("UPDATE schema_version SET version = 3")
        conn.commit()
        logger.info("Migrated index schema v2 -> v3 (capture dates will be re-read).")

    def __enter__(self) -> IndexDB:
        try:
            self._conn = sqlite3.connect(self._db_path)
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._ensure_schema()
        except (sqlite3.Error, ValueError) as exc:
            self.__exit__()
            if isinstance(exc, IndexUnusableError):
                raise
            raise IndexUnusableError(self._explain(exc)) from exc
        return self

    def _explain(self, exc: Exception) -> str:
        """Say what is wrong with the database file, and what to do about it."""
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return (
                f"The index of {self._root} is in use by another photorganizer window or "
                f"command. Wait for it to finish, then try again."
            )
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return (
                f"The index file {self._db_path} is damaged ({exc}). Your photos are not "
                f"affected. Delete that file to have it rebuilt. If the drive was not unplugged "
                f"while in use, check the drive as well."
            )
        return f"Cannot open the index file {self._db_path}: {exc}"

    def __exit__(self, *exc: object) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    _COLUMNS: Final = (
        "relative_path, size, mtime_ns, hash_algo, digest, hashed_at, verified_at, "
        "taken_at, date_source"
    )

    @staticmethod
    def _to_entry(row: sqlite3.Row | tuple[Any, ...]) -> IndexEntry:
        return IndexEntry(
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

    def get_all_entries(self) -> list[IndexEntry]:
        """Load every indexed file."""
        cur = self._require_conn().execute(f"SELECT {self._COLUMNS} FROM files")
        return [self._to_entry(row) for row in cur.fetchall()]

    def summary(self, since: str) -> tuple[int, int, str | None]:
        """How many files there are, how many came in after ``since``, and the oldest check.

        Times are in ISO format. A file counts as checked when it was read to get its checksum.
        """
        row = (
            self._require_conn()
            .execute(
                "SELECT COUNT(*), COALESCE(SUM(hashed_at > ?), 0), "
                "MIN(MAX(hashed_at, COALESCE(verified_at, hashed_at))) FROM files",
                (since,),
            )
            .fetchone()
        )
        return int(row[0]), int(row[1]), row[2]

    def get(self, relative_path: str) -> IndexEntry | None:
        """The record for one file, or ``None`` if it isn't indexed."""
        row = (
            self._require_conn()
            .execute(f"SELECT {self._COLUMNS} FROM files WHERE relative_path = ?", (relative_path,))
            .fetchone()
        )
        return self._to_entry(row) if row is not None else None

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

    def upsert_later(self, entry: IndexEntry) -> None:
        """Like :meth:`upsert`, for entries that take a while to find out.

        They are written together, with the next :meth:`commit`. Written one by one, the first of
        them would keep the index locked for everyone else until the last file was read.
        """
        self._later.append(entry)
        if len(self._later) >= _BATCH_SIZE:
            self.commit()

    def remove(self, relative_path: str) -> None:
        """Delete an entry by relative path."""
        conn = self._require_conn()
        conn.execute("DELETE FROM files WHERE relative_path = ?", (relative_path,))

    def commit(self) -> None:
        """Commit the pending transaction."""
        if self._conn is not None:
            for entry in self._later:
                self.upsert(entry)
            self._later.clear()
            self._conn.commit()


# --- Hashing ---------------------------------------------------------------------


def drop_page_cache(path: Path) -> None:
    """Ask the OS to forget cached pages of ``path`` so the next read hits the disk.

    Without this, re-hashing a file soon after reading or writing it only proves RAM is
    consistent. Best effort: a no-op where ``posix_fadvise`` doesn't exist.
    """
    if not hasattr(os, "posix_fadvise"):
        return
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)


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
    """Create the state folder, or explain why this library can't be worked on."""
    library.refuse_part(root)
    folder = root / _PHOTORGANIZER_DIR
    if root.is_dir() and not os.access(folder if folder.is_dir() else root, os.W_OK):
        raise IndexUnusableError(
            f"{root} is read-only, so its index can't be updated. Linux mounts a drive this way "
            f"when it finds errors on it or when Windows did not shut it down cleanly. You can "
            f"still copy photos off it with import."
        )
    folder.mkdir(exist_ok=True)


@dataclass(slots=True)
class _Unreadable:
    """Paths (relative to the root) that exist but could not be examined."""

    dirs: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)

    def covers(self, relative_path: str) -> bool:
        """Whether ``relative_path`` is unreadable itself or sits below an unreadable folder."""
        return relative_path in self.files or any(
            relative_path.startswith(f"{d}/") for d in self.dirs
        )


def _discover_files(
    root: Path, unreadable: _Unreadable | None = None
) -> Iterator[tuple[Path, int, int]]:
    """Yield ``(path, size, mtime_ns)`` for every indexable file under ``root``.

    Excludes the state directory and OS litter. Symlinks are skipped entirely. Anything that
    exists but can't be examined is recorded in ``unreadable``. If the root itself can't be
    listed this raises: an unreachable drive must not index as an empty library.
    """
    problems = unreadable if unreadable is not None else _Unreadable()

    def on_error(exc: OSError) -> None:
        folder = Path(exc.filename) if exc.filename else root
        if folder == root:
            raise exc
        problems.dirs.append(folder.relative_to(root).as_posix())
        logger.warning("Cannot read folder %s: %s", folder, exc)

    for path in walk_files(root, on_error=on_error):
        try:
            if path.is_symlink():
                logger.debug("Skipping symlink %s", path)
                continue
            stat = path.stat()
        except OSError as exc:
            problems.files.append(path.relative_to(root).as_posix())
            logger.warning("Cannot read %s: %s", path, exc)
            continue
        yield path, stat.st_size, stat.st_mtime_ns


def _capture_date(path: Path) -> tuple[datetime | None, DateSource | None]:
    """Capture date and its source for media; ``(None, None)`` for anything else."""
    if MediaKind.from_suffix(path.suffix) is None:
        return None, None
    result = resolve_taken_date(path)
    return result.taken, result.source


def _backfill_missing_dates(db: IndexDB, root: Path, token: CancellableToken) -> int:
    """Resolve capture dates for rows indexed before ``taken_at``/``date_source`` existed.

    A no-op once every row has been backfilled once — after that, :func:`update` already
    resolves the date of every new/changed file as it hashes it, so this only ever has
    work to do right after a v1 -> v2 schema migration (see :meth:`IndexDB._ensure_schema`).
    """
    stale = [
        e
        for e in db.get_all_entries()
        if e.taken_at is None and MediaKind.from_suffix(Path(e.relative_path).suffix) is not None
    ]
    count = 0
    for entry in stale:
        if token.is_cancelled():
            break
        taken_at, date_source = _capture_date(root / entry.relative_path)
        db.upsert_later(replace(entry, taken_at=taken_at, date_source=date_source))
        count += 1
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


def checksum(path: Path) -> str:
    """Read a file and return its checksum as the index records it, in hex."""
    return _hash_file(path).hex()


def entry_lookup(root: Path) -> Callable[[Path], IndexEntry | None]:
    """A cheap ``path -> index record`` function; never reads a file's content.

    Returns ``None`` for files the index doesn't know or that changed since they were indexed.
    ``root`` can be a folder inside the library.
    """
    root = library.home_of(root)
    known: dict[str, IndexEntry] = {}
    if index_exists(root):
        try:
            with IndexDB(root) as db:
                known = {e.relative_path: e for e in db.get_all_entries()}
        except (sqlite3.Error, ValueError) as exc:
            logger.warning("Cannot read index at %s: %s", root / _INDEX_FILENAME, exc)

    def lookup(path: Path) -> IndexEntry | None:
        try:
            entry = known.get(path.relative_to(root).as_posix())
            if entry is None:
                return None
            stat = path.stat()
        except (OSError, ValueError):
            return None
        if stat.st_size != entry.size or stat.st_mtime_ns != entry.mtime_ns:
            return None
        return entry

    return lookup


def digest_lookup(root: Path) -> Callable[[Path], str | None]:
    """A cheap ``path -> hex digest`` function, with the limits of :func:`entry_lookup`.

    Destructive operations pass this to the trash so its manifest records *which* content was
    deleted, letting a later sync tell a deliberate deletion from a lost file.
    """
    find = entry_lookup(root)

    def lookup(path: Path) -> str | None:
        entry = find(path)
        return entry.digest.hex() if entry is not None else None

    return lookup


def _find_moved(
    new: list[str],
    vanished: list[str],
    indexed: dict[str, IndexEntry],
    disk_files: dict[str, tuple[Path, int, int]],
) -> dict[str, IndexEntry]:
    """Match files at a new path with rows whose file is gone: ``{new path: old row}``.

    Same name, size, and modification time to the nanosecond, with exactly one candidate on
    each side. Reorganizing a library would otherwise mean reading all of it again, and would
    replace checksums taken when the files were known to be good with whatever is there now.
    """
    gone: dict[tuple[str, int, int], list[str]] = {}
    for rel in vanished:
        row = indexed[rel]
        gone.setdefault((rel.rpartition("/")[2], row.size, row.mtime_ns), []).append(rel)
    arrived: dict[tuple[str, int, int], list[str]] = {}
    for rel in new:
        _, size, mtime_ns = disk_files[rel]
        arrived.setdefault((rel.rpartition("/")[2], size, mtime_ns), []).append(rel)
    return {
        rels[0]: indexed[gone[key][0]]
        for key, rels in arrived.items()
        if len(rels) == 1 and len(gone.get(key, ())) == 1
    }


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
    left alone — the fast path that makes daily use viable on large libraries. Files that only
    moved to another folder keep their checksum too (see :func:`_find_moved`).

    Files and folders that exist but can't be read are listed in the report and their index
    rows are kept: callers must check ``failed_files``/``unreadable_dirs`` before concluding
    anything from what the index does or doesn't contain.
    """
    token = is_cancelled if is_cancelled is not None else _null_token
    _ensure_index_dir(root)
    report = UpdateReport()
    start = time.time()

    unreadable = _Unreadable()
    disk_files: dict[str, tuple[Path, int, int]] = {}
    for path, size, mtime_ns in _discover_files(root, unreadable):
        if token.is_cancelled():
            return report
        disk_files[path.relative_to(root).as_posix()] = (path, size, mtime_ns)

    report.unreadable_dirs = sorted(unreadable.dirs)
    report.failed_files = sorted(unreadable.files)
    report.failed = len(report.failed_files)
    for folder in report.unreadable_dirs:
        log_and_report(logger, progress, logging.ERROR, f"Cannot read folder: {folder}")

    with IndexDB(root) as db:
        indexed = {e.relative_path: e for e in db.get_all_entries()}

        to_hash = [
            rel
            for rel, (_, size, mtime_ns) in disk_files.items()
            if rel not in indexed or indexed[rel].size != size or indexed[rel].mtime_ns != mtime_ns
        ]
        deleted = [rel for rel in indexed if rel not in disk_files and not unreadable.covers(rel)]

        moved = _find_moved(
            [rel for rel in to_hash if rel not in indexed], deleted, indexed, disk_files
        )
        for rel, row in moved.items():
            db.upsert(replace(row, relative_path=rel))
            db.remove(row.relative_path)
        db.commit()
        report.moved = len(moved)
        to_hash = [rel for rel in to_hash if rel not in moved]
        moved_from = {row.relative_path for row in moved.values()}
        deleted = [rel for rel in deleted if rel not in moved_from]

        progress.on_start(len(to_hash), sum(disk_files[rel][1] for rel in to_hash))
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
            taken_at, date_source = _capture_date(path)

            db.upsert_later(
                IndexEntry(
                    relative_path=rel,
                    size=size,
                    mtime_ns=mtime_ns,
                    hash_algo=_HASH_ALGORITHM,
                    digest=digest,
                    hashed_at=datetime.now(UTC),
                    verified_at=None,
                    taken_at=taken_at,
                    date_source=date_source,
                )
            )
            progress.on_file(path, size)

        for rel in deleted:
            if token.is_cancelled():
                break
            db.remove(rel)
            report.removed += 1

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


@one_at_a_time("a check for damaged files", "root")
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
    _ensure_index_dir(root)
    report = VerifyReport()
    start = time.time()
    cutoff = datetime.now(UTC) - since if since else None

    with IndexDB(root) as db:
        entries = db.get_all_entries()
        due = [e for e in entries if not (cutoff and e.verified_at and e.verified_at >= cutoff)]
        report.skipped = len(entries) - len(due)
        progress.on_start(len(due), sum(e.size for e in due))

        for entry in due:
            if token.is_cancelled():
                break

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
                drop_page_cache(path)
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
            db.upsert_later(replace(entry, verified_at=datetime.now(UTC)))

        db.commit()

    report.duration_seconds = time.time() - start
    bad = report.corrupted + report.unreadable
    if report.verified or bad:
        text = (
            f"Check for damage on {history.names(root)}: {history.count(report.verified)} fine, "
            f"{report.corrupted:,} damaged, {report.unreadable:,} missing or not readable."
            if bad
            else f"Check for damage on {history.names(root)}: {history.count(report.verified)} "
            "read, all fine."
        )
        if token.is_cancelled():
            text += " Stopped before the end."
        history.note(text, root, problem=bad > 0)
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
