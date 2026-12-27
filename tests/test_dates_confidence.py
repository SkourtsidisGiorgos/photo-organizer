"""Tests for date quality: time zones, subseconds, XMP sidecars, videos, and file names.

EXIF dates are local wall-clock time; ``OffsetTime*`` only says how that relates to UTC. An
earlier version added the offset, filing evening photos into the next day (and, twelve times a
year, the next month).
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import piexif
import pytest
from PIL import Image, TiffImagePlugin

from photorganizer.core import dates


@pytest.fixture(autouse=True)
def _reset_exiftool_cache() -> None:
    dates.reset_exiftool_cache()


def _jpeg_with_exif(path: Path, exif_ifd: dict[int, bytes]) -> Path:
    img = Image.new("RGB", (16, 16), color=(50, 60, 70))
    exif = {"0th": {}, "Exif": exif_ifd, "GPS": {}, "1st": {}, "thumbnail": None}
    img.save(path, "JPEG", exif=piexif.dump(exif))
    return path


# --- Timezone offset refinement --------------------------------------------------------


def test_pillow_offset_never_shifts_the_local_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    photo = _jpeg_with_exif(
        tmp_path / "a.jpg",
        {
            piexif.ExifIFD.DateTimeOriginal: b"2023:12:31 23:30:00",
            piexif.ExifIFD.OffsetTimeOriginal: b"+09:00",
        },
    )

    result = dates.resolve_taken_date(photo)

    assert result.source == "exif"
    assert result.taken == datetime(2023, 12, 31, 23, 30, 0)


def test_pillow_subsec_refines_microseconds(tmp_path: Path) -> None:
    photo = _jpeg_with_exif(
        tmp_path / "a.jpg",
        {
            piexif.ExifIFD.DateTimeOriginal: b"2023:07:01 12:00:00",
            piexif.ExifIFD.SubSecTimeOriginal: b"123",
        },
    )

    result = dates.resolve_taken_date(photo)

    assert result.taken == datetime(2023, 7, 1, 12, 0, 0, 123000)


def test_naive_pillow_exif_unaffected_when_no_offset_reported(tmp_path: Path) -> None:
    """No OffsetTime* tag at all -> exactly the pre-prompt-09 code path (no tz guessing)."""
    photo = _jpeg_with_exif(
        tmp_path / "a.jpg", {piexif.ExifIFD.DateTimeOriginal: b"2023:07:01 12:00:00"}
    )

    result = dates.resolve_taken_date(photo)

    assert result.source == "exif"
    assert result.taken == datetime(2023, 7, 1, 12, 0, 0)


def test_exiftool_offset_field_never_shifts_the_local_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = tmp_path / "shot.dng"
    raw.write_bytes(b"stub-raw-bytes")
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: True)

    class _Result:
        returncode = 0
        stdout = '[{"DateTimeOriginal": "2023:12:31 23:30:00", "OffsetTimeOriginal": "+09:00"}]'

    monkeypatch.setattr(dates, "_run_exiftool", lambda *a, **k: _Result())

    result = dates.resolve_taken_date(raw)

    assert result.source == "exiftool"
    assert result.taken == datetime(2023, 12, 31, 23, 30, 0)


def test_exiftool_inline_offset_takes_precedence_over_separate_offset_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An offset already embedded in the string keeps the legacy stripped behavior."""
    raw = tmp_path / "shot.dng"
    raw.write_bytes(b"stub-raw-bytes")
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: True)

    class _Result:
        returncode = 0
        stdout = (
            '[{"DateTimeOriginal": "2022:11:05 09:15:00+02:00", "OffsetTimeOriginal": "+09:00"}]'
        )

    monkeypatch.setattr(dates, "_run_exiftool", lambda *a, **k: _Result())

    result = dates.resolve_taken_date(raw)

    assert result.taken == datetime(2022, 11, 5, 9, 15, 0)


