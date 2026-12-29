"""Resolve the capture date of a media file.

This is the most important behavior in the app: the resolved date drives the destination
folder layout. What matters is the **wall-clock time where the photo was taken** — a New Year's
Eve photo belongs in December wherever it was shot. In order of preference:

1. **EXIF via Pillow** for images and TIFF-based RAW files (tags DateTimeOriginal,
   DateTimeDigitized, DateTime, in that order).
2. **exiftool** for video, other RAW files, and images Pillow couldn't date.
3. **``.xmp`` sidecar** (same basename): ``photoshop:DateCreated`` / ``xmp:CreateDate``.
4. **The file name**, when it carries a timestamp (``IMG-20190615-WA0001.jpg``). Messaging apps
   strip the metadata but keep the date there.
5. **Filesystem time** — the date of the last copy, as often as not.
6. **``datetime.now()``** as an absolute last resort.

Time zones:

- EXIF date tags *are* local wall-clock time. ``OffsetTime*`` says how that relates to UTC; it
  must never be added to the time. The same goes for an offset embedded in the value
  (``...12:00:00-05:00``): the digits are already local.
- QuickTime/MP4 creation dates are **UTC** by specification, with no hint of the local time. If
  the file name has the phone's own timestamp for the same clip, that is the local time;
  otherwise the date is converted to this computer's time zone. Apple's ``CreationDate`` field
  carries real local time and wins over both.

``SubSecTime*`` values refine ordering to the microsecond for burst sequences, when present.

``resolve_taken_date`` never raises and always returns a :class:`DateResult`; every problem is
logged (never printed).
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import IO

from PIL import ExifTags, Image

from photorganizer.models import IMAGE_FORMATS, RAW_FORMATS, VIDEO_FORMATS, DateResult

logger = logging.getLogger(__name__)

# EXIF tag IDs checked in priority order (ported from the legacy organizer).
_EXIF_DATE_TAGS: tuple[int, ...] = (
    36867,  # DateTimeOriginal
    36868,  # DateTimeDigitized
    306,  # DateTime
)

# The Exif sub-IFD, where every date tag except DateTime lives.
_EXIF_IFD = 0x8769
# EXIF tag IDs for the SubSecTime* sibling of each date tag above.
_EXIF_SUBSEC_TAGS: dict[int, int] = {
    36867: 37521,  # DateTimeOriginal -> SubSecTimeOriginal
    36868: 37522,  # DateTimeDigitized -> SubSecTimeDigitized
    306: 37520,  # DateTime -> SubSecTime
}

# exiftool fields checked in priority order. CreationDate is Apple's local-time video field.
_EXIFTOOL_DATE_FIELDS: tuple[str, ...] = (
    "SubSecDateTimeOriginal",
    "DateTimeOriginal",
    "CreationDate",
    "CreateDate",
    "MediaCreateDate",
    "TrackCreateDate",
)
_EXIFTOOL_SUBSEC_FIELDS: dict[str, str] = {
    "DateTimeOriginal": "SubSecTimeOriginal",
    "CreateDate": "SubSecTimeDigitized",
}
# Fields that hold UTC when they come from a QuickTime-family container.
_QUICKTIME_UTC_FIELDS: frozenset[str] = frozenset(
    {"CreateDate", "MediaCreateDate", "TrackCreateDate"}
)
_QUICKTIME_SUFFIXES: frozenset[str] = frozenset({".mov", ".mp4", ".m4v", ".3gp", ".3g2"})
# A video's own name and its UTC metadata describe the same clip if they are this close: the
# largest UTC offset is 14 h, and phones stamp the metadata when recording *ends*.
_SAME_CLIP_WINDOW = timedelta(hours=20)

_JPEG_SUFFIXES: frozenset[str] = frozenset({".jpg", ".jpeg", ".jpe", ".jfif"})
# How the segments of a JPG start that hold no date, or one that Pillow can read. An empty text
# allows anything, and a segment that isn't listed may hold a date.
_DATELESS_SEGMENTS: dict[str, tuple[bytes, ...]] = {
    "APP0": (b"JFIF\0", b"JFXX\0"),
    "APP1": (b"Exif\0",),
    "APP2": (b"ICC_PROFILE\0", b"MPF\0"),
    "APP12": (b"Ducky",),
    "APP13": (b"Photoshop 3.0\0",),
    "APP14": (b"Adobe",),
    "COM": (b"",),
}
# Photoshop resources that hold EXIF (two kinds) or XMP.
_DATED_RESOURCES: frozenset[int] = frozenset({0x0422, 0x0423, 0x0424})
# EXIF tags that exiftool may get a date from: the two dates themselves, in case it understands
# what Pillow doesn't, then XMP, IPTC, Photoshop, and the camera maker's own notes.
_TAGS_FOR_EXIFTOOL: frozenset[int] = frozenset({36867, 36868, 700, 33723, 34377, 37500})

# Image formats Pillow may lack a decoder for; failing to open one is not worth a warning.
_MAYBE_PILLOW: frozenset[str] = frozenset({".heic", ".heif", ".avif"})

# Digital capture dates before this are an unset clock, not history.
_MIN_YEAR = 1971
# The days clocks start counting from when nobody has set them.
_CLOCK_EPOCHS: frozenset[date] = frozenset({date(1904, 1, 1), date(1970, 1, 1), date(1980, 1, 1)})

# Cap each per-file exiftool call so one wedged invocation can't stall a whole scan.
_EXIFTOOL_TIMEOUT = 10.0

# Cached exiftool availability so we probe the binary once, not once per file.
_exiftool_available: bool | None = None
_exiftool_hint_logged = False
_exiftool_blocked_logged = False
# A sandbox hides the files from exiftool, so they are opened for it. See _read_exiftool.
_exiftool_is_sandboxed = False

# An EXIF/exiftool datetime: "YYYY:MM:DD HH:MM:SS", optional fraction, optional UTC offset.
_EXIF_DATETIME_RE = re.compile(
    r"^(\d{4})[:/-](\d{2})[:/-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?"
    r"\s*(Z|[+-]\d{2}:?\d{2})?$"
)

# Timestamps embedded in file names. Bounded by non-digits, so ids and phone numbers that
# merely contain a plausible date don't match.
_COMPACT_NAME_RE = re.compile(  # IMG_20240131_235959, PXL_20240131_235959123, IMG-20240131-WA0001
    r"(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])"
    r"(?:[-_ T.]?([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?:\d{3})?)?(?!\d)"
)
# Screenshot_2024-01-31-23-59-59, WhatsApp Image 2024-01-31 at 23.59.59
_DASHED_NAME_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})[-_.](0[1-9]|1[0-2])[-_.](0[1-9]|[12]\d|3[01])"
    r"(?:(?:[-_ T.]| at )(\d{1,2})[-_.:h]?([0-5]\d)[-_.:m]?([0-5]\d)(?:\s?([AaPp])[Mm])?)?(?!\d)"
)

# --- XMP sidecar date fields, in priority order (prompt 09) ---------------------------
_XMP_DATE_FIELDS: tuple[str, ...] = ("DateCreated", "CreateDate")


def reset_exiftool_cache() -> None:
    """Clear the cached exiftool-availability probe (used by tests)."""
    global _exiftool_available, _exiftool_hint_logged, _exiftool_blocked_logged
    global _exiftool_is_sandboxed
    _exiftool_available = None
    _exiftool_hint_logged = False
    _exiftool_blocked_logged = False
    _exiftool_is_sandboxed = False


def _run_exiftool(
    args: list[str], *, timeout: float | None = None, stdin: IO[bytes] | None = None
) -> subprocess.CompletedProcess[str]:
    """Thin, monkeypatchable wrapper around the exiftool subprocess call."""
    return subprocess.run(
        ["exiftool", *args],
        stdin=stdin if stdin is not None else subprocess.DEVNULL,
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


def _as_str(value: object) -> str | None:
    """Coerce a raw EXIF/exiftool value to ``str`` (decoding bytes), or ``None``."""
    if isinstance(value, bytes):
        value = value.decode(errors="ignore")
    return value.strip(" \t\r\n\x00") if isinstance(value, str) else None


def _parse_micros(value: object) -> int | None:
    """Parse fractional-second digits (``"12"`` = 0.12 s) into microseconds."""
    text = _as_str(value if not isinstance(value, int) else str(value))
    if not text or not text.isdigit():
        return None
    return int((text + "000000")[:6])


def _parse_exif_datetime(value: object, subsec: object = None) -> datetime | None:
    """Parse an EXIF/exiftool datetime to its literal wall-clock digits.

    A UTC offset is recognized and dropped: it annotates the time, it doesn't modify it.
    """
    text = _as_str(value)
    match = _EXIF_DATETIME_RE.match(text) if text else None
    if match is None:
        return None
    *digits, fraction, _offset = match.groups()
    micros = _parse_micros(fraction) or _parse_micros(subsec) or 0
    year, month, day, hour, minute, second = (int(d) for d in digits)
    try:
        return datetime(year, month, day, hour, minute, second, micros)
    except ValueError:  # e.g. the "0000:00:00 00:00:00" cameras write when the clock is unset
        return None


def _is_real_date(taken: datetime) -> bool:
    """Whether a camera date can be true, rather than an unset clock's 1970, 1904, or 2098."""
    if taken > datetime.now() + timedelta(days=1):
        return False
    # An early year alone proves nothing: scans of old prints are dated by hand.
    return taken.date() not in _CLOCK_EPOCHS


