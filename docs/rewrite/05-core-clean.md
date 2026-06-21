# Prompt 05 — Core: blur / small-image / DNG+JPG cleaners (`core/clean.py`)

**Phase:** Rewrite · **Depends on:** 01 · **Hand to:** one agent.

## Context

Port three small legacy cleaners into one cohesive module. Read these first:
- `blur_detector.py` (`BlurryImageCleaner`) — Laplacian-variance sharpness score.
- `small_image_cleaner.py` (`SmallImageCleaner`) — removes images below a max dimension.
- `dng_jpg_cleaner.py` (`DNGJPGCleaner`) — removes a JPG when a same-basename RAW/DNG exists.

## Goal

A `core/clean.py` exposing three operations with a consistent shape: each has a *find* step
(pure, returns candidates) and an *apply* step (deletes, honoring dry-run), reporting via
`events.ProgressReporter` and `logging`.

## Behaviors to preserve

1. **Blur cleaner** — compute blur score via OpenCV Laplacian variance
   (`get_blur_score`). A `threshold` (legacy default 100.0): scores below threshold ⇒
   blurry. `find_blurry_images()` returns `(path, score, size)`; lower threshold = more
   aggressive. Skip files OpenCV can't read with a logged warning.
2. **Small-image cleaner** — read dimensions (Pillow), flag images whose largest side is
   below `max_dimension` (legacy default 400). `find_small_images()` returns
   `(path, size, (w, h))`.
3. **DNG+JPG pair cleaner** — for each base name, if a RAW/DNG sibling exists, the JPG is
   redundant. `find_pairs()` returns `(jpg_path, raw_path)`; apply deletes the JPG, keeps
   the RAW. Match the legacy base-name logic (case-insensitive extension handling).

## Design constraints

- Each operation: `find_*` is side-effect-free and testable; `clean_*`/`apply_*` performs
  deletion only when an explicit `delete=True` (default dry-run), logging each deletion.
- Shared structure (a small base or common helper) so the three don't duplicate the
  find/report/delete scaffolding — but keep them independently callable.
- No `print`, no GUI/CLI imports. Deletion is irreversible → never delete in dry-run, always
  log at INFO.

## Done when

- Blur: a synthetically-blurred fixture scores below threshold and is flagged; a sharp one
  isn't. Small: an under-`max_dimension` image is flagged, a large one isn't. DNG+JPG: a
  `foo.jpg`+`foo.dng` pair flags `foo.jpg`, a lone `bar.jpg` is untouched.
- Dry-run deletes nothing; `delete=True` removes exactly the flagged files.
- `ruff` + `mypy` clean.
