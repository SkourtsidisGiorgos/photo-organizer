"""Tests for prompt 09's date-quality hardening: timezone offsets, subseconds, and XMP
sidecars.

``tests/test_dates.py`` is left untouched — these are additive tests for the *new*
behaviors, none of which change the naive (no-offset) default path exercised there.
"""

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
    dates.reset_exiftool_cache()


def _jpeg_with_exif(path: Path, exif_ifd: dict[int, bytes]) -> Path:
    img = Image.new("RGB", (16, 16), color=(50, 60, 70))
    exif = {"0th": {}, "Exif": exif_ifd, "GPS": {}, "1st": {}, "thumbnail": None}
    img.save(path, "JPEG", exif=piexif.dump(exif))
    return path


# --- Timezone offset refinement --------------------------------------------------------


def test_pillow_offset_shifts_naive_base_across_month_boundary(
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
    assert result.taken == datetime(2024, 1, 1, 8, 30, 0)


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


def test_exiftool_offset_field_shifts_across_month(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = tmp_path / "shot.dng"
    raw.write_bytes(b"stub-raw-bytes")
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: True)

    class _Result:
        returncode = 0
        stdout = (
            '[{"DateTimeOriginal": "2023:12:31 23:30:00", "OffsetTimeOriginal": "+09:00"}]'
        )

    monkeypatch.setattr(dates, "_run_exiftool", lambda *a, **k: _Result())

    result = dates.resolve_taken_date(raw)

    assert result.source == "exiftool"
    assert result.taken == datetime(2024, 1, 1, 8, 30, 0)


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
            '[{"DateTimeOriginal": "2022:11:05 09:15:00+02:00", '
            '"OffsetTimeOriginal": "+09:00"}]'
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
                'photoshop:DateCreated="2022-05-06T10:00:00" '
                'xmp:CreateDate="1999-01-01T00:00:00"'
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
