# Prompt 15 — Events & virtual albums

**Phase:** Navigation · **Depends on:** 08 (gallery browser hosts the UI) ·
Optional enhancer: GPS clustering if EXIF has coordinates
**Recommended model:** Claude Sonnet

## Goal

`YEAR/MM/` answers *when*; it doesn't answer *what*. "July 2019" is a folder;
"Naxos trip", "Maria's wedding" are memories. Auto-detect **events** — clusters of
photos taken close together in time (and, when GPS exists, place) — let the owner
name them, and add hand-picked **virtual albums** ("best of 2023"). All of it as
metadata: **no file ever moves** — the folder structure stays the single physical
truth and stays sync-friendly.

## Context you must respect

- Detection in `core/events.py` (pure, testable); persistence in the library's
  `.photorganizer/` store (extend prompt 01's SQLite — one database per library).
  Members referenced by **content hash first, path second**, so re-organizing or
  syncing to the other drive doesn't orphan album entries; the store travels with
  the library and merges trivially (sync copies it? No — `.photorganizer/` is
  excluded from sync (02). Add an explicit export/import so albums can be carried
  to the backup drive: a portable `albums.json` the owner can copy or that sync
  optionally carries — decide, justify, document).
- UI lives inside the gallery view (prompt 08): events/albums appear in the same
  sidebar under the year/month tree. Reuse its grid, preview, and thumbnail cache.

## Requirements

### Event detection
- Cluster by time gaps: photos sorted by taken date; a gap larger than a threshold
  (default ~6 h, tunable) starts a new event; single-photo "events" fold into a
  catch-all. Multi-day events (a trip) stay one event as long as no full-gap day —
  tune with fixtures for: a wedding evening, a two-week trip, a random-shots month.
- GPS refinement when EXIF has coordinates: a large time gap with no location
  change may merge (hotel overnight during a trip); a location jump splits.
  GPS is enhancement only — everything works without it.
- Auto-naming: date-span based ("14–28 Jul 2019"); reverse geocoding is **out of
  scope** (offline library ⇒ no network calls from core; note it as a plugin idea).
- Detection is a suggestion pass: newly detected events appear as *unnamed*;
  renaming or manual boundary edits (merge two events, split at a photo) mark them
  user-curated and re-detection never overrides curated events.

### Virtual albums
- Manual, arbitrary membership: create/rename/delete albums; add photos from any
  gallery grid via context menu / keyboard shortcut; one photo may live in many
  albums. An album has a cover photo (pick or first).
- Favorites: a built-in special album with a one-key shortcut (star) in grid and
  preview — the cheapest, most-used curation there is.

### Browsing
- Sidebar sections: Years (existing) / **Events** (chronological, grouped by year) /
  **Albums** (incl. Favorites). Selecting one fills the same virtualized grid;
  event view shows the date span and count in the header.
- Search box (prompt 08's filter row) also matches event/album names — typing
  "naxos" jumps to the memory.

### CLI (thin)
- `photorganizer events detect <root>` (report new suggestions),
  `photorganizer albums list <root>`. Curation is GUI work.

## Edge cases
- Photos with low-confidence dates (09.2): included but flagged in event view;
  files dated `now` excluded from detection (they'd all cluster into "today").
- Deleted/re-filed photos: hash-based membership survives moves; a hash gone from
  the library shows as a ghost count and is pruned on the next detect pass.
- Two libraries (main + backup drive) each with a store: export/import must not
  duplicate events on repeated import (stable event ids from content).
- Thousands of events: sidebar section virtualizes/paginates by year.

## Done when
- Fixture timelines (wedding day, two-week trip with daily photos, sparse month)
  cluster into the expected events at default threshold; GPS fixture merges the
  overnight gap; threshold change re-clusters uncurated events only.
- Rename an event, re-run detection → name and boundaries survive.
- Album round-trip: create, add from grid, star favorites, restart app → intact;
  re-organize the library (files move folders) → membership intact via hashes.
- Export/import carries albums+events to a second library copy without duplication.
- Offscreen-Qt tests for sidebar/model logic; unit tests for clustering (the
  fixtures above) and persistence. `ruff` + `mypy` clean.
