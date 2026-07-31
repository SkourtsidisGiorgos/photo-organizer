"""CLI tests for prompt 09: --template, --no-pair-companions, and the dry-run
low-confidence count.

``tests/test_cli.py`` is left untouched; the ``_no_exiftool`` autouse fixture in
``conftest.py`` keeps date resolution deterministic here too.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import piexif
from PIL import Image
from typer.testing import CliRunner

from photorganizer.cli.main import app

runner = CliRunner()


def _jpeg(path: Path, *, dt: datetime | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (16, 16))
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


def test_organize_template_flag_creates_month_name_folder(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2023, 7, 4))

    result = runner.invoke(
        app, ["organize", str(src), str(dst), "--template", "{year}/{month_name}"]
    )

    assert result.exit_code == 0
    assert (dst / "2023" / "July" / "a.jpg").exists()


def test_organize_invalid_template_errors_with_clear_message(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()

    result = runner.invoke(app, ["organize", str(src), str(dst), "--template", "{bogus}"])

    assert result.exit_code != 0
    assert "unknown field" in result.output.lower()


def test_organize_no_pair_companions_flag_plans_independently(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()

    dng = src / "IMG_1.dng"
    dng.write_bytes(b"stub-raw-bytes")
    os.utime(dng, (datetime(2022, 1, 1).timestamp(),) * 2)

    jpg = _jpeg(src / "IMG_1.jpg")  # no EXIF
    jpg_mtime = datetime(2023, 6, 6)
    os.utime(jpg, (jpg_mtime.timestamp(),) * 2)

    result = runner.invoke(app, ["organize", str(src), str(dst), "--no-pair-companions"])

    assert result.exit_code == 0
    # Its own (filesystem) date, not inherited from the RAW sibling.
    assert (dst / "2023" / "06" / "IMG_1.jpg").exists()
    assert (dst / "2022" / "01" / "IMG_1.dng").exists()


def test_organize_pair_companions_default_co_locates_raw_jpg(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()

    dng = src / "IMG_2.dng"
    dng.write_bytes(b"stub-raw-bytes")
    dng_mtime = datetime(2022, 1, 1)
    os.utime(dng, (dng_mtime.timestamp(),) * 2)

    jpg = _jpeg(src / "IMG_2.jpg")  # no EXIF
    os.utime(jpg, (datetime(2023, 6, 6).timestamp(),) * 2)

    result = runner.invoke(app, ["organize", str(src), str(dst)])

    assert result.exit_code == 0
    assert (dst / "2022" / "01" / "IMG_2.dng").exists()
    assert (dst / "2022" / "01" / "IMG_2.jpg").exists()  # co-located with the RAW


def test_organize_dry_run_reports_low_confidence_count(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "no_exif.jpg")  # no EXIF -> falls back to filesystem time (low confidence)

    result = runner.invoke(app, ["organize", str(src), str(dst), "--dry-run"])

    assert result.exit_code == 0
    assert "will be dated from filesystem time" in result.output