def _utc_to_local(value: datetime) -> datetime:
    """Convert naive UTC to naive local time on this computer."""
    return value.replace(tzinfo=UTC).astimezone().replace(tzinfo=None)


def get_exif_date_pillow(path: Path) -> datetime | None:
    """Extract a capture date from EXIF using Pillow, or ``None`` if unavailable."""
    # GIF (and a few other formats) carry no usable EXIF.
    if path.suffix.lower() == ".gif":
        return None
    try:
        with Image.open(path) as img:
            main = img.getexif()
            if not main:
                return None
            tags = {**main, **main.get_ifd(_EXIF_IFD)}
        for tag in _EXIF_DATE_TAGS:
            parsed = _parse_exif_datetime(tags.get(tag), tags.get(_EXIF_SUBSEC_TAGS[tag]))
            if parsed is not None and _is_real_date(parsed):
                return parsed
    except Exception as exc:  # Pillow raises a wide variety of errors on bad files.
        # Pillow can't open every RAW/HEIC flavour, and exiftool gets its turn next.
        expected = path.suffix.lower() in RAW_FORMATS or path.suffix.lower() in _MAYBE_PILLOW
        level = logging.DEBUG if expected else logging.WARNING
        logger.log(level, "Could not read EXIF from %s: %s", path, exc)
    return None


