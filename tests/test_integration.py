"""Integration tests using the photo_tree fixture (prompt 11).

These tests exercise the full Organizer, Dedupe, Clean, and Convert workflows over a
realistic synthetic media tree, verifying parity with legacy behavior.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from photorganizer.core import clean, convert
from photorganizer.core.convert import convert_raw_to_jpg
from photorganizer.core.dedupe import Dedupe
from photorganizer.core.organizer import Organizer
from photorganizer.models import DuplicatePolicy

# --- Organizer integration tests -----------------------------------------------


def test_photo_tree_organize_exif_date_hierarchy(photo_tree: Path, tmp_path: Path) -> None:
    """Organizer places files in YEAR/MM/ based on EXIF DateTimeOriginal."""
    dst = tmp_path / "dst"
    plan = Organizer(photo_tree / "has_exif", dst).plan()

    by_dest = {m.dest: m for m in plan}

    assert (dst / "2021" / "07" / "2021-07-09.jpg") in by_dest
    assert (dst / "2023" / "12" / "2023-12-01.jpg") in by_dest
    assert (dst / "2020" / "01" / "2020-01-15.jpg") in by_dest


def test_photo_tree_organize_no_exif_falls_back_to_filesystem(
    photo_tree: Path, tmp_path: Path
) -> None:
    """Files without EXIF use filesystem mtime for date resolution."""
    dst = tmp_path / "dst"
    plan = Organizer(photo_tree / "no_exif", dst).plan()

    assert len(plan) == 1
    assert plan[0].dest == dst / "2019" / "05" / "old.jpg"
    assert plan[0].date_source == "filesystem"


def test_photo_tree_name_collision_renames(photo_tree: Path, tmp_path: Path) -> None:
    """Same-name files in same month get _N suffix to avoid collision."""
    dst = tmp_path / "dst"
    src = photo_tree / "duplicates" / "same_name_collision"

    result = Organizer(src, dst, duplicate_policy=DuplicatePolicy.RENAME).execute()

    assert result.processed == 2
    files = sorted(p.name for p in (dst / "2022" / "03").iterdir())
    assert files == ["a.jpg", "a_1.jpg"]


def test_photo_tree_exact_duplicate_skip_policy(photo_tree: Path, tmp_path: Path) -> None:
    """Exact duplicate under SKIP policy: one processed, one skipped."""
    dst = tmp_path / "dst"
    src = photo_tree / "duplicates" / "exact_duplicate"

    # Pre-place original.jpg at the destination (simulating a previous organize run)
    dst_parent = dst / "2021" / "06"
    dst_parent.mkdir(parents=True)
    (dst_parent / "original.jpg").write_bytes((src / "original.jpg").read_bytes())
    import os

    os.utime(dst_parent / "original.jpg", ((src / "original.jpg").stat().st_mtime,) * 2)

    result = Organizer(src, dst, duplicate_policy=DuplicatePolicy.SKIP).execute()

    # original.jpg skipped (already exists), copy.jpg processed (different name)
    assert result.processed == 1
    assert result.skipped == 1
    assert (dst / "2021" / "06" / "original.jpg").exists()
    assert (dst / "2021" / "06" / "copy.jpg").exists()


def test_photo_tree_burst_sequence_preserved(photo_tree: Path, tmp_path: Path) -> None:
    """Burst sequences (same size, different content) are never deduped."""
    src = photo_tree / "burst"
    dst = tmp_path / "dst"

    Organizer(src, dst).execute()

    # All three burst files should exist at destination
    burst_files = sorted((dst / "2022" / "04").glob("IMG_*.jpg"))
    assert len(burst_files) == 3
    names = {f.name for f in burst_files}
    assert "IMG_0001.jpg" in names
    assert "IMG_0002.jpg" in names
    assert "IMG_0003.jpg" in names


# --- Dedupe integration tests --------------------------------------------------


def test_photo_tree_dedupe_exacts_found_and_oldest_kept(photo_tree: Path) -> None:
    """Exact duplicates are grouped; oldest mtime is the keep file."""
    src = photo_tree / "duplicates" / "exact_duplicate"

    groups = Dedupe(src).find()

    assert len(groups) == 1
    group = groups[0]
    assert group.keep.path.name == "original.jpg"
    assert [d.path.name for d in group.duplicates] == ["copy.jpg"]


def test_photo_tree_dedupe_burst_not_grouped(photo_tree: Path) -> None:
    """Burst sequence with same size but different content is NOT grouped."""
    src = photo_tree / "burst"

    groups = Dedupe(src).find()

    # No groups: burst files have different content hashes
    assert groups == []


def test_photo_tree_dedupe_apply_delete_removes_only_duplicates(photo_tree: Path) -> None:
    """Dedupe delete removes duplicates, keeps one file per group."""
    src = photo_tree / "duplicates" / "exact_duplicate"
    src_copy = photo_tree / "duplicates" / "exact_duplicate_copy"
    import shutil

    shutil.copytree(src, src_copy)

    engine = Dedupe(src_copy)
    groups = engine.find()
    result = engine.apply(groups, delete=True)

    assert result.processed == 1  # one duplicate deleted
    assert (src_copy / "original.jpg").exists()  # oldest kept
    assert not (src_copy / "copy.jpg").exists()  # duplicate removed


def test_photo_tree_dedupe_dry_run_reports_only(photo_tree: Path, tmp_path: Path) -> None:
    """Dedupe dry-run reports what would be deleted without touching files."""
    src = photo_tree / "duplicates" / "exact_duplicate"
    src_copy = tmp_path / "src"
    import shutil

    shutil.copytree(src, src_copy)

    engine = Dedupe(src_copy)
    groups = engine.find()
    result = engine.apply(groups, delete=False)

    assert result.processed == 1
    assert (src_copy / "copy.jpg").exists()  # still there


# --- Clean integration tests ---------------------------------------------------


def test_photo_tree_blurry_detection_flags_flat_not_sharp(photo_tree: Path) -> None:
    """Blur cleaner finds flat (blurry) images, not sharp (noise) images."""
    src = photo_tree / "blur_test"

    candidates = clean.find_blurry_images(src, threshold=100.0)

    names = {c.path.name for c in candidates}
    assert "blurry.jpg" in names
    assert "sharp.jpg" not in names


def test_photo_tree_blurry_delete_removes_only_blurry(photo_tree: Path) -> None:
    """Clean blurry deletes only blurry images, preserves sharp ones."""
    src = photo_tree / "blur_test"

    clean.clean_blurry_images(src, delete=True)

    assert not (src / "blurry.jpg").exists()
    assert (src / "sharp.jpg").exists()


def test_photo_tree_small_detection_flags_under_threshold(photo_tree: Path) -> None:
    """Small-image cleaner finds images under the dimension threshold."""
    src = photo_tree / "small_test"

    candidates = clean.find_small_images(src, max_dimension=500)

    assert len(candidates) == 1
    assert candidates[0].path.name == "tiny.jpg"
    assert candidates[0].dimensions == (100, 100)


def test_photo_tree_small_delete_removes_only_small(photo_tree: Path) -> None:
    """Clean small removes only under-threshold images."""
    src = photo_tree / "small_test"

    clean.clean_small_images(src, max_dimension=500, delete=True)

    assert not (src / "tiny.jpg").exists()
    assert (src / "normal.jpg").exists()


def test_photo_tree_dng_pairs_finds_shadowed_jpg(photo_tree: Path) -> None:
    """DNG+JPG pair finder flags JPGs that have a RAW sibling."""
    src = photo_tree / "dng_pairs"

    pairs = clean.find_dng_jpg_pairs(src)

    assert len(pairs) == 1
    assert pairs[0].jpg.name == "photo.jpg"
    assert pairs[0].raw.name == "photo.dng"


def test_photo_tree_clean_pairs_removes_jpg_keeps_raw_and_lone(photo_tree: Path) -> None:
    """Clean DNG+JPG pairs removes the shadowed JPG, keeps RAW and lone JPGs."""
    src = photo_tree / "dng_pairs"

    clean.clean_dng_jpg_pairs(src, delete=True)

    assert not (src / "photo.jpg").exists()
    assert (src / "photo.dng").exists()
    assert (src / "lone.jpg").exists()


# --- Convert integration tests -------------------------------------------------


def test_photo_tree_convert_creates_jpgs_from_raw(
    photo_tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Convert creates JPGs from RAW files, preserving directory structure."""
    from types import SimpleNamespace

    import numpy as np

    src = photo_tree / "dng_pairs"
    dst = tmp_path / "dst"

    # Mock rawpy and imageio (RAW conversion isn't testable without real RAW files)
    class _FakeRaw:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def postprocess(self, **_kw):
            return np.full((4, 4, 3), 30000, dtype=np.uint16)

    monkeypatch.setattr(convert.rawpy, "imread", lambda _p: _FakeRaw())
    written = []

    def _imsave(path, _data, **_kw):
        Path(path).write_bytes(b"jpeg")
        written.append(Path(path))

    monkeypatch.setattr(convert.imageio, "imsave", _imsave)
    monkeypatch.setattr(
        convert,
        "resolve_taken_date",
        lambda _p: SimpleNamespace(taken=datetime(2023, 1, 10), source="exif"),
    )

    # Add a fake RAW file
    (src / "test.cr2").write_bytes(b"raw")

    result = convert_raw_to_jpg(src, dst)

    assert result.processed >= 1
    assert (dst / "test.jpg").exists()


