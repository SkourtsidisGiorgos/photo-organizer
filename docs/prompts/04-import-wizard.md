# Prompt 04 — Import wizard (aggregate from phone / camera / SD card)

**Phase:** Aggregation · **Depends on:** prompt 01 (checksum index; used for
already-in-library detection)
**Recommended model:** Claude Sonnet

## Goal

The library grows by pulling photos and videos from many sources — phone transfers,
camera SD cards, WhatsApp/download folders. Today that means manually running Organize
per source and trusting dedupe later. Build a first-class **Import** flow: point at a
source, see what is genuinely *new* (not already in the library, byte-wise), and copy
those files into the `YEAR/MM/` structure — **without ever modifying or deleting the
source**. One guided step from SD card to organized library.

## Context you must respect

- Core logic in `core/` (suggest `core/importer.py`), frontend-agnostic, plan/execute
  split, `ProgressReporter` progress, cancel-token aware, no `print`.
- Reuse, don't reimplement: `core/scan.py` for discovery, `core/dates.py` for
  taken-date resolution, `core/organizer.py`'s planning/collision machinery for
  destination paths (extend it if needed rather than duplicating the `YEAR/MM/` +
  `DuplicatePolicy` logic), prompt 01's index for "is this content already in the
  library?".
- Sources are often slow, removable, and FAT-formatted (SD cards): expect coarse
  mtimes, no permissions, possible disconnection mid-copy.

## Requirements

### Planning (`plan_import(source, library)`)
- Scan the source for supported media (`models.SUPPORTED`).
- Classify each file:
  - **new** — checksum not present in the library index → will import.
  - **already imported** — checksum exists in the library (any path) → skip, listed
    for transparency. This is the killer feature: re-importing the same SD card twice,
    or a phone folder that still holds last year's photos, imports nothing twice.
  - **duplicate within source** — same content appears multiple times on the source →
    import one, skip the rest.
- Hashing the source is unavoidable for this guarantee; report progress honestly
  (it's the slow phase). Offer a documented fast mode (size + name heuristic) only if
  you also make clear it weakens the guarantee — exact mode is the default.
- For each **new** file, resolve the taken date (`core/dates.py`) and compute the
  destination via the organizer's rules (including `DuplicatePolicy` for name
  collisions with *different* content).
- The plan is a typed list: source path, destination path, taken date + `DateSource`,
  classification, size — enough for the GUI preview table.

### Execution
- **Copy, never move.** The source is untouched — the owner wipes the SD card
  manually only after seeing the import succeeded. (A `delete_source_after_verify`
  option may exist in core for the future but must not be exposed in the UI yet.)
- Copy with the same safety ordering as sync (prompt 02): temp name → re-hash → verify
  against the source hash → atomic rename. A copy that fails verification (flaky card
  reader) is retried once, then recorded as failed.
- Update the library index with each landed file (so an immediately-following import
  or sync doesn't re-hash).
- Result: `OperationResult`-style summary — imported, skipped-already-present,
  skipped-in-source-duplicates, failed (+ paths).

### CLI
```
photorganizer import <source> <library> [--execute] [--duplicates skip|rename|replace]
```
Dry-run by default: prints the classification summary and destination preview.

### GUI Import view (`gui/views/import_.py`, registered in the shell)
- Source picker + library picker (defaults to the configured library from Settings;
  remember recent sources).
- **Scan** → worker → preview table: thumbnail-less rows are fine (prompt 08 owns
  thumbnails) — show filename, taken date + a low-confidence flag when `DateSource`
  is `filesystem`/`now`, destination folder, and status (new / already in library /
  duplicate in source). Summary line: "184 new (2.1 GB) · 312 already in library ·
  3 duplicates on card".
- **Import** button executes with live progress + bytes/sec, cancellable; completion
  state reports the summary and any failures loudly, and explicitly says
  "Source not modified — safe to format after checking the result."

## Edge cases
- Source disconnects mid-copy: per-file failure, no partial files in the library
  (temp-name ordering guarantees this), plan re-runnable.
- Source contains the library itself or overlaps it (user picks wrong folder): detect
  path overlap and refuse with a clear message.
- Files with identical content but different names on source vs library → correctly
  "already imported".
- Same name, different content, same target month → organizer's `DuplicatePolicy`
  applies (default `rename`); test it.
- Zero supported files → friendly empty state, not an error.

## Done when
- Importing a synthetic SD card into a seeded library: new files land in correct
  `YEAR/MM/`, previously-imported content is skipped by checksum even under different
  filenames, in-source duplicates import once, and the source tree is bit-identical
  before/after (test hashes it).
- Running the same import twice → second run imports 0 files.
- CLI dry-run/execute + GUI flow both work; failures (simulated unreadable source
  file) are reported per-file without aborting the run.
- Tests cover all classifications, verify-after-copy, source-untouched guarantee,
  overlap refusal, and rename-collision handling. `ruff` + `mypy` clean.