def _holds_no_other_date(path: Path) -> bool:
    """Whether exiftool couldn't find a date in this photo either, after Pillow found none.

    Starting it takes up to a second, and chat apps remove the date from thousands of photos. Only
    a JPG tells so easily: all it has to say comes before the picture. Everything that Pillow
    doesn't understand counts as a maybe.
    """
    try:
        with Image.open(path) as img:
            segments = getattr(img, "applist", None)
            if img.format not in ("JPEG", "MPO") or segments is None:
                return False
            if not all(
                data.startswith(_DATELESS_SEGMENTS.get(name, ())) for name, data in segments
            ):
                return False
            if not _DATED_RESOURCES.isdisjoint(img.info.get("photoshop") or ()):
                return False
            main = img.getexif()
            blocks = (main, main.get_ifd(_EXIF_IFD), main.get_ifd(ExifTags.IFD.IFD1))
            return all(_TAGS_FOR_EXIFTOOL.isdisjoint(block) for block in blocks)
    except Exception:  # Pillow raises a wide variety of errors on bad files.
        return False


def _warn_exiftool_blocked(path: Path) -> None:
    """Say (once) that exiftool runs but can't see the user's files."""
    global _exiftool_blocked_logged
    if not _exiftool_blocked_logged:
        _exiftool_blocked_logged = True
        logger.warning(
            "exiftool cannot see %s although the file exists. It is probably sandboxed (snap, "
            "firejail), so videos and some RAW files will be dated by file name or file time.",
            path,
        )


