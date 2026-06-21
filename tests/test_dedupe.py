"""Tests for the unified duplicate engine (prompt 04)."""

from __future__ import annotations

import os
from pathlib import Path

from photorganizer.core.dedupe import Dedupe, _parse_base_and_sequence


def _write(path: Path, data: bytes, *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# Content large enough to clear the default 1024-byte min-size floor.
_BLOB_A = b"A" * 4096
_BLOB_B = b"B" * 4096


def test_exact_duplicates_grouped_and_kept_oldest(tmp_path: Path) -> None:
    _write(tmp_path / "first.jpg", _BLOB_A, mtime=1000)
    _write(tmp_path / "copy.jpg", _BLOB_A, mtime=2000)

    groups = Dedupe(tmp_path).find()

    assert len(groups) == 1
    group = groups[0]
    assert group.keep.path.name == "first.jpg"  # oldest mtime kept
    assert [d.path.name for d in group.duplicates] == ["copy.jpg"]


def test_unique_files_not_grouped(tmp_path: Path) -> None:
    _write(tmp_path / "a.jpg", _BLOB_A)
    _write(tmp_path / "b.jpg", _BLOB_B)

    assert Dedupe(tmp_path).find() == []


def test_same_size_different_content_not_duplicates(tmp_path: Path) -> None:
    # Same byte length, different content -> must NOT be grouped (content hash differs).
    _write(tmp_path / "x.jpg", b"X" * 4096)
    _write(tmp_path / "y.jpg", b"Y" * 4096)

    assert Dedupe(tmp_path).find() == []


def test_burst_sequence_with_distinct_content_protected(tmp_path: Path) -> None:
    # The legacy bug: IMG_0001/0002 collapse to one base_name and, when equal size, were
    # deleted without reading content. Distinct content must keep them all.
    _write(tmp_path / "IMG_0001.jpg", b"1" * 4096, mtime=1000)
    _write(tmp_path / "IMG_0002.jpg", b"2" * 4096, mtime=1001)
    _write(tmp_path / "IMG_0003.jpg", b"3" * 4096, mtime=1002)

    groups = Dedupe(tmp_path).find()

    assert groups == []
    assert (tmp_path / "IMG_0001.jpg").exists()


def test_hard_links_not_treated_as_duplicates(tmp_path: Path) -> None:
    original = _write(tmp_path / "orig.jpg", _BLOB_A)
    link = tmp_path / "hardlink.jpg"
    os.link(original, link)  # same inode

    groups = Dedupe(tmp_path).find()

    assert groups == []  # one inode -> one logical file, no duplicate


def test_apply_dry_run_deletes_nothing(tmp_path: Path) -> None:
    _write(tmp_path / "a.jpg", _BLOB_A, mtime=1000)
    dup = _write(tmp_path / "b.jpg", _BLOB_A, mtime=2000)

    engine = Dedupe(tmp_path)
    result = engine.apply(engine.find(), delete=False)

    assert dup.exists()
    assert result.processed == 1  # reported as "would delete"


def test_apply_delete_removes_duplicates_keeps_one(tmp_path: Path) -> None:
    keep = _write(tmp_path / "a.jpg", _BLOB_A, mtime=1000)
    dup1 = _write(tmp_path / "b.jpg", _BLOB_A, mtime=2000)
    dup2 = _write(tmp_path / "c.jpg", _BLOB_A, mtime=3000)

    engine = Dedupe(tmp_path)
    result = engine.apply(engine.find(), delete=True)

    assert keep.exists()
    assert not dup1.exists() and not dup2.exists()
    assert result.processed == 2
    assert result.total_bytes == 2 * len(_BLOB_A)


def test_min_size_floor_skips_tiny_files(tmp_path: Path) -> None:
    _write(tmp_path / "a.jpg", b"tiny")
    _write(tmp_path / "b.jpg", b"tiny")

    assert Dedupe(tmp_path, min_size=1024).find() == []


def test_parse_base_and_sequence() -> None:
    assert _parse_base_and_sequence("photo_2.jpg") == ("photo.jpg", 2)
    assert _parse_base_and_sequence("photo (3).jpg") == ("photo.jpg", 3)
    assert _parse_base_and_sequence("plain.jpg") == ("plain.jpg", 0)
