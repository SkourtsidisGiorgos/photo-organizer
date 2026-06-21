"""Tests for the organize engine (prompt 03)."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import piexif
import pytest
from PIL import Image

from photorganizer.core import dates, organizer
from photorganizer.core.organizer import DiskSpaceError, Organizer
from photorganizer.models import DuplicatePolicy


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep date resolution deterministic: EXIF or filesystem only, never exiftool."""
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


def _jpeg(
    path: Path,
    *,
    dt: datetime | None = None,
    color: tuple[int, int, int] = (10, 20, 30),
    size: tuple[int, int] = (16, 16),
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color=color)
    if dt is not None:
        stamp = dt.strftime("%Y:%m:%d %H:%M:%S").encode()
        exif = {
            "0th": {},
            "Exif": {piexif.ExifIFD.DateTimeOriginal: stamp},
            "GPS": {},
            "1st": {},
            "thumbnail": None,
        }
        img.save(path, "JPEG", exif=piexif.dump(exif))
    else:
        img.save(path, "JPEG")
    return path


def test_plan_places_files_in_year_month(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9, 10, 0, 0))
    _jpeg(src / "b.jpg", dt=datetime(2023, 12, 1, 8, 0, 0))

    plan = Organizer(src, dst).plan()
    by_name = {m.source.name: m.dest for m in plan}

    assert by_name["a.jpg"] == dst / "2021" / "07" / "a.jpg"
    assert by_name["b.jpg"] == dst / "2023" / "12" / "b.jpg"


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9))

    result = Organizer(src, dst, dry_run=True).execute()

    assert result.processed == 1
    assert not dst.exists() or not any(dst.rglob("*.jpg"))


def test_copy_preserves_source(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9))

    Organizer(src, dst, move_files=False).execute()

    assert (src / "a.jpg").exists()
    assert (dst / "2021" / "07" / "a.jpg").exists()


def test_move_removes_source(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9))

    Organizer(src, dst, move_files=True).execute()

    assert not (src / "a.jpg").exists()
    assert (dst / "2021" / "07" / "a.jpg").exists()


def test_skip_policy_skips_true_duplicate(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    dt = datetime(2021, 7, 9, 10, 0, 0)
    _jpeg(src / "a.jpg", dt=dt)
    # Pre-place an identical file at the destination.
    existing = _jpeg(dst / "2021" / "07" / "a.jpg", dt=dt)
    os.utime(existing, (src.joinpath("a.jpg").stat().st_mtime,) * 2)

    result = Organizer(src, dst, duplicate_policy=DuplicatePolicy.SKIP).execute()

    assert result.skipped == 1
    assert result.processed == 0
    assert not (dst / "2021" / "07" / "a_1.jpg").exists()


def test_skip_policy_renames_same_name_different_content(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    dt = datetime(2021, 7, 9, 10, 0, 0)
    _jpeg(src / "a.jpg", dt=dt, color=(200, 0, 0), size=(16, 16))
    # Different dimensions -> different byte size -> not a duplicate under SKIP.
    _jpeg(dst / "2021" / "07" / "a.jpg", dt=dt, color=(0, 0, 200), size=(64, 64))

    result = Organizer(src, dst, duplicate_policy=DuplicatePolicy.SKIP).execute()

    assert result.processed == 1
    assert (dst / "2021" / "07" / "a_1.jpg").exists()


def test_rename_policy_always_renames(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    dt = datetime(2021, 7, 9)
    _jpeg(src / "a.jpg", dt=dt)
    _jpeg(dst / "2021" / "07" / "a.jpg", dt=dt)

    Organizer(src, dst, duplicate_policy=DuplicatePolicy.RENAME).execute()

    assert (dst / "2021" / "07" / "a.jpg").exists()
    assert (dst / "2021" / "07" / "a_1.jpg").exists()


def test_replace_policy_overwrites(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    dt = datetime(2021, 7, 9)
    source = _jpeg(src / "a.jpg", dt=dt, color=(1, 2, 3), size=(16, 16))
    _jpeg(dst / "2021" / "07" / "a.jpg", dt=dt, color=(9, 9, 9), size=(64, 64))
    source_size = source.stat().st_size

    Organizer(src, dst, duplicate_policy=DuplicatePolicy.REPLACE).execute()

    assert not (dst / "2021" / "07" / "a_1.jpg").exists()
    # The existing file was overwritten by the source, so its size now matches the source.
    assert (dst / "2021" / "07" / "a.jpg").stat().st_size == source_size


def test_intra_batch_name_collision_disambiguated(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    dt = datetime(2021, 7, 9)
    # Two different source files, same name, same month -> second must be renamed.
    _jpeg(src / "one" / "a.jpg", dt=dt, color=(200, 0, 0))
    _jpeg(src / "two" / "a.jpg", dt=dt, color=(0, 0, 200))

    Organizer(src, dst, duplicate_policy=DuplicatePolicy.RENAME).execute()

    files = sorted(p.name for p in (dst / "2021" / "07").iterdir())
    assert files == ["a.jpg", "a_1.jpg"]


def test_disk_space_abort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9))

    class _Usage:
        free = 0

    monkeypatch.setattr(organizer.psutil, "disk_usage", lambda _p: _Usage())

    with pytest.raises(DiskSpaceError):
        Organizer(src, dst).execute()


def test_no_supported_files(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "notes.txt").write_text("hello")

    result = Organizer(src, dst).execute()

    assert result.processed == 0 and result.skipped == 0 and result.failed == 0


def test_exif_less_image_uses_filesystem_date(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    jpeg = _jpeg(src / "a.jpg")  # no EXIF
    mtime = datetime(2017, 5, 6, 7, 8, 9)
    os.utime(jpeg, (mtime.timestamp(), mtime.timestamp()))

    plan = Organizer(src, dst).plan()

    assert plan[0].dest == dst / "2017" / "05" / "a.jpg"
    assert plan[0].date_source == "filesystem"
