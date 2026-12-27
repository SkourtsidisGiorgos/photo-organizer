"""Tests for the blur / small-image / DNG+JPG-pair cleaners (prompt 05)."""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
from PIL import Image, TiffImagePlugin

from photorganizer.core import clean


def _noise_jpeg(path: Path, size: tuple[int, int] = (256, 256)) -> Path:
    """A high-frequency noise image -> high Laplacian variance (sharp)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.random.randint(0, 256, (size[1], size[0], 3), dtype=np.uint8)
    Image.fromarray(arr, "RGB").save(path, "JPEG", quality=95)
    return path


def _flat_jpeg(path: Path, size: tuple[int, int] = (256, 256)) -> Path:
    """A solid-color image -> Laplacian variance ~0 (blurry)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color=(128, 128, 128)).save(path, "JPEG", quality=95)
    return path


# --- Blur ----------------------------------------------------------------------------


def test_find_blurry_flags_flat_not_sharp(tmp_path: Path) -> None:
    flat = _flat_jpeg(tmp_path / "flat.jpg")
    _noise_jpeg(tmp_path / "sharp.jpg")

    candidates = clean.find_blurry_images(tmp_path, threshold=100.0)

    names = {c.path.name for c in candidates}
    assert "flat.jpg" in names
    assert "sharp.jpg" not in names
    assert candidates[0].path == flat  # blurriest first


def test_clean_blurry_dry_run_keeps_files(tmp_path: Path) -> None:
    flat = _flat_jpeg(tmp_path / "flat.jpg")
    result = clean.clean_blurry_images(tmp_path, delete=False)
    assert flat.exists()
    assert result.processed == 1


def test_clean_blurry_delete_removes(tmp_path: Path) -> None:
    flat = _flat_jpeg(tmp_path / "flat.jpg")
    clean.clean_blurry_images(tmp_path, delete=True)
    assert not flat.exists()


# --- Small images --------------------------------------------------------------------


def test_find_small_flags_under_dimension(tmp_path: Path) -> None:
    small = _flat_jpeg(tmp_path / "thumb.jpg", size=(100, 100))
    _flat_jpeg(tmp_path / "big.jpg", size=(800, 800))

    candidates = clean.find_small_images(tmp_path, max_dimension=400)

    names = {c.path.name for c in candidates}
    assert names == {"thumb.jpg"}
    assert candidates[0].dimensions == (100, 100)
    assert small.exists()


def test_clean_small_delete(tmp_path: Path) -> None:
    small = _flat_jpeg(tmp_path / "thumb.jpg", size=(100, 100))
    big = _flat_jpeg(tmp_path / "big.jpg", size=(800, 800))

    clean.clean_small_images(tmp_path, max_dimension=400, delete=True)

    assert not small.exists()
    assert big.exists()


# --- DNG + JPG pairs -----------------------------------------------------------------


def test_find_pairs_flags_shadowed_jpg(tmp_path: Path) -> None:
    jpg = _flat_jpeg(tmp_path / "foo.jpg")
    raw = tmp_path / "foo.dng"
    raw.write_bytes(b"raw-bytes")
    _flat_jpeg(tmp_path / "lone.jpg")  # no RAW sibling

    pairs = clean.find_dng_jpg_pairs(tmp_path)

    assert len(pairs) == 1
    assert pairs[0].jpg == jpg
    assert pairs[0].raw == raw


def test_clean_pairs_removes_jpg_keeps_raw(tmp_path: Path) -> None:
    jpg = _flat_jpeg(tmp_path / "foo.jpg")
    raw = tmp_path / "foo.dng"
    raw.write_bytes(b"raw-bytes")
    lone = _flat_jpeg(tmp_path / "lone.jpg")

    clean.clean_dng_jpg_pairs(tmp_path, delete=True)

    assert not jpg.exists()
    assert raw.exists()
    assert lone.exists()