def test_photo_tree_convert_skip_existing(
    photo_tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Convert with overwrite=False doesn't reconvert existing JPGs."""
    from types import SimpleNamespace

    import numpy as np

    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()

    (src / "test.cr2").write_bytes(b"raw")
    (dst / "test.jpg").write_bytes(b"existing")

    class _FakeRaw:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def postprocess(self, **_kw):
            return np.full((4, 4, 3), 30000, dtype=np.uint16)

    monkeypatch.setattr(convert.rawpy, "imread", lambda _p: _FakeRaw())
    monkeypatch.setattr(convert.imageio, "imsave", lambda p, *_a, **_k: None)
    monkeypatch.setattr(
        convert, "resolve_taken_date", lambda _p: SimpleNamespace(taken=None, source="exif")
    )

    result = convert_raw_to_jpg(src, dst, overwrite=False)

    assert result.skipped == 1
    assert result.processed == 0


# --- Dry-run contract tests ----------------------------------------------------


def test_organize_dry_run_writes_nothing(photo_tree: Path, tmp_path: Path) -> None:
    """Organize dry-run plans but writes zero files."""
    dst = tmp_path / "dst"

    result = Organizer(photo_tree, dst, dry_run=True).execute()

    assert result.processed > 0  # reports work
    assert not dst.exists() or not any(dst.rglob("*.jpg"))  # but wrote nothing


def test_dedupe_dry_run_deletes_nothing(photo_tree: Path, tmp_path: Path) -> None:
    """Dedupe dry-run reports duplicates but deletes nothing."""
    src = photo_tree / "duplicates" / "exact_duplicate"

    engine = Dedupe(src)
    groups = engine.find()
    result = engine.apply(groups, delete=False)

    assert result.processed > 0
    assert (src / "copy.jpg").exists()


def test_clean_blurry_dry_run_keeps_files(photo_tree: Path) -> None:
    """Clean blurry dry-run flags images but doesn't delete."""
    src = photo_tree / "blur_test"

    result = clean.clean_blurry_images(src, delete=False)

    assert result.processed > 0
    assert (src / "blurry.jpg").exists()


# --- Integrity tests -----------------------------------------------------------


def test_organize_integrity_check_succeeds(photo_tree: Path, tmp_path: Path) -> None:
    """Organize verifies each file after copy/move; corrupt transfer raises error."""
    src = photo_tree / "has_exif"
    dst = tmp_path / "dst"

    # Normal run should pass integrity checks
    result = Organizer(src, dst).execute()

    assert result.failed == 0
    assert result.processed == len(list(src.rglob("*.jpg")))


def test_convert_continues_on_corrupt_raw(
    photo_tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Convert skips corrupt RAW files and continues batch."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    (src / "good.cr2").write_bytes(b"good")
    (src / "bad.cr2").write_bytes(b"bad")

    def _imread(p):
        if "bad" in p:
            raise OSError("corrupt")

        class _FakeRaw:
            def __enter__(self):
                return self

            def __exit__(self, *e):
                return None

            def postprocess(self, **_k):
                import numpy as np

                return np.full((4, 4, 3), 30000, dtype=np.uint16)

        return _FakeRaw()

    monkeypatch.setattr(convert.rawpy, "imread", _imread)
    monkeypatch.setattr(convert.imageio, "imsave", lambda p, *_a, **_k: Path(p).write_bytes(b"j"))
    monkeypatch.setattr(
        convert,
        "resolve_taken_date",
        lambda _p: SimpleNamespace(taken=datetime(2023, 1, 10), source="exif"),
    )

    result = convert_raw_to_jpg(src, dst)

    assert result.processed == 1
    assert result.failed == 1
