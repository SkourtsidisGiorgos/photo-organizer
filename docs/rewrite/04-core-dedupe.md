# Prompt 04 — Core: duplicate detection & removal (`core/dedupe.py`)

**Phase:** Rewrite · **Depends on:** 01 · **Hand to:** one agent.

## Context

The legacy repo has **two near-identical** duplicate cleaners:
`remove_duplicates.py` (`DuplicateCleaner`) and `remove_duplicates_fast.py`
(`BlazeSpeedDuplicateCleaner`). They share ~90% of code: chunked parallel scan, base-name +
sequence parsing, `calculate_duplicate_confidence`, `_are_sequential_files`, `nano_hash`
(partial-content hash), `metadata_based_grouping`, `process_with_confidence`,
`clean_duplicates`. The "fast" one additionally has `remove_hard_links_safely`. **Merge
them into one** clean module. Read both legacy files first and reconcile the differences.

## Goal

A single `Dedupe` engine (or functions) that finds duplicate media within a directory and
removes the redundant copies, keeping one canonical file per group, with a confidence
threshold and a strict dry-run default.

## Behavior to preserve / reconcile

- **Scan** the directory (optionally parallel with a worker pool) collecting file info
  (path, size, partial hash). Honor a `min_size` floor (legacy default 1024 bytes).
- **Grouping** by metadata then content: group candidates by size, then disambiguate with
  `nano_hash` (a fast partial/sampled hash — port it, don't full-hash huge files).
- **Confidence scoring** (`calculate_duplicate_confidence`) and a `confidence` threshold
  (legacy default 0.95) below which a group is *not* auto-deleted. Preserve the
  sequential-filename heuristic (`_are_sequential_files`) that avoids treating burst shots
  `IMG_001/IMG_002` as duplicates.
- **Keep-which policy:** keep the oldest / canonical file, delete the rest (match legacy:
  "keeps the oldest file and removes newer duplicates"). Make the keep rule explicit and
  documented.
- **Hard-link safety:** port `remove_hard_links_safely` — never count two paths that are the
  same inode (hard links) as deletable duplicates.
- **`max_verify`** cap (legacy default 1000) limiting how many groups get full content
  verification, for speed on huge libraries.
- **Dry-run by default**; deletion only when explicitly enabled (legacy `--delete`).

## Constraints

- One module, no duplicated logic. No `print` — use `logging` + `events.ProgressReporter`.
- Deletion is irreversible: require an explicit non-default flag to actually delete, log
  every deletion at INFO, and never delete in dry-run.
- No GUI/CLI imports.
- Parallelism must be optional and bounded (`max_workers`), defaulting sensibly to CPU count.

## Done when

- On a fixture tree with: exact duplicates, a hard-linked pair, a burst sequence (must NOT
  be deleted), and unique files — dry-run reports the right groups and `--delete` removes
  only the redundant copies, keeping one per group.
- Confidence threshold behavior tested (low-confidence group is reported, not deleted).
- Single module replaces both legacy files. `ruff` + `mypy` clean.
