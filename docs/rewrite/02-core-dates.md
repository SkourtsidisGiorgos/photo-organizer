# Prompt 02 — Core: taken-date resolution (`core/dates.py`)

**Phase:** Rewrite · **Depends on:** 01 · **Hand to:** one agent.

## Context

This module reproduces the **most important behavior in the whole app**: figuring out
*when a photo/video was taken*, which drives the `YEAR/MM/` folder layout. Port the logic
from the legacy `photo_organizer.py` methods `get_exif_date_pillow`,
`get_exif_date_exiftool`, and `get_file_date` — but clean, typed, logged (not `print`ed),
and tested.

## Goal

A single function `resolve_taken_date(path: Path) -> DateResult` that returns the best
available capture datetime plus *which source* it came from, using this exact precedence.

## Resolution order (preserve exactly)

1. **EXIF via Pillow** (only for raster image formats — `images` set from `models.py`).
   Read `_getexif()`, check tags in order:
   `36867` (DateTimeOriginal) → `36868` (DateTimeDigitized) → `306` (DateTime).
   Parse with format `"%Y:%m:%d %H:%M:%S"`. GIF has no EXIF → skip straight to next source.
2. **exiftool** (for RAW, video, and images where Pillow found nothing). Shell out to
   `exiftool -json -DateTimeOriginal -CreateDate -MediaCreateDate -TrackCreateDate <file>`.
   Prefer fields in that order. Strip any `+TZ` suffix before parsing
   (`date_str.split('+')[0]`), parse `"%Y:%m:%d %H:%M:%S"`. If `exiftool` is not installed,
   log a one-time helpful install hint (apt / brew / exiftool.org) and continue.
3. **Filesystem time** — `st_ctime` on Windows (`os.name == 'nt'`), else `st_mtime`.
4. **`datetime.now()`** as absolute last resort.

## Design constraints

- Return a small dataclass: `@dataclass DateResult: taken: datetime; source:
  Literal["exif","exiftool","filesystem","now"]`. Callers (the organizer) only need
  `.taken`, but `.source` is gold for logging/tests and a future "low-confidence date"
  warning.
- **Detect `exiftool` once** and cache availability (module-level), instead of running
  `exiftool -ver` per file like the legacy code did. If missing, never attempt step 2 again.
- All errors → `logger.warning(...)`, never `print`, never raise out of
  `resolve_taken_date` (it must always return a `DateResult`).
- No GUI/CLI imports. Pure, importable, side-effect-free except subprocess + filesystem.
- Make `exiftool` invocation testable: put the subprocess call behind a thin wrapper
  function you can monkeypatch.

## Performance note

`resolve_taken_date` runs once per file over potentially tens of thousands of files. Keep
it cheap: don't decode full images (Pillow EXIF read doesn't), batch nothing yet, but don't
re-probe exiftool availability per call.

## Done when

- `resolve_taken_date` returns correct dates for: a JPEG with EXIF, a JPEG without EXIF
  (→ filesystem), a GIF (→ filesystem/now), and a file with a mtime-only date.
- Unit tests cover each of the four sources and the exiftool-missing path (monkeypatched).
- `ruff` + `mypy` clean. No `print`. No PySide6/Typer imports.