def test_exiftool_subsec_composite_preferred_for_burst_ordering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = tmp_path / "shot.dng"
    raw.write_bytes(b"stub-raw-bytes")
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: True)

    class _Result:
        returncode = 0
        stdout = (
            '[{"DateTimeOriginal": "2023:07:01 12:00:00", '
            '"SubSecDateTimeOriginal": "2023:07:01 12:00:00.123456+02:00"}]'
        )

    monkeypatch.setattr(dates, "_run_exiftool", lambda *a, **k: _Result())

    result = dates.resolve_taken_date(raw)

    assert result.taken == datetime(2023, 7, 1, 12, 0, 0, 123456)


# --- XMP sidecar fallback ----------------------------------------------------------------

_XMP_TEMPLATE = (
    '<?xml version="1.0"?>\n'
    '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
    '  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
    '    <rdf:Description xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/"\n'
    '      xmlns:xmp="http://ns.adobe.com/xap/1.0/"\n'
    "      {attrs}\n"
    "    />\n"
    "  </rdf:RDF>\n"
    "</x:xmpmeta>\n"
)


def test_xmp_sidecar_used_between_exiftool_and_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    raw = tmp_path / "IMG_100.cr2"
    raw.write_bytes(b"stub-raw-bytes")
    mtime = datetime(2019, 1, 1)
    os.utime(raw, (mtime.timestamp(), mtime.timestamp()))

    xmp = raw.with_suffix(".xmp")
    xmp.write_text(
        _XMP_TEMPLATE.format(attrs='photoshop:DateCreated="2022-05-06T10:00:00"'),
        encoding="utf-8",
    )

    result = dates.resolve_taken_date(raw)

    assert result.source == "xmp"
    assert result.taken == datetime(2022, 5, 6, 10, 0, 0)


def test_xmp_create_date_used_when_date_created_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    raw = tmp_path / "IMG_200.cr2"
    raw.write_bytes(b"stub-raw-bytes")

    xmp = raw.with_suffix(".xmp")
    xmp.write_text(
        _XMP_TEMPLATE.format(attrs='xmp:CreateDate="2020-02-03T04:05:06"'),
        encoding="utf-8",
    )

    result = dates.resolve_taken_date(raw)

    assert result.source == "xmp"
    assert result.taken == datetime(2020, 2, 3, 4, 5, 6)


def test_xmp_date_created_wins_over_create_date_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    raw = tmp_path / "IMG_300.cr2"
    raw.write_bytes(b"stub-raw-bytes")

    xmp = raw.with_suffix(".xmp")
    xmp.write_text(
        _XMP_TEMPLATE.format(
            attrs=(
                'photoshop:DateCreated="2022-05-06T10:00:00" xmp:CreateDate="1999-01-01T00:00:00"'
            )
        ),
        encoding="utf-8",
    )

    result = dates.resolve_taken_date(raw)

    assert result.taken == datetime(2022, 5, 6, 10, 0, 0)


def test_exif_wins_over_contradicting_xmp_sidecar(tmp_path: Path) -> None:
    dt = datetime(2021, 7, 9, 10, 0, 0)
    photo = _jpeg_with_exif(
        tmp_path / "a.jpg", {piexif.ExifIFD.DateTimeOriginal: b"2021:07:09 10:00:00"}
    )

    xmp = photo.with_suffix(".xmp")
    xmp.write_text(
        _XMP_TEMPLATE.format(attrs='photoshop:DateCreated="1999-01-01T00:00:00"'),
        encoding="utf-8",
    )

    result = dates.resolve_taken_date(photo)

    assert result.source == "exif"
    assert result.taken == dt


def test_no_xmp_sidecar_falls_back_to_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    raw = tmp_path / "no_sidecar.cr2"
    raw.write_bytes(b"stub-raw-bytes")
    mtime = datetime(2018, 3, 4, 5, 6, 7)
    os.utime(raw, (mtime.timestamp(), mtime.timestamp()))

    result = dates.resolve_taken_date(raw)

    assert result.source == "filesystem"
    assert result.taken == mtime


# --- Offsets embedded in the value -------------------------------------------------------


@pytest.mark.parametrize("suffix", ["", "Z", "+02:00", "-05:00", "-0500", ".25-05:00"])
def test_embedded_offset_is_dropped_not_fatal(suffix: str) -> None:
    parsed = dates._parse_exif_datetime(f"2023:07:01 12:00:00{suffix}")
    assert parsed is not None
    assert parsed.replace(microsecond=0) == datetime(2023, 7, 1, 12, 0, 0)


