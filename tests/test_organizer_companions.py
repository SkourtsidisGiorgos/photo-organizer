"""Tests for prompt 09's companion grouping (RAW+JPG, Live Photos, sidecars).

``tests/test_organizer.py`` is left untouched. The ``_no_exiftool`` autouse fixture in
``conftest.py`` keeps date resolution deterministic (EXIF/filesystem only) for every test
here too.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import piexif
from PIL import Image

from photorganizer.core.organizer import Organizer
from photorganizer.models import DuplicatePolicy


def _touch(path: Path, dt: datetime) -> None:
    os.utime(path, (dt.timestamp(), dt.timestamp()))


def _jpeg(path: Path, *, dt: datetime | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (16, 16), color=(10, 20, 30))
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


def test_dng_jpg_pair_jpg_inherits_raw_filesystem_date(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()

    dng = src / "IMG_001.dng"
    dng.write_bytes(b"stub-raw-bytes")
    dng_mtime = datetime(2022, 3, 15, 9, 0, 0)
    _touch(dng, dng_mtime)

    jpg = _jpeg(src / "IMG_001.jpg")  # no EXIF
    _touch(jpg, datetime(2023, 11, 1, 8, 0, 0))  # deliberately different from the RAW

    plan = Organizer(src, dst).plan()
    by_name = {m.source.name: m for m in plan}

    assert by_name["IMG_001.dng"].dest == dst / "2022" / "03" / "IMG_001.dng"
    # The JPG co-locates under the RAW's date, not its own (different) mtime.
    assert by_name["IMG_001.jpg"].dest == dst / "2022" / "03" / "IMG_001.jpg"
    assert by_name["IMG_001.jpg"].taken == dng_mtime
    assert by_name["IMG_001.jpg"].date_source == "filesystem"
    assert by_name["IMG_001.jpg"].group_primary == dng
    assert by_name["IMG_001.dng"].group_primary == dng
    assert by_name["IMG_001.dng"].companion_count == 1
    assert by_name["IMG_001.jpg"].companion_count == 0


def test_collision_renames_whole_group_consistently(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dt = datetime(2023, 1, 10, 9, 0, 0)

    dng = src / "IMG_001.dng"
    dng.write_bytes(b"stub-raw-bytes")
    _touch(dng, dt)
    _jpeg(src / "IMG_001.jpg", dt=dt)

    existing_dir = dst / "2023" / "01"
    existing_dir.mkdir(parents=True)
    (existing_dir / "IMG_001.dng").write_bytes(b"existing-raw")
    (existing_dir / "IMG_001.jpg").write_bytes(b"existing-jpg")

    Organizer(src, dst, duplicate_policy=DuplicatePolicy.RENAME).execute()

    files = sorted(p.name for p in existing_dir.iterdir())
    assert files == ["IMG_001.dng", "IMG_001.jpg", "IMG_001_1.dng", "IMG_001_1.jpg"]


def test_xmp_sidecar_travels_with_its_raw_owner(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()

    dng = src / "IMG_050.dng"
    dng.write_bytes(b"stub-raw-bytes")
    dt = datetime(2021, 6, 6, 12, 0, 0)
    _touch(dng, dt)

    xmp = src / "IMG_050.xmp"
    xmp.write_text("<x:xmpmeta xmlns:x='adobe:ns:meta/'/>", encoding="utf-8")

    plan = Organizer(src, dst).plan()
    by_name = {m.source.name: m for m in plan}

    assert "IMG_050.xmp" in by_name
    assert by_name["IMG_050.xmp"].dest == dst / "2021" / "06" / "IMG_050.xmp"
    assert by_name["IMG_050.xmp"].group_primary == dng
    assert by_name["IMG_050.dng"].companion_count == 1


def test_live_photo_video_inherits_image_primary_date(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()

    dt = datetime(2022, 8, 20, 14, 0, 0)
    jpg = _jpeg(src / "IMG_777.jpg", dt=dt)

    mov = src / "IMG_777.mov"
    mov.write_bytes(b"fake-quicktime-bytes")
    _touch(mov, datetime(2019, 1, 1))  # deliberately different; must be ignored

    plan = Organizer(src, dst).plan()
    by_name = {m.source.name: m for m in plan}

    assert by_name["IMG_777.jpg"].companion_count == 1
    assert by_name["IMG_777.mov"].group_primary == jpg
    assert by_name["IMG_777.mov"].dest == dst / "2022" / "08" / "IMG_777.mov"
    assert by_name["IMG_777.mov"].date_source == "exif"
    assert by_name["IMG_777.mov"].taken == dt


def test_near_miss_basename_does_not_pair(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()

    dng = src / "IMG_001.dng"
    dng.write_bytes(b"stub-raw-bytes")
    _touch(dng, datetime(2022, 3, 10))
    _jpeg(src / "IMG_001.jpg")
    near_miss_dt = datetime(2020, 5, 5)
    near_miss = _jpeg(src / "IMG_001 (1).jpg")
    _touch(near_miss, near_miss_dt)

    plan = Organizer(src, dst).plan()
    by_name = {m.source.name: m for m in plan}

    assert by_name["IMG_001 (1).jpg"].group_primary is None
    assert by_name["IMG_001 (1).jpg"].taken == near_miss_dt
    assert by_name["IMG_001.dng"].companion_count == 1


def test_pair_companions_disabled_plans_independently(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()

    dng = src / "IMG_900.dng"
    dng.write_bytes(b"stub-raw-bytes")
    _touch(dng, datetime(2022, 3, 10))

    jpg = _jpeg(src / "IMG_900.jpg")  # no EXIF
    jpg_mtime = datetime(2023, 9, 9)
    _touch(jpg, jpg_mtime)

    plan = Organizer(src, dst, pair_companions=False).plan()
    by_name = {m.source.name: m for m in plan}

    assert by_name["IMG_900.jpg"].group_primary is None
    assert by_name["IMG_900.jpg"].companion_count == 0
    assert by_name["IMG_900.jpg"].taken == jpg_mtime
    assert by_name["IMG_900.jpg"].dest == dst / "2023" / "09" / "IMG_900.jpg"
