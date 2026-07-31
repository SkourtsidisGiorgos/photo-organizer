"""Resolve the capture date of a media file.

This is the most important behavior in the app: the resolved date drives the destination
folder layout. The resolution order is ported verbatim from the legacy ``photo_organizer.py``
(``get_exif_date_pillow`` -> ``get_exif_date_exiftool`` -> ``get_file_date``), extended in
prompt 09 with an XMP-sidecar fallback and timezone/subsecond refinement:

1. **EXIF via Pillow** for raster images (tags DateTimeOriginal, DateTimeDigitized, DateTime,
   in that order).
2. **exiftool** for RAW, video, and images Pillow couldn't date (DateTimeOriginal, CreateDate,
   MediaCreateDate, TrackCreateDate).
3. **``.xmp`` sidecar** (same basename): ``photoshop:DateCreated`` / ``xmp:CreateDate``.
4. **Filesystem time** (st_ctime on Windows, else st_mtime).
5. **``datetime.now()``** as an absolute last resort.

Timezone/subsecond refinement (prompt 09) only ever changes behavior when the metadata
*separately* reports an offset or subsecond value:

- A **naive** timestamp (no offset info at all — today's overwhelming default, and every
  pre-existing fixture) takes the exact same code path as before.
- A timestamp whose string already **embeds** a ``+TZ``/``-TZ`` suffix keeps the legacy
  behavior of stripping it and reading the digits literally (this is what the original
  ``test_exiftool_used_for_raw`` fixture exercises and must keep doing).
- Only when a *separate* ``OffsetTime*`` field is reported alongside a naive base value do we
  treat the base as UTC and shift it by that offset to land on the correct local wall-clock
  day (e.g. a video's ``CreateDate``/``OffsetTimeDigitized`` pair near midnight must not land
  in the wrong month).
- ``SubSecTime*``/``SubSecDateTimeOriginal`` values refine ordering to the microsecond for
  burst sequences, when present.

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
from datetime import datetime, timedelta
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

# EXIF tag IDs for the OffsetTime*/SubSecTime* siblings of each date tag above (prompt 09).
_EXIF_OFFSET_TAGS: dict[int, int] = {
    36867: 36881,  # DateTimeOriginal -> OffsetTimeOriginal
    36868: 36882,  # DateTimeDigitized -> OffsetTimeDigitized
    306: 36880,  # DateTime -> OffsetTime
}
_EXIF_SUBSEC_TAGS: dict[int, int] = {
    36867: 37521,  # DateTimeOriginal -> SubSecTimeOriginal
    36868: 37522,  # DateTimeDigitized -> SubSecTimeDigitized
    306: 37520,  # DateTime -> SubSecTime
}

# exiftool fields checked in priority order.
_EXIFTOOL_DATE_FIELDS: tuple[str, ...] = (
    "DateTimeOriginal",
    "CreateDate",
    "MediaCreateDate",
    "TrackCreateDate",
)

# exiftool OffsetTime*/SubSecTime* sibling fields for the two EXIF-backed date fields above
# (MediaCreateDate/TrackCreateDate are QuickTime composites with no matching offset tag).
_EXIFTOOL_OFFSET_FIELDS: dict[str, str] = {
    "DateTimeOriginal": "OffsetTimeOriginal",
    "CreateDate": "OffsetTimeDigitized",
}
_EXIFTOOL_SUBSEC_FIELDS: dict[str, str] = {
    "DateTimeOriginal": "SubSecTimeOriginal",
    "CreateDate": "SubSecTimeDigitized",
}
# Extra fields requested from exiftool purely to feed the refinement above; harmless (and
# simply absent from the payload) for files/exiftool versions that don't report them.
_EXIFTOOL_EXTRA_FIELDS: tuple[str, ...] = (
    "SubSecDateTimeOriginal",
    "OffsetTimeOriginal",
    "OffsetTimeDigitized",
    "OffsetTime",
    "SubSecTimeOriginal",
    "SubSecTimeDigitized",
    "SubSecTime",
)

# Standard EXIF/exiftool datetime format: "YYYY:MM:DD HH:MM:SS".
_EXIF_DATETIME_FORMAT = "%Y:%m:%d %H:%M:%S"

# Cap each per-file exiftool call so one wedged invocation can't stall a whole scan.
_EXIFTOOL_TIMEOUT = 10.0

# Cached exiftool availability so we probe the binary once, not once per file.
_exiftool_available: bool | None = None
_exiftool_hint_logged = False

# --- Timezone / subsecond refinement helpers (prompt 09) -----------------------------

# Matches an offset already embedded at the end of a raw EXIF/exiftool datetime string
# (e.g. "...12:00:00+02:00") — such values keep the legacy stripped-literal behavior.
_INLINE_OFFSET_RE = re.compile(r"[+-]\d{2}:?\d{2}$")
# A standalone OffsetTime*/OffsetTimeOriginal-style value, e.g. "+09:00", "-0500", "Z".
_OFFSET_VALUE_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")
# The exiftool "SubSecDateTimeOriginal" composite: base datetime, optional fractional
# seconds, optional trailing offset (offset is ignored — same literal-digits philosophy as
# the legacy inline-offset stripping).
_SUBSEC_COMPOSITE_RE = re.compile(
    r"^(?P<base>\d{4}:\d{2}:\d{2} \d{2}:\d{2}:\d{2})(?:\.(?P<frac>\d+))?(?:[+-]\d{2}:?\d{2}|Z)?$"
)

# --- XMP sidecar date fields, in priority order (prompt 09) ---------------------------
_XMP_DATE_FIELDS: tuple[str, ...] = ("DateCreated", "CreateDate")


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


def _as_str(value: object) -> str | None:
    """Coerce a raw EXIF/exiftool value to ``str`` (decoding bytes), or ``None``."""
    if isinstance(value, bytes):
        value = value.decode(errors="ignore")
    return value if isinstance(value, str) else None


def _has_inline_offset(value: str) -> bool:
    """Whether ``value`` already embeds a ``+TZ``/``-TZ`` suffix (legacy stripping applies)."""
    return bool(_INLINE_OFFSET_RE.search(value.strip()))


def _parse_offset_delta(value: object) -> timedelta | None:
    """Parse a standalone ``OffsetTime*`` value (e.g. ``"+09:00"``) into a :class:`timedelta`."""
    text = _as_str(value)
    if text is None:
        return None
    text = text.strip()
    if text.upper() == "Z":
        return timedelta(0)
    match = _OFFSET_VALUE_RE.match(text)
    if not match:
        return None
    sign, hours, minutes = match.groups()
    delta = timedelta(hours=int(hours), minutes=int(minutes))
    return -delta if sign == "-" else delta


def _parse_subsec_micros(value: object) -> int | None:
    """Parse a ``SubSecTime*`` value (fractional-second digits) into microseconds."""
    text = _as_str(value)
    if text is None:
        return None
    digits = text.strip()
    if not digits or not digits.isdigit():
        return None
    return int((digits + "000000")[:6])


def _refine_datetime(
    raw_value: object,
    offset_value: object = None,
    subsec_value: object = None,
) -> datetime | None:
    """Parse a date field, refining it with an optional subsecond and timezone offset.

    A bare naive timestamp (no ``offset_value`` reported at all) takes the exact same code
    path as :func:`_parse_exif_datetime` always has. A timestamp that already embeds its own
    ``+TZ``/``-TZ`` suffix also keeps the legacy stripped-literal behavior (a *separately*
    reported offset is only applied when the base string is naive), which is what
    ``test_exiftool_used_for_raw`` requires.
    """
    base = _parse_exif_datetime(raw_value)
    if base is None:
        return None

    if subsec_value is not None:
        micros = _parse_subsec_micros(subsec_value)
        if micros is not None:
            base = base.replace(microsecond=micros)

    if offset_value is None:
        return base
    raw_text = _as_str(raw_value)
    if raw_text is not None and _has_inline_offset(raw_text):
        return base

    delta = _parse_offset_delta(offset_value)
    if delta is None:
        return base
    return base + delta


def _parse_subsec_composite(value: object) -> datetime | None:
    """Parse the exiftool ``SubSecDateTimeOriginal`` composite (base + fractional seconds).

    Any trailing offset in the composite is ignored (same literal-digits philosophy as the
    legacy inline-offset stripping) — this only ever refines ordering within a burst.
    """
    text = _as_str(value)
    if text is None:
        return None
    match = _SUBSEC_COMPOSITE_RE.match(text.strip())
    if not match:
        return None
    try:
        parsed = datetime.strptime(match.group("base"), _EXIF_DATETIME_FORMAT)
    except ValueError:
        return None
    frac = match.group("frac")
    if frac:
        parsed = parsed.replace(microsecond=int((frac + "000000")[:6]))
    return parsed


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
                    offset_value = exif.get(_EXIF_OFFSET_TAGS.get(tag, -1))
                    subsec_value = exif.get(_EXIF_SUBSEC_TAGS.get(tag, -1))
                    parsed = _refine_datetime(exif[tag], offset_value, subsec_value)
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
        result = _run_exiftool(
            [
                "-json",
                *(f"-{f}" for f in _EXIFTOOL_DATE_FIELDS),
                *(f"-{f}" for f in _EXIFTOOL_EXTRA_FIELDS),
                str(path),
            ],
            timeout=_EXIFTOOL_TIMEOUT,
        )
        if result.returncode != 0:
            return None
        payload = json.loads(result.stdout)
        if not payload:
            return None
        data = payload[0]

        subsec_composite = data.get("SubSecDateTimeOriginal")
        if subsec_composite:
            parsed_composite = _parse_subsec_composite(subsec_composite)
            if parsed_composite is not None:
                return parsed_composite

        for field in _EXIFTOOL_DATE_FIELDS:
            value = data.get(field)
            if value:
                offset_value = data.get(_EXIFTOOL_OFFSET_FIELDS.get(field, ""))
                subsec_value = data.get(_EXIFTOOL_SUBSEC_FIELDS.get(field, ""))
                parsed = _refine_datetime(value, offset_value, subsec_value)
                if parsed is not None:
                    return parsed
    except (subprocess.SubprocessError, json.JSONDecodeError, IndexError, KeyError) as exc:
        logger.warning("exiftool failed for %s: %s", path, exc)
    return None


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

    # 3. XMP sidecar (same basename), between exiftool and filesystem fallbacks.
    taken = get_xmp_sidecar_date(path)
    if taken is not None:
        return DateResult(taken=taken, source="xmp")

    # 4. Filesystem timestamp.
    taken = _filesystem_date(path)
    if taken is not None:
        return DateResult(taken=taken, source="filesystem")

    # 5. Absolute last resort.
    logger.warning("No date available for %s; using current time", path)
    return DateResult(taken=datetime.now(), source="now")
