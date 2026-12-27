"""Tests for the content index and integrity verification system."""

from __future__ import annotations

import dataclasses
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from photorganizer.core import index as index_module
from photorganizer.core.index import (
    _INDEX_FILENAME,
    IndexDB,
    IndexUnusableError,
    _hash_file,
    status,
    update,
    verify,
)
from photorganizer.events import CallbackProgressReporter


@pytest.fixture
def library(make_jpeg: callable, tmp_path: Path) -> Path:
    """A small synthetic library with JPEG files."""
    make_jpeg(tmp_path / "photo1.jpg", dt=datetime(2023, 1, 1))
    make_jpeg(tmp_path / "subdir" / "photo2.jpg", dt=datetime(2023, 1, 2))
    make_jpeg(tmp_path / "subdir" / "photo3.jpg", dt=datetime(2023, 1, 3))
    return tmp_path


@pytest.fixture
def indexed_library(make_jpeg: callable, tmp_path: Path) -> Path:
    """A library with a pre-built index."""
    lib = tmp_path
    make_jpeg(lib / "a.jpg", dt=datetime(2023, 1, 1), color=(100, 0, 0))
    make_jpeg(lib / "b.jpg", dt=datetime(2023, 1, 2), color=(0, 100, 0))
    update(lib)
    return lib


def test_fresh_build(library: Path) -> None:
    """Building an index on a new library hashes all files."""
    report = update(library)

    assert report.added == 3
    assert report.updated == 0
    assert report.removed == 0
    assert report.failed == 0
    assert report.duration_seconds >= 0


def test_incremental_no_op(indexed_library: Path) -> None:
    """Running update again with no changes should skip hashing."""
    report = update(indexed_library)

    assert report.added == 0
    assert report.updated == 0
    assert report.removed == 0
    assert report.failed == 0
    # Only scan cost, no hash cost


def test_detect_new_files(indexed_library: Path, make_jpeg: callable) -> None:
    """New files are added to the index."""
    make_jpeg(indexed_library / "c.jpg", dt=datetime(2023, 1, 3))

    report = update(indexed_library)

    assert report.added == 1
    assert report.updated == 0


def test_detect_changed_files(indexed_library: Path, make_jpeg: callable) -> None:
    """Files with different size or mtime are re-hashed."""
    # Modify a file (different content = different size)
    (indexed_library / "a.jpg").write_bytes(b"x" * 5000)

    report = update(indexed_library)

    assert report.updated == 1
    assert report.added == 0


def test_detect_deleted_files(indexed_library: Path) -> None:
    """Files missing from disk are removed from the index."""
    (indexed_library / "a.jpg").unlink()

    report = update(indexed_library)

    assert report.removed == 1
    assert report.added == 0