def _read_exiftool(path: Path) -> dict[str, object]:
    """Run exiftool on one file and return the requested fields (empty on any problem)."""
    fields = [
        "-json",
        *(f"-{f}" for f in _EXIFTOOL_DATE_FIELDS),
        *(f"-{f}" for f in _EXIFTOOL_SUBSEC_FIELDS.values()),
    ]

    def run_on_open_file() -> subprocess.CompletedProcess[str]:
        with path.open("rb") as f:
            return _run_exiftool([*fields, "-"], timeout=_EXIFTOOL_TIMEOUT, stdin=f)

    global _exiftool_is_sandboxed
    try:
        result = run_on_open_file() if _exiftool_is_sandboxed else None
        if result is None or result.returncode != 0:
            result = _run_exiftool([*fields, str(path.absolute())], timeout=_EXIFTOOL_TIMEOUT)
        if (
            result.returncode != 0
            and "not found" in (getattr(result, "stderr", None) or "")
            and path.exists()
        ):
            # A sandboxed exiftool can't open the file, but it can read one opened for it.
            if not _exiftool_is_sandboxed:
                result = run_on_open_file()
                _exiftool_is_sandboxed = result.returncode == 0
            if result.returncode != 0:
                _warn_exiftool_blocked(path)
        if result.returncode != 0:
            return {}
        payload = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.warning("exiftool failed for %s: %s", path, exc)
        return {}
    data = payload[0] if isinstance(payload, list) and payload else None
    return data if isinstance(data, dict) else {}


def _exiftool_date(path: Path) -> tuple[datetime | None, bool]:
    """Best exiftool date for ``path`` and whether that date is in UTC."""
    if not _exiftool_is_available():
        return None, False
    data = _read_exiftool(path)
    suffix = path.suffix.lower()
    for name in _EXIFTOOL_DATE_FIELDS:
        value = data.get(name)
        parsed = _parse_exif_datetime(value, data.get(_EXIFTOOL_SUBSEC_FIELDS.get(name, "")))
        if parsed is None or parsed.year < _MIN_YEAR or not _is_real_date(parsed):
            continue
        is_utc = (suffix in _QUICKTIME_SUFFIXES and name in _QUICKTIME_UTC_FIELDS) or (
            suffix in VIDEO_FORMATS and str(value).endswith("Z")
        )
        return parsed, is_utc
    return None, False


def get_exif_date_exiftool(path: Path) -> datetime | None:
    """Extract a (local) capture date via exiftool, or ``None`` if unavailable/missing."""
    taken, is_utc = _exiftool_date(path)
    return _utc_to_local(taken) if taken is not None and is_utc else taken


def _date_in_name(path: Path) -> tuple[datetime | None, bool]:
    """A timestamp embedded in the file name, and whether it includes the time of day."""
    stem = path.stem
    match = _COMPACT_NAME_RE.search(stem) or _DASHED_NAME_RE.search(stem)
    if match is None:
        return None, False
    year, month, day, hour, minute, second, *rest = match.groups()
    try:
        if hour is None:
            return datetime(int(year), int(month), int(day)), False
        hours = int(hour)
        if rest and rest[0]:  # 12-hour clock
            hours = hours % 12 + (12 if rest[0] in "pP" else 0)
        taken = datetime(int(year), int(month), int(day), hours, int(minute), int(second))
    except ValueError:
        return None, False
    if stem.upper().startswith("PXL_"):  # Google Pixel names its files in UTC
        taken = _utc_to_local(taken)
    return taken, True


def get_filename_date(path: Path) -> datetime | None:
    """Capture date from a timestamp in the file name, or ``None``.

    A name with only a date gets its time of day from the file's timestamp if that is from the
    same day, else noon.
    """
    taken, has_time = _date_in_name(path)
    if taken is None or taken > datetime.now() + timedelta(days=1):
        return None
    if has_time:
        return taken
    fallback = _filesystem_date(path)
    if fallback is not None and fallback.date() == taken.date():
        return fallback
    return taken.replace(hour=12)