def _dated_jpeg(path: Path, taken: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    exif = Image.Exif()
    exif.get_ifd(0x8769)[36867] = taken
    Image.new("RGB", (8, 8)).save(path, exif=exif)
    return path


def _dated_dng(path: Path, taken: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tags = TiffImagePlugin.ImageFileDirectory_v2()
    tags[0x8769] = {36867: taken}
    Image.new("RGB", (8, 8)).save(path, "TIFF", tiffinfo=tags)
    return path


def test_pairs_only_match_within_a_folder(tmp_path: Path) -> None:
    """Camera counters repeat: VX000001 from 2019 is not VX000001 from 2022."""
    _dated_jpeg(tmp_path / "2019" / "VX000001.JPG", "2019:06:01 10:00:00")
    _dated_dng(tmp_path / "2022" / "VX000001.DNG", "2022:06:01 10:00:00")
    assert clean.find_dng_jpg_pairs(tmp_path) == []


def test_pairs_need_the_same_capture_time(tmp_path: Path) -> None:
    _dated_jpeg(tmp_path / "VX1.JPG", "2022:06:01 10:00:00")
    _dated_dng(tmp_path / "VX1.DNG", "2022:06:01 10:00:01")
    _dated_jpeg(tmp_path / "VX2.JPG", "2022:06:01 10:00:00")
    _dated_dng(tmp_path / "VX2.DNG", "2022:06:21 17:00:00")
    assert [p.jpg.name for p in clean.find_dng_jpg_pairs(tmp_path)] == ["VX1.JPG"]


def test_numbered_copy_is_not_a_pair(tmp_path: Path) -> None:
    """``_1`` is what the organizer appends to a *different* photo with the same name."""
    _flat_jpeg(tmp_path / "IMG_1234_5678.jpg")
    (tmp_path / "IMG_1234_5678_1.dng").write_bytes(b"raw-bytes")
    assert clean.find_dng_jpg_pairs(tmp_path) == []


def test_mac_metadata_or_empty_file_does_not_count_as_the_raw(tmp_path: Path) -> None:
    _flat_jpeg(tmp_path / "a.jpg")
    (tmp_path / "a.DNG").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 4092)
    _flat_jpeg(tmp_path / "b.jpg")
    (tmp_path / "b.dng").write_bytes(b"")
    assert clean.find_dng_jpg_pairs(tmp_path) == []


def test_cleaned_file_is_recorded_with_its_checksum(tmp_path: Path) -> None:
    """So that sync can tell a deliberate deletion from a lost file."""
    from photorganizer.core import index, trash

    _flat_jpeg(tmp_path / "a.jpg")
    (tmp_path / "a.dng").write_bytes(b"raw-bytes")
    index.update(tmp_path)
    clean.clean_dng_jpg_pairs(tmp_path, delete=True)
    assert {path for path, _checksum in trash.deleted_files(tmp_path)} == {"a.jpg"}


def test_unreadable_image_is_skipped_not_deleted(tmp_path: Path) -> None:
    bogus = tmp_path / "broken.jpg"
    bogus.write_bytes(b"not an image")
    os.utime(bogus, None)

    # Bogus file can't be scored (inf) -> never flagged blurry, never deleted.
    candidates = clean.find_blurry_images(tmp_path, threshold=100.0)
    assert bogus not in {c.path for c in candidates}


# --- Acting on what was reviewed, and stopping --------------------------------------------


class _StopAfter:
    """A cancellation token that lets ``count`` checks through."""

    def __init__(self, count: int) -> None:
        self.left = count

    def is_cancelled(self) -> bool:
        self.left -= 1
        return self.left < 0


def test_reviewed_candidates_are_not_searched_again(tmp_path: Path) -> None:
    listed = _flat_jpeg(tmp_path / "listed.jpg", (50, 50))
    candidates = clean.find_small_images(tmp_path)
    late = _flat_jpeg(tmp_path / "late.jpg", (50, 50))
    result = clean.clean_small_images(tmp_path, candidates=candidates, delete=True)
    assert result.processed == 1
    assert not listed.exists()
    assert late.exists()


def test_reviewed_jpg_stays_when_its_raw_has_gone(tmp_path: Path) -> None:
    jpg = _flat_jpeg(tmp_path / "a.jpg", (50, 50))
    raw = tmp_path / "a.dng"
    raw.write_bytes(b"raw")
    candidates = clean.find_dng_jpg_pairs(tmp_path)
    assert len(candidates) == 1
    raw.unlink()
    result = clean.clean_dng_jpg_pairs(tmp_path, candidates=candidates, delete=True)
    assert result.processed == 0
    assert jpg.exists()


def test_search_stops_when_cancelled(tmp_path: Path) -> None:
    for i in range(5):
        _flat_jpeg(tmp_path / f"{i}.jpg", (50, 50))
        (tmp_path / f"{i}.dng").write_bytes(b"raw")
    assert len(clean.find_small_images(tmp_path, is_cancelled=_StopAfter(2))) == 2
    assert len(clean.find_blurry_images(tmp_path, is_cancelled=_StopAfter(2))) <= 2
    assert len(clean.find_dng_jpg_pairs(tmp_path, is_cancelled=_StopAfter(2))) == 2
