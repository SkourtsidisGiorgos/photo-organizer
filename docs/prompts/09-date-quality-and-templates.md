# Prompt 09 — Better organization: folder templates, date confidence, sidecar pairing

**Phase:** Organization · **Depends on:** rewrite complete
**Recommended model:** Claude Sonnet

Three related upgrades to the organizer. They ship together because they all touch
`core/dates.py` / `core/organizer.py` and their previews. (Supersedes sketches
20.1–20.3 in `docs/rewrite/20-improvements.md`.)

## Context you must respect

- The `YEAR/MM/` default and the date-resolution order (EXIF → exiftool → filesystem
  → now) are the app's crown jewels — every change here must keep the default
  behavior byte-for-byte identical, proven by the existing tests continuing to pass
  unmodified.
- Core stays frontend-agnostic; plan/execute split; `PlannedMove` carries what the
  previews render.

## 9.1 — Configurable folder template

- Add a validated template setting controlling the destination layout. Named fields
  from the resolved taken date: `{year}`, `{month}` (zero-padded), `{month_name}`,
  `{day}`, plus `{kind}` (image/raw/video) for users who split RAW from JPG.
  Default template: `{year}/{month}` — exactly today's behavior.
- Validate at parse time: unknown fields, empty segments, path traversal (`..`),
  separators inside fields → clear error before any planning. Templates resolve to
  *relative* multi-segment paths (`/` in the template = folder boundary).
- Surface: Settings view (with a live example rendered from a sample date), CLI
  `--template` on `organize`, and persistence in the app settings so CLI/GUI agree
  (document where settings live).
- The organize preview table shows the resolved destination per file (it already
  shows destinations — they just follow the template now).

## 9.2 — Date confidence, timezones, and sidecars

- Harden `core/dates.py`:
  - Respect EXIF `OffsetTimeOriginal` (and siblings) so tz-annotated timestamps
    resolve to the correct local wall-clock date — a photo at 23:30 UTC+9 must not
    land in the wrong month.
  - Use `SubSecDateTimeOriginal` when present (GoPro/phone burst ordering).
  - Read `.xmp` sidecars (same basename) as a date source between exiftool and
    filesystem fallbacks (`photoshop:DateCreated` / `xmp:CreateDate`).
  - Extend `models.DateSource` accordingly (e.g. add `"xmp"`) — update every consumer
    (`PlannedMove`, previews, stats) and note that low-confidence remains exactly
    {`filesystem`, `now`}.
- **Surface confidence everywhere dates drive decisions:** the Organize preview
  table gets a visible flag/color on low-confidence rows and a "review these first"
  filter; the CLI dry-run output counts them ("14 files will be dated from
  filesystem time — verify before executing").

## 9.3 — Keep related files together (RAW+JPG, Live Photos, sidecars)

- During organize planning, detect companion groups by basename within the same
  source folder: RAW + JPG (`IMG_001.dng` + `IMG_001.jpg`), HEIC/JPG + `.mov` (Live
  Photo), and any `.xmp`/`.aae` sidecars of a file being moved.
- The group's **primary** (RAW beats JPG; image beats its Live-Photo `.mov`) resolves
  the date; every member files into the *same* destination folder using it. A JPG
  with stripped EXIF inherits its RAW sibling's confident date instead of falling to
  filesystem time.
- Sidecars (`.xmp`, `.aae`) move with their owner even though they're not in
  `SUPPORTED` — they are the only non-media files organize may touch, and only as
  companions, never independently.
- `PlannedMove` (or a wrapper) records group membership so previews can show grouped
  rows ("+ 2 companions") and `DuplicatePolicy.RENAME` renames the whole group
  consistently (`IMG_001_1.dng` + `IMG_001_1.jpg`, never split).
- Pairing is on by default with a setting/CLI flag to disable
  (`--no-pair-companions`).

## Edge cases (all three)
- Template producing colliding destinations for distinct files → existing
  `DuplicatePolicy` machinery applies unchanged.
- Ambiguous companions (`IMG_001.jpg` + `IMG_001.dng` + `IMG_001 (1).jpg`): only
  exact-basename matches pair; near-misses stay independent.
- XMP sidecar with a date that contradicts EXIF: EXIF (higher-priority source) wins;
  the xmp value is used only when reached in the fallback chain.
- Naive (no-offset) EXIF timestamps behave exactly as today — no tz guessing.

## Done when
- Default-config organize output is unchanged (existing tests pass untouched).
- `{year}/{month_name}` files a 2023-07 photo into `2023/July/`; invalid templates
  are rejected with actionable messages; template round-trips through Settings and
  `--template`.
- A tz-offset EXIF fixture lands in the correct local month; an `.xmp`-only-date file
  uses it and reports the new source; low-confidence rows are flagged in preview and
  counted in CLI dry-run.
- A `dng+jpg` pair (JPG without EXIF) co-locates by the RAW's date, renames as a
  unit under collision, and its `.xmp` travels along. Live-Photo pair co-locates.
- New tests for every bullet above; `ruff` + `mypy` clean.