def _parse_xmp_datetime(value: str) -> datetime | None:
    """Parse an XMP date value (ISO 8601, optionally with a trailing offset)."""
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


def _parse_xmp_file(path: Path) -> datetime | None:
    """Extract the first known date field from an XMP/RDF sidecar file."""
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError) as exc:
        logger.warning("Could not parse XMP sidecar %s: %s", path, exc)
        return None

    found: dict[str, str] = {}
    for elem in root.iter():
        for attr_name, attr_value in elem.attrib.items():
            local = attr_name.rsplit("}", 1)[-1]
            if local in _XMP_DATE_FIELDS and local not in found and attr_value.strip():
                found[local] = attr_value
        local_tag = elem.tag.rsplit("}", 1)[-1]
        text = elem.text
        if local_tag in _XMP_DATE_FIELDS and local_tag not in found and text and text.strip():
            found[local_tag] = text

    for name in _XMP_DATE_FIELDS:  # priority order: DateCreated before CreateDate
        if name in found:
            parsed = _parse_xmp_datetime(found[name])
            if parsed is not None:
                return parsed
    return None


def get_xmp_sidecar_date(path: Path) -> datetime | None:
    """Read a same-basename ``.xmp`` sidecar's capture date, or ``None`` if absent/unusable."""
    for suffix in (".xmp", ".XMP"):
        candidate = path.with_suffix(suffix)
        if candidate.is_file():
            parsed = _parse_xmp_file(candidate)
            if parsed is not None:
                return parsed
    return None


def _filesystem_date(path: Path) -> datetime | None:
    """Capture date from filesystem timestamps (the older of the two on Windows, else mtime).

    Windows' ctime is the creation time, but of *this copy*: copying a photo resets it to now
    while keeping mtime.
    """
    try:
        stat = path.stat()
        ts = min(stat.st_ctime, stat.st_mtime) if os.name == "nt" else stat.st_mtime
        return datetime.fromtimestamp(ts)
    except (OSError, OverflowError, ValueError) as exc:
        logger.warning("Could not read filesystem time for %s: %s", path, exc)
        return None


def resolve_taken_date(path: Path) -> DateResult:
    """Resolve the best available capture date for ``path``.

    Always returns a :class:`DateResult`; never raises. ``DateResult.source`` records which
    method produced the date, which callers use to flag low-confidence (filesystem/now)
    dates in previews.
    """
    suffix = path.suffix.lower()

    # 1. EXIF via Pillow. Most RAW formats are TIFF inside, so this usually works for them too
    #    and saves starting an exiftool process per file.
    if suffix in IMAGE_FORMATS or suffix in RAW_FORMATS:
        taken = get_exif_date_pillow(path)
        if taken is not None:
            return DateResult(taken=taken, source="exif")

    # 2. exiftool, for videos and whatever Pillow could not date.
    taken, is_utc = None, False
    if suffix not in _JPEG_SUFFIXES or not _holds_no_other_date(path):
        taken, is_utc = _exiftool_date(path)
    if taken is not None and is_utc:
        named, has_time = _date_in_name(path)
        if named is not None and has_time and abs(named - taken) <= _SAME_CLIP_WINDOW:
            return DateResult(taken=named, source="filename")
        taken = _utc_to_local(taken)
    if taken is not None:
        return DateResult(taken=taken, source="exiftool")

    # 3. XMP sidecar (same basename).
    taken = get_xmp_sidecar_date(path)
    if taken is not None:
        return DateResult(taken=taken, source="xmp")

    # 4. Timestamp in the file name.
    taken = get_filename_date(path)
    if taken is not None:
        return DateResult(taken=taken, source="filename")

    # 5. Filesystem timestamp.
    taken = _filesystem_date(path)
    if taken is not None:
        return DateResult(taken=taken, source="filesystem")

    # 6. Absolute last resort.
    logger.warning("No date available for %s; using current time", path)
    return DateResult(taken=datetime.now(), source="now")
