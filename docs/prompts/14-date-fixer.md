# Prompt 14 — Bulk date fixer (repair wrong capture dates)

**Phase:** Organization · **Depends on:** rewrite complete; pairs naturally with 09
(date confidence surfacing produces the worklist this tool fixes)
**Recommended model:** Claude Sonnet

## Goal

Everything in this app keys off the taken date — one camera with a wrong clock, a
reset GoPro stuck in 2015, or scanned/WhatsApp images with no EXIF at all puts whole
trips in the wrong `YEAR/MM/` folder *forever*. Give the owner tools to repair dates
in bulk, safely: shift a batch by a fixed offset (clock skew), set dates from
filename patterns, or assign a date/range manually — writing proper EXIF so the fix
is permanent and portable, then re-filing the photos into their correct folders.

## Context you must respect

- Core in `core/datefix.py`: plan/execute split (a plan lists per-file old date →
  new date → new destination), `ProgressReporter`, cancel token, no `print`.
- This is the **only** feature allowed to modify original files' metadata — treat it
  accordingly: EXIF writes via `exiftool` (already a dependency; it is the reliable
  writer across JPG/HEIC/RAW/video), always with exiftool's safe-write behavior, and
  an explicit opt-out `--no-backup` only after prompt 05's trash keeps pre-change
  copies (default: original file copy goes to trash manifest first — a metadata
  write that corrupts a RAW must be recoverable).
- Reuse `core/dates.py` for reading, prompt 09's `DateSource` confidence to build
  candidate lists, and `core/organizer.py` to re-file after fixing (one combined
  plan: fix dates → move to correct folder).
- Companion groups (09.3): fixing the primary fixes the whole group (RAW+JPG+XMP
  shift together, always).

## Requirements

### Fix strategies (each produces the same typed plan)
1. **Offset shift** — "this camera was 1 year, 3 days, 2 hours behind": user picks
   files (folder, camera model filter, or date range) + a signed offset; preview
   shows old → new per file. The killer workflow: owner spots one photo whose true
   time they know, enters the true time, offset computed automatically.
2. **From filename** — parse `IMG-20230715-WA0003.jpg`, `2023-07-15 12.30.00.jpg`,
   `Screenshot_20230715-123000.png` style names. Ship the common patterns
   (WhatsApp, Screenshot, PXL_, IMG_, timestamped exports) + allow a custom strptime
   pattern. Only offered for files where the parsed date differs from the current
   resolved date.
3. **Manual assign** — set an exact datetime, or distribute a selection evenly
   across a date range ("these 40 scanned slides are from summer 1998"): sequential
   times preserve filename order for stable sorting.

### Writing
- Write `DateTimeOriginal` (+ `CreateDate`, offset tags when tz known) via exiftool
  batched invocations (or `-stay_open` if prompt 10 landed). Videos get the
  QuickTime date tags. Files exiftool cannot write (rare/odd formats): record as
  "sidecar-only" — write an `.xmp` sidecar with the date (readable by 09.2's chain)
  instead of failing the batch.
- After metadata writes succeed, the same plan's move-phase re-files changed photos
  via the organizer (respecting the template, companions, collision policy).
  Re-filing is optional (`--no-refile`) but on by default — a fixed date that leaves
  the file in the wrong folder is half a fix.

### Frontends
- CLI: `photorganizer datefix shift|from-filename|set <root> [selection options]`
  — dry-run default, table of old → new → new-path, `--execute`.
- GUI: a Date-fix panel reachable from the Organize view's low-confidence filter and
  the dashboard's date-health row ("312 suspect dates → Fix…"). Flow: selection →
  strategy → preview table (old date, new date, old folder → new folder, confidence)
  → execute with progress. Reuse the organize preview table components.

## Edge cases
- Mixed selection where some files already have correct dates: strategies only touch
  files where new ≠ old; preview marks no-ops.
- DST/timezone during offset shift: shift wall-clock time exactly as entered — no
  silent tz math (document this).
- Read-only files / permission errors: per-file failure, batch continues.
- A file whose EXIF write succeeds but move fails (disk full): plan state records
  it; re-run completes the move without re-writing EXIF (idempotent by comparing
  current EXIF to target).
- Undo: trash copies restore original bytes (metadata included) *and* the move-phase
  reverses — one undo returns both.

## Done when
- Offset shift on a synthetic "wrong clock" batch: EXIF updated (verified by
  re-reading through `core/dates.py`), files re-filed into correct `YEAR/MM/`,
  companions moved together, undo restores bytes + locations exactly.
- WhatsApp-style filenames parse and fix; custom pattern works; non-matching files
  are excluded from the plan, not corrupted.
- Even-distribution assigns monotonically increasing times following filename order.
- A simulated exiftool-unwritable file gets an `.xmp` sidecar and the chain from
  09.2 resolves its date.
- Dry-run everywhere by default; `ruff` + `mypy` clean; every strategy + edge case
  above has a test.