@pytest.mark.parametrize("value", ["0000:00:00 00:00:00", "    :  :     :  :  ", "", None, 7])
def test_unset_dates_are_ignored(value: object) -> None:
    assert dates._parse_exif_datetime(value) is None


def test_exif_is_read_from_tiff_based_raw_without_exiftool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    raw = tmp_path / "VX1.DNG"
    tags = TiffImagePlugin.ImageFileDirectory_v2()
    tags[0x8769] = {36867: "2024:08:14 23:24:22"}
    Image.new("RGB", (8, 8)).save(raw, "TIFF", tiffinfo=tags)

    result = dates.resolve_taken_date(raw)

    assert (result.taken, result.source) == (datetime(2024, 8, 14, 23, 24, 22), "exif")


# --- Videos ------------------------------------------------------------------------------


@pytest.fixture
def athens(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run with this computer's clock set to Athens (UTC+2 in winter)."""
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    monkeypatch.setenv("TZ", "EET-2EEST,M3.5.0/3,M10.5.0/4")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _video(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, **fields: str) -> Path:
    video = tmp_path / name
    video.write_bytes(b"video")
    mtime = datetime(2020, 6, 6).timestamp()
    os.utime(video, (mtime, mtime))

    class _Result:
        returncode = 0
        stdout = json.dumps([{"SourceFile": str(video), **fields}])

    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: True)
    monkeypatch.setattr(dates, "_run_exiftool", lambda *a, **k: _Result())
    return video


def test_quicktime_utc_date_is_converted_to_local_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, athens: None
) -> None:
    video = _video(tmp_path, monkeypatch, "MVI_1.mp4", CreateDate="2023:12:31 22:30:00")
    result = dates.resolve_taken_date(video)
    assert (result.taken, result.source) == (datetime(2024, 1, 1, 0, 30), "exiftool")


def test_phones_own_timestamp_beats_utc_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, athens: None
) -> None:
    """Shot in Tokyo, viewed in Athens: only the file name knows the local time."""
    video = _video(
        tmp_path, monkeypatch, "VID_20240101_083000.mp4", CreateDate="2023:12:31 23:31:10"
    )
    assert dates.resolve_taken_date(video).taken == datetime(2024, 1, 1, 8, 30)


def test_unrelated_date_in_video_name_does_not_win(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, athens: None
) -> None:
    video = _video(
        tmp_path, monkeypatch, "edit 20190101_000000.mp4", CreateDate="2023:06:01 10:00:00"
    )
    assert dates.resolve_taken_date(video).taken == datetime(2023, 6, 1, 13, 0)


def test_apple_creation_date_is_already_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, athens: None
) -> None:
    video = _video(
        tmp_path,
        monkeypatch,
        "IMG_1.MOV",
        CreateDate="2023:12:31 15:30:00",
        CreationDate="2024:01:01 00:30:00+09:00",
    )
    assert dates.resolve_taken_date(video).taken == datetime(2024, 1, 1, 0, 30)


def test_quicktime_epoch_means_no_date(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    video = _video(tmp_path, monkeypatch, "clip.mov", CreateDate="1904:01:01 00:00:00")
    result = dates.resolve_taken_date(video)
    assert (result.taken, result.source) == (datetime(2020, 6, 6), "filesystem")


# --- File names --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("IMG_20250531_211430.jpg", datetime(2025, 5, 31, 21, 14, 30)),
        ("IMG_20250531_211430_1.jpg", datetime(2025, 5, 31, 21, 14, 30)),
        ("20250531_211430.jpg", datetime(2025, 5, 31, 21, 14, 30)),
        ("VID20250531211430.mp4", datetime(2025, 5, 31, 21, 14, 30)),
        ("Screenshot_20250531-211430_Chrome.png", datetime(2025, 5, 31, 21, 14, 30)),
        ("Screenshot_2025-05-31-21-14-30-123_com.app.png", datetime(2025, 5, 31, 21, 14, 30)),
        ("Screenshot from 2025-05-31 21-14-30.png", datetime(2025, 5, 31, 21, 14, 30)),
        ("Screenshot 2025-05-31 at 9.14.30 PM.png", datetime(2025, 5, 31, 21, 14, 30)),
        ("Screen Shot 2025-05-31 at 12.14.30 AM.png", datetime(2025, 5, 31, 0, 14, 30)),
        ("WhatsApp Image 2025-05-31 at 21.14.30.jpeg", datetime(2025, 5, 31, 21, 14, 30)),
        ("2025-05-31 21.14.30.jpg", datetime(2025, 5, 31, 21, 14, 30)),
        ("signal-2025-05-31-211430.jpg", datetime(2025, 5, 31, 21, 14, 30)),
        ("IMG-20190615-WA0001.jpg", datetime(2019, 6, 15, 12, 0)),
        ("scan 1998-07-04.jpg", datetime(1998, 7, 4, 12, 0)),
    ],
)
def test_filename_dates(name: str, expected: datetime) -> None:
    assert dates.get_filename_date(Path("/nonexistent") / name) == expected


