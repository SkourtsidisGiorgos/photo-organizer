"""Resolve the capture date of a media file.

This is the most important behavior in the app: the resolved date drives the ``YEAR/MM/``
folder layout. The resolution order is ported verbatim from the legacy
``photo_organizer.py`` (``get_exif_date_pillow`` -> ``get_exif_date_exiftool`` ->
``get_file_date``):

1. **EXIF via Pillow** for raster images (tags DateTimeOriginal, DateTimeDigitized,
   DateTime, in that order).
2. **exiftool** for RAW, video, and images Pillow couldn't date (DateTimeOriginal,
   CreateDate, MediaCreateDate, TrackCreateDate).
3. **Filesystem time** (st_ctime on Windows, else st_mtime).
4. **``datetime.now()``** as an absolute last resort.

``resolve_taken_date`` never raises and always returns a :class:`DateResult`; every problem
is logged (never printed).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from datetime import datetime
from pathlib import Path

from PIL import Image

from photorganizer.models import IMAGE_FORMATS, DateResult

logger = logging.getLogger(__name__)

# EXIF tag IDs checked in priority order (ported from the legacy organizer).
_EXIF_DATE_TAGS: tuple[int, ...] = (
    36867,  # DateTimeOriginal
    36868,  # DateTimeDigitized
    306,  # DateTime
)

# exiftool fields checked in priority order.
_EXIFTOOL_DATE_FIELDS: tuple[str, ...] = (
    "DateTimeOriginal",
    "CreateDate",
    "MediaCreateDate",
    "TrackCreateDate",
)

# Standard EXIF/exiftool datetime format: "YYYY:MM:DD HH:MM:SS".
_EXIF_DATETIME_FORMAT = "%Y:%m:%d %H:%M:%S"

# Cached exiftool availability so we probe the binary once, not once per file.
_exiftool_available: bool | None = None
_exiftool_hint_logged = False


def reset_exiftool_cache() -> None:
    """Clear the cached exiftool-availability probe (used by tests)."""
    global _exiftool_available, _exiftool_hint_logged
    _exiftool_available = None
    _exiftool_hint_logged = False


def _run_exiftool(
    args: list[str], *, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    """Thin, monkeypatchable wrapper around the exiftool subprocess call."""
    return subprocess.run(
        ["exiftool", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _exiftool_is_available() -> bool:
    """Return whether the ``exiftool`` binary is usable, probing at most once."""
    global _exiftool_available, _exiftool_hint_logged
    if _exiftool_available is not None:
        return _exiftool_available

    try:
        result = _run_exiftool(["-ver"], timeout=5)
        _exiftool_available = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        _exiftool_available = False

    if not _exiftool_available and not _exiftool_hint_logged:
        _exiftool_hint_logged = True
        logger.info(
            "exiftool not found; RAW/video dates and EXIF-less images will fall back to "
            "filesystem time. Install it for better metadata extraction:\n"
            "  - Ubuntu/Debian: sudo apt-get install libimage-exiftool-perl\n"
            "  - macOS (Homebrew): brew install exiftool\n"
            "  - Windows: https://exiftool.org/"
        )
    return _exiftool_available


def _parse_exif_datetime(value: object) -> datetime | None:
    """Parse a single EXIF/exiftool datetime value, stripping any ``+TZ`` suffix."""
    if not isinstance(value, str) or not value:
        return None
    # Drop timezone offset if present (e.g. "2023:07:01 12:00:00+02:00").
    date_str = value.split("+")[0].strip()
    try:
        return datetime.strptime(date_str, _EXIF_DATETIME_FORMAT)
    except (ValueError, TypeError):
        return None


def get_exif_date_pillow(path: Path) -> datetime | None:
    """Extract a capture date from EXIF using Pillow, or ``None`` if unavailable."""
    # GIF (and a few other formats) carry no usable EXIF.
    if path.suffix.lower() == ".gif":
        return None
    try:
        with Image.open(path) as img:
            getexif = getattr(img, "_getexif", None)
            exif = getexif() if callable(getexif) else None
            if not exif:
                return None
            for tag in _EXIF_DATE_TAGS:
                if tag in exif:
                    parsed = _parse_exif_datetime(exif[tag])
                    if parsed is not None:
                        return parsed
    except Exception as exc:  # Pillow raises a wide variety of errors on bad files.
        logger.warning("Could not read EXIF from %s: %s", path, exc)
    return None


def get_exif_date_exiftool(path: Path) -> datetime | None:
    """Extract a capture date via exiftool, or ``None`` if unavailable/missing."""
    if not _exiftool_is_available():
        return None
    try:
        result = _run_exiftool(["-json", *(f"-{f}" for f in _EXIFTOOL_DATE_FIELDS), str(path)])
        if result.returncode != 0:
            return None
        payload = json.loads(result.stdout)
        if not payload:
            return None
        data = payload[0]
        for field in _EXIFTOOL_DATE_FIELDS:
            value = data.get(field)
            if value:
                parsed = _parse_exif_datetime(value)
                if parsed is not None:
                    return parsed
    except (subprocess.SubprocessError, json.JSONDecodeError, IndexError, KeyError) as exc:
        logger.warning("exiftool failed for %s: %s", path, exc)
    return None


def _filesystem_date(path: Path) -> datetime | None:
    """Capture date from filesystem timestamps (ctime on Windows, else mtime)."""
    try:
        stat = path.stat()
        ts = stat.st_ctime if os.name == "nt" else stat.st_mtime
        return datetime.fromtimestamp(ts)
    except OSError as exc:
        logger.warning("Could not read filesystem time for %s: %s", path, exc)
        return None


def resolve_taken_date(path: Path) -> DateResult:
    """Resolve the best available capture date for ``path``.

    Always returns a :class:`DateResult`; never raises. ``DateResult.source`` records which
    method produced the date, which callers use to flag low-confidence (filesystem/now)
    dates in previews.
    """
    suffix = path.suffix.lower()

    # 1. EXIF via Pillow, for raster image formats only.
    if suffix in IMAGE_FORMATS:
        taken = get_exif_date_pillow(path)
        if taken is not None:
            return DateResult(taken=taken, source="exif")

    # 2. exiftool, for RAW/video and images Pillow could not date.
    taken = get_exif_date_exiftool(path)
    if taken is not None:
        return DateResult(taken=taken, source="exiftool")

    # 3. Filesystem timestamp.
    taken = _filesystem_date(path)
    if taken is not None:
        return DateResult(taken=taken, source="filesystem")

    # 4. Absolute last resort.
    logger.warning("No date available for %s; using current time", path)
    return DateResult(taken=datetime.now(), source="now")
