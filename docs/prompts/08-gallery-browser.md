# Prompt 08 — Gallery browser (navigate the memories)

**Phase:** Navigation · **Depends on:** rewrite complete · **Coordinates with:**
prompt 06 (shared thumbnail cache)
**Recommended model:** Claude Sonnet

## Goal

The whole point of organizing is *looking at the photos again*. Add a Gallery view:
browse the library visually by year and month, scroll through thumbnails, preview a
photo full-window, and jump to it in the system file manager. This is a browser, not
an editor — read-only against the library, fast, and pleasant.

## Context you must respect

- GUI on the existing spine: `gui/views/gallery.py` in the shell nav; decoding and
  scanning in workers; no widget access off the UI thread.
- Thumbnail cache shared with prompt 06: one cache module (suggest
  `gui/thumbnails.py` or `core/thumbs.py`), disk cache at
  `<root>/.photorganizer/thumbs/` keyed by content hash when the index (prompt 01)
  knows it, else by (path, size, mtime). Whichever prompt lands first creates it; the
  second reuses it.
- The `YEAR/MM/` folder structure *is* the navigation model — no new database. Walk
  the organized tree; a `2023/07/` folder is the "July 2023" album.

## Requirements

### Navigation
- Left sidebar: tree of years → months (with per-month counts), built from the
  library's folder structure in a worker. An "All photos" root and a per-year node
  showing the year's total.
- Selecting a month shows its thumbnails in a virtualized grid
  (`QListView` in IconMode with a custom model — **not** one widget per photo).
  Thumbnails decode lazily for visible items ±1 screen, in priority order.
- Grid item: thumbnail + filename on hover/tooltip (taken date, size, dimensions).
  Adjustable thumbnail size (slider or Ctrl+wheel), persisted in QSettings.
- Sort within a month by taken date (default) or filename.
- A lightweight filter row: by `MediaKind` (photos / RAW / videos) and a filename
  contains-text box. (Face/content search is out of scope — plugin territory.)

### Preview
- Double-click / Enter opens an in-app preview overlay: full-size image scaled to
  fit, arrow keys navigate within the month, Esc closes. Show basic EXIF strip
  (date, camera model if cheap to read, dimensions, file size).
- RAW files preview via embedded JPEG; videos show a poster frame or icon and an
  **Open in system player** button — do not build video playback.
- "Show in file manager" and "Open in default app" actions (QDesktopServices) on
  both grid context-menu and preview.

### Performance targets (make them tests where feasible)
- A 2,000-photo month scrolls without stutter: decode work never on the UI thread,
  cache hits render immediately, cache misses show a neutral placeholder that fills
  in.
- Thumbnail disk cache bounded (Settings: max size, default ~1 GB) with LRU eviction;
  corrupt cache entries are re-generated, never crash.
- Switching months cancels pending decodes for the old month (use the existing
  cancellation pattern).

## Edge cases
- Files not matching the `YEAR/MM/` layout (loose files in root): reachable under an
  "Unorganized" node so nothing is invisible.
- Broken/corrupt images: placeholder + tooltip.
- Library path disappears (unplugged drive): view empties gracefully with a message.
- HEIC and formats Pillow can't decode natively: attempt via existing stack
  (pillow-heif if already a dependency; otherwise show placeholder — do not add heavy
  dependencies for this prompt without noting it in the PR).

## Done when
- Seeded library (multiple years/months, mixed image/RAW/video) browses correctly:
  tree counts match, grid virtualizes, preview navigates with keyboard.
- Thumbnail cache: second visit to a month does zero decoding (test via cache-module
  instrumentation); eviction respects the size bound.
- Filters and sort work; "Unorganized" node captures loose files.
- Offscreen-Qt tests for model/cache/filter logic (grid pixel behavior excluded);
  cache module unit-tested. `ruff` + `mypy` clean.
