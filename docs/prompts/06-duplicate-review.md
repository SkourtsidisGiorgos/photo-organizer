# Prompt 06 — Visual duplicate review

**Phase:** Safe handling · **Depends on:** prompt 05 (deletions go through trash)
**Recommended model:** Claude Sonnet

## Goal

Dedupe currently applies an automatic keep-rule to each duplicate group. That's fine
for exact byte duplicates, but the owner should be able to **see** what's about to be
deleted and override the keeper — thumbnails side by side, with the metadata that
matters (path, size, dimensions, taken date), before anything moves to trash. Trust
through visibility.

## Context you must respect

- `core/dedupe.py` already finds duplicate groups; extend its API if needed so a
  frontend can get *groups with metadata* without executing anything (plan/execute
  split already exists — reuse it).
- GUI on the existing spine: view in `gui/views/` (either a new Duplicates view in the
  shell or a review stage inside the Clean/Dedupe flow — pick what fits
  `gui/app.py`'s navigation best and say why in the PR).
- Workers for anything slow (scanning, hashing, thumbnail decoding); no widget access
  off the UI thread; logs via the log bus.
- Deletions must call prompt 05's trash API — this view never unlinks.

## Requirements

### Data
- For each duplicate group: every member's path, size, dimensions, taken date
  (+ `DateSource`), and a decoded thumbnail. RAW thumbnails: use the embedded preview
  (rawpy/exiftool) rather than a full RAW decode; videos: first-frame or an icon
  placeholder — don't block the feature on video thumbnailing.
- Thumbnails decode lazily in a worker and cache to
  `<root>/.photorganizer/thumbs/` keyed by content hash (this cache is shared with
  prompt 08's gallery — coordinate on the location/keying so whichever lands second
  reuses the first's cache module).

### Review UI
- Group list (left or top): "Group 3 of 41 — 4 copies, 3 will be deleted, saves
  24.6 MB", with overall totals.
- Group detail: members side by side — thumbnail, filename, folder, size, dimensions,
  taken date. The auto-keep-rule's choice is pre-selected as **keeper**; one click on
  any other member re-picks the keeper; a per-member checkbox allows keeping more
  than one.
- Bulk controls: "Accept all suggestions", "Keep newest / oldest / largest
  everywhere", per-group reset. Keyboard navigation (arrows between groups,
  space/enter to pick keeper) — reviewing hundreds of groups must not require the
  mouse.
- The **Delete duplicates** action shows the final tally ("delete 118 files, 1.9 GB →
  trash"), executes through trash, and finishes with the Undo affordance from
  prompt 05.
- Open-in-system-viewer on double-click (QDesktopServices) for pixel-peeping.

### CLI parity (small)
- `photorganizer dedupe` gains `--interactive`: for each group, print members with
  index numbers and prompt for the keeper (default = suggestion, enter accepts).
  Non-TTY runs fall back to the existing automatic behavior with a warning.

## Edge cases
- Groups where members have different dimensions or dates despite identical bytes
  (EXIF-stripped copies): display handles missing metadata gracefully.
- Unreadable/corrupt thumbnail decode: placeholder + tooltip, never a crash.
- 1000+ groups: group list virtualized/model-based; thumbnails only decoded for
  visible rows.
- User deselects *every* member of a group: that's "keep all" — the group is skipped,
  clearly indicated.

## Done when
- A seeded library with known duplicate groups renders correctly with thumbnails;
  overriding a keeper changes the plan; executing trashes exactly the non-keepers and
  Undo restores them (end-to-end test through the trash manifest).
- Keyboard-only review of several groups works.
- Thumbnail cache persists across app restarts and is keyed by content hash.
- CLI `--interactive` honors the chosen keeper (tested with scripted stdin).
- `ruff` + `mypy` clean; offscreen-Qt tests for view logic, following the existing
  `tests/test_gui_*.py` patterns.