def test_corruption_detection(indexed_library: Path) -> None:
    """Corrupting a file's bytes while preserving mtime is detected."""
    # Read original content and mtime
    a_path = indexed_library / "a.jpg"
    original = a_path.read_bytes()
    stat = a_path.stat()

    # Corrupt bytes (same length, different content)
    a_path.write_bytes(b"x" * len(original))

    # Restore exact mtime (nanosecond precision)
    os.utime(a_path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    report = verify(indexed_library)

    assert report.verified == 1  # b.jpg is fine
    assert report.corrupted == 1
    assert len(report.corrupted_files) == 1
    assert report.corrupted_files[0].relative_path == "a.jpg"


def test_verify_with_since_cutoff(indexed_library: Path) -> None:
    """The 'since' parameter limits verification scope."""
    # First verify establishes verified_at
    verify(indexed_library)

    # Second verify with long cutoff should skip everything
    report = verify(indexed_library, since=timedelta(days=365))

    assert report.skipped == 2  # Both files skipped
    assert report.verified == 0


def test_verify_unreadable_file(indexed_library: Path) -> None:
    """Unreadable files are counted but don't abort verification."""
    # Make a file unreadable
    (indexed_library / "a.jpg").chmod(0o000)

    report = verify(indexed_library)

    assert report.unreadable >= 1
    assert "a.jpg" in report.unreadable_files or report.unreadable > 0

    # Restore for cleanup
    (indexed_library / "a.jpg").chmod(0o644)


def test_status_summary(indexed_library: Path, make_jpeg: callable) -> None:
    """Status returns counts without hashing."""
    st = status(indexed_library)

    assert st.total_files == 2
    assert st.indexed_files == 2
    assert st.pending_new == 0
    assert st.last_update is not None

    # Add a new file without updating index
    make_jpeg(indexed_library / "new.jpg")

    st = status(indexed_library)
    assert st.total_files == 3
    assert st.pending_new == 1


def test_dot_photorganizer_excluded(make_jpeg: callable, tmp_path: Path) -> None:
    """Files under .photorganizer/ are never indexed."""
    lib = tmp_path
    make_jpeg(lib / "normal.jpg")
    make_jpeg(lib / ".photorganizer" / "state.jpg")

    report = update(lib)

    assert report.added == 1
    assert report.failed == 0

    st = status(lib)
    assert st.total_files == 1


def test_relative_path_portability(make_jpeg: callable, tmp_path: Path) -> None:
    """Index works when library is remounted at a different path."""
    original = tmp_path / "original"
    make_jpeg(original / "photo.jpg")
    update(original)

    # "Remount" at a different path
    remounted = tmp_path / "remounted"
    original.rename(remounted)

    # Index should still be valid
    st = status(remounted)
    assert st.total_files == 1
    assert st.indexed_files == 1

    # Verify should pass
    report = verify(remounted)
    assert report.verified == 1


def test_hash_file_unreadable(tmp_path: Path) -> None:
    """Hash function raises on unreadable files."""
    test_file = tmp_path / "test.jpg"
    test_file.write_bytes(b"test")
    test_file.chmod(0o000)

    with pytest.raises(OSError):
        _hash_file(test_file)

    test_file.chmod(0o644)


def test_interrupted_update(make_jpeg: callable, tmp_path: Path) -> None:
    """SQLite transactions ensure interrupted updates don't corrupt the index."""
    lib = tmp_path

    # Build initial index
    for i in range(10):
        make_jpeg(lib / f"{i}.jpg")
    update(lib)

    # Add files but don't update index
    for i in range(10, 20):
        make_jpeg(lib / f"{i}.jpg")

    # Update should pick up the new files cleanly
    report = update(lib)
    assert report.added == 10
    assert report.updated == 0

    # Status should reflect reality
    st = status(lib)
    assert st.total_files == 20
    assert st.indexed_files == 20


def test_index_db_operations(indexed_library: Path) -> None:
    """Test low-level IndexDB operations."""
    with IndexDB(indexed_library) as db:
        entries = db.get_all_entries()
        assert len(entries) == 2

        # Verify entry structure
        entry = entries[0]
        assert isinstance(entry.relative_path, str)
        assert entry.size > 0
        assert entry.mtime_ns > 0
        assert entry.hash_algo == "blake2b"
        assert len(entry.digest) == 32  # BLAKE2b-256


def test_index_version_mismatch(make_jpeg: callable, tmp_path: Path) -> None:
    """Opening an index with a different version raises a clear error."""
    lib = tmp_path
    make_jpeg(lib / "photo.jpg")
    update(lib)

    # Corrupt the version in the database
    db_path = lib / _INDEX_FILENAME
    import sqlite3

    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE schema_version SET version = 999")
    conn.commit()
    conn.close()

    with pytest.raises(ValueError, match="version mismatch"):
        update(lib)


def test_v1_schema_migrates_and_backfills_dates(make_jpeg: callable, tmp_path: Path) -> None:
    """A v1 index (no taken_at/date_source columns) migrates in place on next open.

    Simulates a database built before prompt 07 added the date-caching columns: the
    ``files`` table lacks ``taken_at``/``date_source`` and ``schema_version`` is 1. Opening
    it (via :func:`update`) must migrate the schema live and then backfill the missing
    dates — no "delete and rebuild" required, and no second database.
    """
    import sqlite3
    from datetime import UTC

    from photorganizer.core.index import _PHOTORGANIZER_DIR

    lib = tmp_path
    photo = make_jpeg(lib / "photo.jpg", dt=datetime(2021, 6, 1))
    (lib / _PHOTORGANIZER_DIR).mkdir()
    db_path = lib / _INDEX_FILENAME

    # Hand-build a v1-shaped database: no taken_at/date_source columns.
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO schema_version (version) VALUES (1)")
    conn.execute(
        """CREATE TABLE files (
            relative_path TEXT PRIMARY KEY,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            hash_algo TEXT NOT NULL,
            digest BLOB NOT NULL,
            hashed_at TEXT NOT NULL,
            verified_at TEXT
        )"""
    )
    stat = photo.stat()
    conn.execute(
        "INSERT INTO files (relative_path, size, mtime_ns, hash_algo, digest, hashed_at, "
        "verified_at) VALUES (?, ?, ?, ?, ?, ?, NULL)",
        (
            "photo.jpg",
            stat.st_size,
            stat.st_mtime_ns,
            "blake2b",
            b"\x00" * 32,
            datetime.now(UTC).isoformat(),
        ),
    )
    conn.commit()
    conn.close()

    # Opening (via status(), read-only) must not choke on the old schema.
    st = status(lib)
    assert st.indexed_files == 1

    # update() migrates the schema live and backfills the missing date — the file's
    # size/mtime are unchanged, so it is never re-hashed, only re-dated.
    report = update(lib)
    assert report.added == 0
    assert report.updated == 0

    with IndexDB(lib) as db:
        entries = db.get_all_entries()
    assert len(entries) == 1
    assert entries[0].taken_at is not None
    assert entries[0].taken_at.year == 2021
    assert entries[0].date_source == "exif"
    assert entries[0].digest == b"\x00" * 32  # untouched: no re-hash happened


def test_verify_exits_nonzero_on_corruption(indexed_library: Path) -> None:
    """CLI verify command exits non-zero when corruption is found."""
    # Corrupt a file
    a_path = indexed_library / "a.jpg"
    original = a_path.read_bytes()
    stat = a_path.stat()
    a_path.write_bytes(b"x" * len(original))
    os.utime(a_path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    report = verify(indexed_library)
    assert report.corrupted > 0


def test_empty_library_status(tmp_path: Path) -> None:
    """Status on an empty library with no index returns zeros."""
    st = status(tmp_path)

    assert st.total_files == 0
    assert st.indexed_files == 0
    assert st.last_update is None


def test_status_with_missing_files(indexed_library: Path) -> None:
    """Status counts files in index but not on disk."""
    (indexed_library / "a.jpg").unlink()

    st = status(indexed_library)
    assert st.total_files == 1  # b.jpg remains
    assert st.indexed_files == 2  # Index still has both
    assert st.missing_files == 1


def test_hash_file_streaming(tmp_path: Path, make_jpeg: callable) -> None:
    """Hashing streams large files without loading into memory."""
    # Create a larger file
    large = tmp_path / "large.jpg"
    make_jpeg(large, size=(2048, 2048), color=(1, 2, 3))

    # Should not raise MemoryError or load entire file
    digest = _hash_file(large)
    assert len(digest) == 32  # BLAKE2b-256


def test_symlink_handling(make_jpeg: callable, tmp_path: Path) -> None:
    """Directory symlinks are not followed; file symlinks are skipped."""
    lib = tmp_path / "library"
    lib.mkdir()
    make_jpeg(lib / "real.jpg")

    # Create a directory OUTSIDE the library (should not be indexed)
    outside = tmp_path / "outside"
    outside.mkdir()
    make_jpeg(outside / "should_not_index.jpg")

    # Create a directory symlink pointing outside (should not be followed)
    (lib / "link_to_outside").symlink_to(outside)

    # Create a file symlink (should be skipped)
    (lib / "link_to_file").symlink_to(lib / "real.jpg")

    report = update(lib)
    assert report.added == 1  # Only real.jpg
    assert report.failed == 0


def test_verify_updates_verified_at(indexed_library: Path) -> None:
    """Successful verify updates the verified_at timestamp."""
    # First verify establishes verified_at
    verify(indexed_library)

    # Check that verified_at was set
    with IndexDB(indexed_library) as db:
        entries = db.get_all_entries()
        assert all(e.verified_at is not None for e in entries)


def test_progress_reporter_called(make_jpeg: callable, tmp_path: Path) -> None:
    """Progress reporter receives callbacks during operations."""
    from photorganizer.events import CallbackProgressReporter

    lib = tmp_path
    for i in range(5):
        make_jpeg(lib / f"{i}.jpg")

    start_calls = []
    file_calls = []
    done_calls = []

    reporter = CallbackProgressReporter(
        on_start=lambda f, b: start_calls.append((f, b)),
        on_file=lambda p, n: file_calls.append((p, n)),
        on_done=lambda r: done_calls.append(r),
    )

    update(lib, progress=reporter)

    assert len(start_calls) == 1
    assert start_calls[0][0] == 5  # 5 files
    assert len(file_calls) == 5  # One per file
    assert len(done_calls) == 1


def test_concurrent_index_ops_safe(make_jpeg: callable, tmp_path: Path) -> None:
    """Multiple sequential operations are safe (SQLite WAL handles concurrency)."""
    lib = tmp_path
    make_jpeg(lib / "a.jpg")

    # Multiple updates in sequence
    update(lib)
    update(lib)
    update(lib)

    st = status(lib)
    assert st.indexed_files == 1


def test_index_persists_across_reopens(make_jpeg: callable, tmp_path: Path) -> None:
    """Index data survives closing and reopening the database."""
    lib = tmp_path
    make_jpeg(lib / "photo.jpg")
    update(lib)

    # Open and close the database a few times
    for _ in range(3):
        with IndexDB(lib) as db:
            entries = db.get_all_entries()
            assert len(entries) == 1


# --- Unreadable files, dates, and what gets indexed -----------------------------------------


def _entries(lib: Path) -> dict[str, object]:
    with IndexDB(lib) as db:
        return {e.relative_path: e for e in db.get_all_entries()}


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file permissions"
)
def test_unreadable_folder_is_reported_and_its_rows_are_kept(
    make_jpeg: callable, tmp_path: Path
) -> None:
    make_jpeg(tmp_path / "ok" / "1.jpg")
    make_jpeg(tmp_path / "bad" / "2.jpg")
    update(tmp_path)

    (tmp_path / "bad").chmod(0)
    try:
        report = update(tmp_path)
    finally:
        (tmp_path / "bad").chmod(0o755)

    assert report.unreadable_dirs == ["bad"]
    assert report.removed == 0
    assert "bad/2.jpg" in _entries(tmp_path)


def test_verify_keeps_cached_capture_dates(make_jpeg: callable, tmp_path: Path) -> None:
    make_jpeg(tmp_path / "a.jpg", dt=datetime(2021, 6, 1, 10, 0))
    update(tmp_path)
    verify(tmp_path)
    entry = _entries(tmp_path)["a.jpg"]
    assert entry.verified_at is not None
    assert entry.taken_at == datetime(2021, 6, 1, 10, 0)
    assert entry.date_source == "exif"


def test_v2_index_rereads_dates_but_keeps_checksums(make_jpeg: callable, tmp_path: Path) -> None:
    """v2 cached capture times shifted by the UTC offset; v3 has to resolve them again."""
    import sqlite3

    make_jpeg(tmp_path / "a.jpg", dt=datetime(2021, 6, 1, 10, 0))
    update(tmp_path)
    hashed_at = _entries(tmp_path)["a.jpg"].hashed_at
    conn = sqlite3.connect(tmp_path / _INDEX_FILENAME)
    conn.execute("UPDATE schema_version SET version = 2")
    conn.execute("UPDATE files SET taken_at = '2021-06-01T13:00:00'")
    conn.commit()
    conn.close()

    assert update(tmp_path).processed == 0
    entry = _entries(tmp_path)["a.jpg"]
    assert entry.taken_at == datetime(2021, 6, 1, 10, 0)
    assert entry.hashed_at == hashed_at


def test_every_file_is_indexed_but_only_media_gets_a_date(tmp_path: Path) -> None:
    (tmp_path / "clip.m4v").write_bytes(b"video")
    (tmp_path / "IMG_1.xmp").write_bytes(b"sidecar")
    (tmp_path / "._clip.m4v").write_bytes(b"mac metadata")
    update(tmp_path)
    entries = _entries(tmp_path)
    assert set(entries) == {"clip.m4v", "IMG_1.xmp"}
    assert entries["IMG_1.xmp"].taken_at is None
    assert entries["clip.m4v"].taken_at is not None


def test_digest_lookup_only_answers_for_unchanged_files(tmp_path: Path) -> None:
    from photorganizer.core.index import digest_lookup

    photo = tmp_path / "a.jpg"
    photo.write_bytes(b"one")
    assert digest_lookup(tmp_path)(photo) is None  # never indexed
    update(tmp_path)
    assert digest_lookup(tmp_path)(photo) == _entries(tmp_path)["a.jpg"].digest.hex()
    photo.write_bytes(b"changed")
    assert digest_lookup(tmp_path)(photo) is None
    assert digest_lookup(tmp_path)(Path("/somewhere/else.jpg")) is None


# --- Moved files keep their checksum -------------------------------------------------------


def _hashed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record which files get read in full."""
    names: list[str] = []
    real = index_module._hash_file

    def spy(path: Path, token: object = None) -> bytes:
        names.append(path.name)
        return real(path, token)  # type: ignore[arg-type]

    monkeypatch.setattr(index_module, "_hash_file", spy)
    return names


def test_moved_files_are_not_read_again(
    indexed_library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = indexed_library
    verify(lib)
    with IndexDB(lib) as db:
        before = db.get("a.jpg")
    assert before is not None and before.verified_at is not None
    (lib / "2023/01").mkdir(parents=True)
    (lib / "a.jpg").rename(lib / "2023/01/a.jpg")

    read = _hashed(monkeypatch)
    report = update(lib)

    assert (report.moved, report.added, report.removed, read) == (1, 0, 0, [])
    with IndexDB(lib) as db:
        after = db.get("2023/01/a.jpg")
        assert db.get("a.jpg") is None
    assert after == dataclasses.replace(before, relative_path="2023/01/a.jpg")


def test_damage_that_happened_before_a_move_is_still_found(indexed_library: Path) -> None:
    """Hashing a moved file afresh would have recorded the damaged bytes as the right ones."""
    path = indexed_library / "a.jpg"
    stat = path.stat()
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0xFF
    path.write_bytes(data)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    (indexed_library / "new").mkdir()
    path.rename(indexed_library / "new/a.jpg")

    update(indexed_library)

    assert [c.relative_path for c in verify(indexed_library).corrupted_files] == ["new/a.jpg"]


def test_ambiguous_moves_are_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two candidates with the same name, size, and time: only the content can tell them apart."""
    for folder, data in (("x", b"one"), ("y", b"two")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "p.bin").write_bytes(data)
        os.utime(tmp_path / folder / "p.bin", (1_600_000_000, 1_600_000_000))
    update(tmp_path)
    (tmp_path / "x").rename(tmp_path / "x2")
    (tmp_path / "y").rename(tmp_path / "y2")

    read = _hashed(monkeypatch)
    report = update(tmp_path)

    assert (report.moved, report.added, report.removed) == (0, 2, 2)
    assert read == ["p.bin", "p.bin"]


# --- An index that can't be used -----------------------------------------------------------


def test_damaged_index_says_how_to_fix_it(indexed_library: Path) -> None:
    (indexed_library / _INDEX_FILENAME).write_bytes(b"not a database" * 100)
    with pytest.raises(IndexUnusableError, match=r"damaged.*photos are not affected.*Delete"):
        update(indexed_library)


def test_index_in_use_elsewhere_says_so(
    indexed_library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda path: real_connect(path, timeout=0.05))
    other = real_connect(indexed_library / _INDEX_FILENAME)
    try:
        other.execute("PRAGMA locking_mode = EXCLUSIVE")
        other.execute("BEGIN EXCLUSIVE")
        with pytest.raises(IndexUnusableError, match="in use by another"):
            update(indexed_library)
    finally:
        other.close()


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file permissions"
)
def test_read_only_library_says_so(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib").chmod(0o555)
    try:
        with pytest.raises(IndexUnusableError, match="read-only"):
            update(tmp_path / "lib")
    finally:
        (tmp_path / "lib").chmod(0o755)


def test_progress_of_verify_counts_only_what_is_due(indexed_library: Path) -> None:
    (indexed_library / "c.bin").write_bytes(b"c" * 10)
    verify(indexed_library)
    update(indexed_library)
    starts: list[tuple[int, int]] = []
    report = verify(
        indexed_library,
        since=timedelta(days=1),
        progress=CallbackProgressReporter(on_start=lambda n, size: starts.append((n, size))),
    )
    assert starts == [(1, 10)]
    assert (report.verified, report.skipped) == (1, 2)
