"""Tests for capture-date resolution (prompt 02)."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import piexif
import pytest
from PIL import Image

from photorganizer.core import dates


@pytest.fixture(autouse=True)
def _reset_exiftool_cache() -> None:
    """Each test starts with a fresh exiftool-availability probe."""
    dates.reset_exiftool_cache()


def _write_jpeg(path: Path, *, exif_dt: datetime | None = None) -> Path:
    img = Image.new("RGB", (16, 16), color=(120, 60, 30))
    if exif_dt is not None:
        stamp = exif_dt.strftime("%Y:%m:%d %H:%M:%S").encode()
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


def test_exif_date_via_pillow(tmp_path: Path) -> None:
    dt = datetime(2021, 7, 1, 12, 30, 0)
    jpeg = _write_jpeg(tmp_path / "with_exif.jpg", exif_dt=dt)

    result = dates.resolve_taken_date(jpeg)

    assert result.source == "exif"
    assert result.taken == dt


def test_jpeg_without_exif_falls_back_to_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Force exiftool unavailable so resolution skips straight to the filesystem.
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    jpeg = _write_jpeg(tmp_path / "no_exif.jpg")

    mtime = datetime(2019, 3, 4, 8, 0, 0)
    os.utime(jpeg, (mtime.timestamp(), mtime.timestamp()))

    result = dates.resolve_taken_date(jpeg)

    assert result.source == "filesystem"
    assert result.taken == mtime


def test_gif_skips_pillow_and_uses_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    gif = tmp_path / "anim.gif"
    Image.new("RGB", (16, 16)).save(gif, "GIF")

    mtime = datetime(2020, 1, 2, 3, 4, 5)
    os.utime(gif, (mtime.timestamp(), mtime.timestamp()))

    result = dates.resolve_taken_date(gif)

    assert result.source == "filesystem"
    assert result.taken == mtime


def test_exiftool_used_for_raw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = tmp_path / "shot.dng"
    raw.write_bytes(b"not really a dng")

    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: True)

    class _Result:
        returncode = 0
        stdout = '[{"DateTimeOriginal": "2022:11:05 09:15:00+02:00"}]'

    monkeypatch.setattr(dates, "_run_exiftool", lambda *a, **k: _Result())

    result = dates.resolve_taken_date(raw)

    assert result.source == "exiftool"
    assert result.taken == datetime(2022, 11, 5, 9, 15, 0)  # timezone suffix stripped


def test_exiftool_missing_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    raw = tmp_path / "shot.cr2"
    raw.write_bytes(b"binary")
    mtime = datetime(2018, 6, 7, 10, 11, 12)
    os.utime(raw, (mtime.timestamp(), mtime.timestamp()))

    def _raise(*_a: object, **_k: object) -> None:
        raise FileNotFoundError("exiftool")

    monkeypatch.setattr(dates, "_run_exiftool", _raise)

    result = dates.resolve_taken_date(raw)

    assert result.source == "filesystem"
    assert result.taken == mtime


@pytest.mark.exiftool_test
def test_exiftool_probed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def _probe(*_a: object, **_k: object):
        calls["n"] += 1

        class _R:
            returncode = 0
            stdout = ""

        return _R()

    monkeypatch.setattr(dates, "_run_exiftool", _probe)

    assert dates._exiftool_is_available() is True
    assert dates._exiftool_is_available() is True
    assert calls["n"] == 1  # probed only once despite two calls


@pytest.mark.parametrize(
    "clock", ["1980:01:01 00:07:12", "1970:01:01 00:00:00", "2098:05:05 10:00:00"]
)
def test_unset_camera_clock_is_not_a_capture_date(tmp_path: Path, clock: str) -> None:
    """Such a photo used to be filed under 1980/01 even with the real date in its name."""
    when = datetime.strptime(clock, "%Y:%m:%d %H:%M:%S")
    path = tmp_path / "IMG_20230704_101112.jpg"
    _write_jpeg(path, exif_dt=when)

    result = dates.resolve_taken_date(path)

    assert (result.taken, result.source) == (datetime(2023, 7, 4, 10, 11, 12), "filename")


def test_hand_dated_scan_of_an_old_print_keeps_its_date(tmp_path: Path) -> None:
    path = tmp_path / "wedding.jpg"
    _write_jpeg(path, exif_dt=datetime(1974, 6, 15, 12))
    assert dates.resolve_taken_date(path).taken == datetime(1974, 6, 15, 12)
