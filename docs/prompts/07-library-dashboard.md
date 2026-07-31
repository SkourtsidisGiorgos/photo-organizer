# Prompt 07 — Library dashboard & health report

**Phase:** Navigation · **Depends on:** prompt 01 (index provides cheap stats;
degrade gracefully without it)
**Recommended model:** Claude Sonnet

## Goal

Answer "what's in my library and is it healthy?" at a glance. A read-only view (plus a
CLI report) showing what the collection contains — counts and sizes by year/month and
by type — and its health: files with low-confidence dates, files outside the `YEAR/MM/`
structure, estimated duplicates, index/verify freshness. This generalizes the legacy
`print_statistics` and `compare_folders.sh` into something the owner opens monthly.

## Context you must respect

- Core: `core/stats.py` — pure computation returning typed report dataclasses; no
  Qt/Typer/`print`. Progress reporter for the scan; cancel-token aware.
- Prefer prompt 01's index when present (instant stats, no re-walk); fall back to a
  live scan via `core/scan.py` + `core/dates.py` when the library has no index, and
  say in the UI which source the numbers came from and how fresh the index is.
- Date-source confidence uses `models.DateSource` (`exif`/`exiftool` = confident,
  `filesystem`/`now` = low). If prompt 01's index doesn't store taken dates, extend
  its schema here (coordinate — don't fork a second database).

## Requirements

### Report content (one typed `LibraryReport`)
- **Inventory:** total files / bytes; breakdown by `MediaKind` (image/raw/video) and
  by suffix; per-year file counts and bytes with per-month drill-down; date range
  (oldest → newest taken date).
- **Structure health:** files *not* in their correct `YEAR/MM/` folder per current
  settings (the "needs re-organize" count); unsupported/foreign files present in the
  tree (ignoring `.photorganizer/`).
- **Date health:** counts per `DateSource`; list of low-confidence files (capped,
  with a total).
- **Storage health (index-dependent):** last index update, last verify, number of
  files never verified / not verified in N days, any recorded corruption; trash size
  and operation count (prompt 05, if present).
- **Duplicate estimate:** groups + reclaimable bytes from exact-hash grouping over the
  index (free when the index exists; skip with a note when it doesn't — never
  force a full hash just for the dashboard).

### GUI Dashboard view (`gui/views/dashboard.py`, first item in the shell nav)
- Library picker (defaults to the configured library) + Refresh (worker + progress).
- Layout: headline tiles (files, size, years spanned, health flags) above a
  year/month breakdown — a simple bar visualization per year (photos per year tells
  the story of the library; QPainter or a table with proportional bars is fine, no
  charting dependency).
- Health section with actionable rows: each problem links to the feature that fixes
  it ("312 files with filesystem-only dates → review in Organize",
  "duplicates: ~1.9 GB → open Duplicate review", "last verify 94 days ago → run
  Verify"). Buttons navigate to the relevant view where it exists.
- **Export report**: write the full report as Markdown (human) and JSON (machine) to
  a user-chosen path.

### CLI
```
photorganizer stats <root> [--json] [--output report.md]
```
Rich-formatted summary by default; `--json` prints the typed report serialized;
non-zero exit only on scan failure (health findings are information, not errors).

## Edge cases
- Empty library, library without index, index staler than the tree (mtime of newest
  file > last index update → show a "stats may be stale, refresh index" hint).
- Huge libraries: stats from index must return in seconds; live-scan fallback shows
  honest progress and stays cancellable.
- Months with zero files render as gaps, not errors; files dated in the future or
  before 1990 (bad EXIF) get flagged into date health rather than skewing the range
  silently.

## Done when
- Dashboard on a seeded synthetic library shows correct counts (test asserts the
  typed report, not pixels), flags planted problems (a no-EXIF file, a misplaced
  file, a duplicate pair), and the export files round-trip (JSON re-parses to equal
  values).
- With an index present, refresh completes without re-hashing; without one, live scan
  works and the UI labels the source.
- CLI `--json` output is stable/documented; Markdown export is readable.
- Health action buttons navigate to existing views.
- `ruff` + `mypy` clean; offscreen-Qt tests for the view, unit tests for `core/stats`.
