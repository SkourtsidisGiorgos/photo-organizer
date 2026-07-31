# Prompt 13 — Similar & burst photo culling (near-duplicates)

**Phase:** Safe handling / space · **Depends on:** 05 (trash), 06 (review UI
patterns + thumbnail cache) · Strongly recommended before 12 (don't pay to back up
9 copies of the same wave).
**Recommended model:** Claude Sonnet

## Goal

Exact dedupe only catches byte-identical files. The real clutter is *near*-duplicates:
burst sequences, the same scene shot five times, a photo and its re-saved/re-encoded
copy. Detect visually-similar groups with perceptual hashing, suggest the best shot
per group, and let the owner review-and-cull with the same safe, keyboard-driven flow
as exact duplicates. Typical libraries reclaim 20–40% space and — more importantly —
become nicer to browse.

## Context you must respect

- Core detection in `core/similar.py`: frontend-agnostic, plan/execute,
  `ProgressReporter`, cancel token, no `print`.
- Deletions exclusively through prompt 05's trash. Review UI reuses prompt 06's
  side-by-side group pattern and the shared thumbnail cache — factor common review
  widgets out rather than copy-pasting the view.
- This is advisory tooling over irreplaceable memories: **never auto-delete**; the
  suggestion engine ranks, the human decides (bulk-accept exists but is explicit).

## Requirements

### Detection
- Perceptual hash per image (pHash/dHash via a maintained library, e.g.
  `imagehash`, or an equivalent implementation — decide and justify). Compute from
  thumbnails/embedded previews where possible; store alongside prompt 01's index
  (extend schema; don't create a parallel store) so re-runs are incremental.
- Grouping: hamming-distance threshold, user-tunable as a Strict / Normal / Loose
  preset (document the underlying distances). Group across folders but give
  **burst detection** a boost: same folder + taken within a few seconds + adjacent
  filenames → grouped even at slightly larger distance.
- Videos: out of scope for similarity (skip with a log line). RAW+JPG *companion*
  pairs (prompt 09.3) are one logical photo — never present them as "similar
  duplicates" of each other.

### Best-shot suggestion (rank within group)
- Rank by cheap, explainable signals: sharpness (reuse the blur-detection metric
  from `core/clean.py`), resolution, file size, EXIF completeness. Display *why*
  ("sharpest + highest resolution") — the owner must be able to trust or override
  the suggestion at a glance.

### Review flow
- Extend the duplicates review surface (prompt 06) with a Similar mode: same group
  list / side-by-side detail / keeper picking / keyboard navigation, plus the
  similarity preset control and per-group distance shown ("3 shots within
  distance 4"). Filmstrip layout works better than a grid for bursts of 5–10 —
  adapt the detail panel.
- Big-library flow: sort groups by reclaimable bytes descending ("worst offenders
  first"), support reviewing in sessions — decisions persist (in the
  `.photorganizer/` store) so closing the app mid-review loses nothing, and
  already-reviewed groups don't resurface next scan (unless membership changed).
- CLI: `photorganizer similar scan <root>` (report: groups, reclaimable bytes,
  top offenders) — review itself is GUI-only; the CLI prints "open the app to
  review". No `--delete-all` footgun.

## Edge cases
- Edited exports (crop/filter of an original): they *will* group — this is a
  feature (owner sees original + edit together) but the suggestion must never
  prefer the smaller re-encode blindly; EXIF completeness signal protects the
  original. Test this case.
- Panoramas/screenshots with uniform areas cause pHash collisions: unrelated-photo
  false positives must be dismissible ("not similar" → persisted, never re-grouped).
- Huge groups (100 time-lapse frames): cap detail rendering, paginate the filmstrip.
- Grayscale/rotated variants: normalize orientation via EXIF before hashing.

## Done when
- Synthetic fixtures (generated bursts: same base image with noise/exposure shifts;
  plus true negatives) group correctly at Normal preset with zero false positives
  in the negative set.
- Suggestion picks the sharpest/highest-res member on planted fixtures and shows
  its reasoning string.
- Review → cull round-trip: trash receives exactly the non-keepers, undo restores,
  decisions survive app restart, dismissed groups stay dismissed on re-scan.
- Incremental re-scan after adding 10 photos hashes only those 10.
- RAW+JPG companions never appear as a similar-pair. `ruff` + `mypy` clean; core
  logic and persistence fully unit-tested, view logic offscreen-Qt tested.