@pytest.mark.parametrize(
    "name",
    [
        "VX013590.DNG",
        "IMG_1234_5678.jpg",
        "IMG_20251331_120000.jpg",
        "IMG_20230230.jpg",
        "+302019061512345.jpg",
        "1560601234567.jpg",
        "DSC_20991231_120000.jpg",
        "holiday.jpg",
    ],
)
def test_names_without_a_real_date(name: str) -> None:
    assert dates.get_filename_date(Path("/nonexistent") / name) is None


def test_pixel_names_are_utc(athens: None) -> None:
    taken = dates.get_filename_date(Path("/x/PXL_20231231_223000123.jpg"))
    assert taken == datetime(2024, 1, 1, 0, 30)


def test_whatsapp_photo_is_filed_by_its_name_not_its_copy_date(tmp_path: Path) -> None:
    photo = tmp_path / "IMG-20190615-WA0001.jpg"
    Image.new("RGB", (8, 8)).save(photo)
    result = dates.resolve_taken_date(photo)
    assert (result.taken, result.source) == (datetime(2019, 6, 15, 12, 0), "filename")

    same_day = datetime(2019, 6, 15, 18, 45, 10)
    os.utime(photo, (same_day.timestamp(), same_day.timestamp()))
    assert dates.resolve_taken_date(photo).taken == same_day


def test_exif_beats_the_file_name(tmp_path: Path) -> None:
    photo = _jpeg_with_exif(
        tmp_path / "IMG_20200101_000000.jpg",
        {piexif.ExifIFD.DateTimeOriginal: b"2021:07:09 10:00:00"},
    )
    assert dates.resolve_taken_date(photo).taken == datetime(2021, 7, 9, 10, 0)


# --- A sandboxed exiftool ------------------------------------------------------------------


def test_sandboxed_exiftool_is_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class _Result:
        returncode = 1
        stdout = ""
        stderr = "Error: File not found - /tmp/a.mp4"

    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: True)
    monkeypatch.setattr(dates, "_run_exiftool", lambda *a, **k: _Result())
    for name in ("a.mp4", "b.mp4"):
        (tmp_path / name).write_bytes(b"video")
        assert dates.resolve_taken_date(tmp_path / name).source == "filesystem"

    assert sum("sandboxed" in r.message for r in caplog.records) == 1


def test_a_sandboxed_exiftool_gets_the_opened_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Firejail and snap hide most folders from exiftool, but not a file that is handed to it."""
    video = tmp_path / "GX010001.MP4"
    video.write_bytes(b"video")
    read: list[bytes] = []

    class _Blocked:
        returncode, stdout, stderr = 1, "", f"Error: File not found - {video}"

    class _Read:
        returncode, stdout, stderr = 0, '[{"DateTimeOriginal": "2024:07:08 09:10:11"}]', ""

    def run(args, *, timeout=None, stdin=None):  # type: ignore[no-untyped-def]
        if args[-1] != "-":
            return _Blocked()
        read.append(stdin.read())
        return _Read()

    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: True)
    monkeypatch.setattr(dates, "_run_exiftool", run)

    assert dates.resolve_taken_date(video).taken == datetime(2024, 7, 8, 9, 10, 11)
    assert read == [b"video"]
