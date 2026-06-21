# Prompt 20 — Improvements (post-rewrite polish)

**Phase:** Improve · **Depends on:** rewrite (01–12) complete · **Hand to:** one agent per
section, or one agent for all (each is independent).

> These harden and smooth what already works. Pick any subset; each is self-contained and
> states its own done-criteria. None should regress the core `YEAR/MM/` behavior or the
> logging contract (no `print` in core; logs flow through the log bus).

## 20.1 — Configurable folder template
Currently the layout is hardcoded `YEAR/MM/`. Add a user-configurable template (e.g.
`{year}/{month:02d}`, optionally `{year}/{month_name}` or `{year}/{year}-{month}-{day}`).
Validate the template, default to today's `YEAR/MM/`, expose it in Settings + a CLI
`--template` option. **Done when** a user can switch to `{year}/{month_name}` and files land
in `2023/July/`, with tests for a few templates and invalid-template rejection.

## 20.2 — Robust date handling (timezones, sub-second, sidecar XMP)
Harden `core/dates`: handle EXIF `OffsetTimeOriginal` timezone tags, `.xmp` sidecars (read
`DateCreated`), and the GoPro/phone `SubSecDateTimeOriginal`. Add a "date confidence" notion
surfaced from `DateResult.source` so the Organize preview can flag files dated only by
filesystem/now. **Done when** tz-aware EXIF resolves to local correctly and the preview
table flags low-confidence dates; tested.

## 20.3 — Live Photo / sidecar pairing on organize
When organizing, keep related files together: a HEIC/JPG and its paired `.mov` (Live Photo),
or a RAW + its JPG, should be filed into the *same* month folder using the primary file's
date (so a JPG with no EXIF inherits its RAW sibling's date instead of falling back to
filesystem). **Done when** a `IMG_001.dng`/`IMG_001.jpg` pair always co-locate by the RAW's
date; tested.

## 20.4 — Resumable / restartable operations
Persist a small operation journal so a long organize/convert can resume after interruption
and a "retry failed files" actually re-runs only the failures from the last run. **Done
when** killing an organize mid-run and re-running skips already-moved files and retries only
failures; tested.

## 20.5 — Performance pass
Profile organize + dedupe on a large synthetic library (10k+ files). Parallelize the
date-resolution / scan phase where safe, batch `exiftool` calls (it accepts many files per
invocation — a big win vs one subprocess per file), and ensure progress reporting doesn't
bottleneck. **Done when** a documented benchmark shows a clear speedup vs the naive port,
with correctness tests unchanged.

## 20.6 — UX smoothness
Thumbnails in preview/scan tables (lazy-loaded, cached), drag-and-drop folders onto the
window, keyboard shortcuts, remembered window geometry, and a polished theme (light/dark
toggle). **Done when** the app feels responsive with thumbnails on a 1k-image folder and the
theme toggles cleanly.
