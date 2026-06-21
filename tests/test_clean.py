"""Tests for the blur / small-image / DNG+JPG-pair cleaners (prompt 05)."""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
from PIL import Image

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


def test_pair_base_name_strips_img_suffix() -> None:
    assert clean._pair_base_name("IMG_1234_5678_1.dng") == "IMG_1234_5678"
    assert clean._pair_base_name("IMG_1234_5678.jpg") == "IMG_1234_5678"
    assert clean._pair_base_name("vacation.jpg") == "vacation"


def test_unreadable_image_is_skipped_not_deleted(tmp_path: Path) -> None:
    bogus = tmp_path / "broken.jpg"
    bogus.write_bytes(b"not an image")
    os.utime(bogus, None)

    # Bogus file can't be scored (inf) -> never flagged blurry, never deleted.
    candidates = clean.find_blurry_images(tmp_path, threshold=100.0)
    assert bogus not in {c.path for c in candidates}
