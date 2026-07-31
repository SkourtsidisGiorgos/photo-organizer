# Prompt 16 — Rediscovery ("on this day") & share-safe export

**Phase:** Navigation / QoL · **Depends on:** 08 (gallery) · Better with 15 (events)
and 13 (similar-culling) but requires neither.
**Recommended model:** Claude Sonnet

Two small features that pay off the whole project: the library exists so the memories
get *seen again* and *shared*. Both are light; they ship together.

## 16.1 — Rediscovery

### Goal
Resurface forgotten memories without the owner going looking: "on this day, N years
ago" and a serendipity "rewind" — the digital equivalent of finding an old photo box.

### Requirements
- **On this day**: a gallery sidebar entry / dashboard card showing photos taken on
  today's calendar date across all years, grouped by year descending ("8 years ago —
  12 photos"). Empty days fall back to "this week across the years".
- **Rewind**: one click picks a random past event (prompt 15) or, without events, a
  random non-empty month, and opens it in the gallery grid with a header saying what
  and when it is.
- Data comes from the existing index/taken dates — no new stores; computed on view
  open in a worker (must be instant from the index, prompt 01).
- Quality filter: when prompt 13 exists, prefer keepers/favorites over culled-group
  members; when 15 exists, favor curated events. Degrade silently without them.
- Optional (Settings, off by default): on app start, if today has memories, show an
  unobtrusive "You have memories from 3 years today" toast in the shell status area
  — a nudge, never a popup dialog.

### Done when
Fixtures spanning multiple years show correct on-this-day groups (including the
empty-day fallback), rewind lands on a random real month/event, toggle works, and
view logic is offscreen-Qt tested.

## 16.2 — Share-safe export

### Goal
Photos leave the library constantly — sent to family, posted, put on a USB stick for
grandma's TV. Today that means copying originals: huge HEIC/RAW files with full GPS
history embedded. One **Export…** action anywhere photos are selected: resize,
convert to universally-readable JPEG, and **strip location metadata by default**.

### Requirements
- Core in `core/export.py`: plan/execute, reporter, cancel token. Input: any file
  selection; output: a target folder (or zip).
- Presets (Settings-editable): *Full quality* (original bytes, metadata policy still
  applies), *Share* (long edge 2048 px, JPEG q85), *TV/USB* (1920 px, sRGB, JPEG).
  RAW inputs export from their embedded/rendered JPEG via the existing convert
  pipeline (`core/convert.py` — reuse, don't duplicate); videos copy as-is (no
  transcoding — out of scope, note it).
- Metadata policy per export: **strip GPS (default)** / strip all except date /
  keep everything. Stripping via exiftool on the *exported copy* — originals are
  never touched (test asserts source bytes unchanged).
- Filename scheme for exports: `YYYY-MM-DD_originalname.jpg` (date-prefixed so
  exports sort chronologically anywhere), collision-suffixed.
- GUI: context-menu "Export…" on gallery grid selections, album/event headers
  (prompt 15), and the preview overlay; dialog = preset + metadata policy + target;
  worker progress; "open target folder" on completion.
- CLI: `photorganizer export <root> --from 2023-07 --preset share <target>`
  (month/event selection; `--strip gps|all|none`).

### Edge cases
- Mixed selection (RAW+JPG companion pairs): export one rendition per logical photo
  (prefer the JPG/rendered RAW), not both — unless *Full quality*.
- Orientation: EXIF rotation baked into resized pixels (stripped files must not
  display sideways).
- Color: convert to sRGB for share presets (wide-gamut originals look washed out
  otherwise). ICC-untagged files pass through unchanged.
- Duplicate filenames from different months in one export → collision suffix.

### Done when
A mixed selection (HEIC-like JPEG, RAW+JPG pair, video, GPS-tagged photo) exports
per preset: sizes correct, GPS absent (exiftool-verified in test), dates preserved,
originals byte-identical, videos copied, pairs deduplicated to one rendition;
CLI and GUI flows both work; `ruff` + `mypy` clean.
