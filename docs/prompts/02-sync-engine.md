# Prompt 02 — Drive sync engine (core)

**Phase:** Storage safety · **Depends on:** prompt 01 (checksum index) ·
**Blocks:** 03 (sync CLI/GUI)
**Recommended model:** Claude Opus

## Goal

The owner keeps **two (or more) copies of the photo library on different hard drives**
and needs certainty that they are **identical and nothing is missing** — plus a safe way
to make them identical when they drift. Build the core engine: compare two library
roots by **content** (checksums, not names/dates alone), produce a typed diff, plan the
copies/updates needed to reconcile them, execute with verification, and prove
byte-level equality afterwards. This is backup tooling for irreplaceable memories:
correctness and never-lose-a-byte ordering beat speed everywhere they conflict.

## Context you must respect

- Add `core/sync.py`. Frontend-agnostic (no Qt/Typer/`print`); progress via
  `events.ProgressReporter`; cancellation via polled `is_cancelled()` token; logging
  via `logging` + `events.log_and_report`.
- Reuse prompt 01's index for hashes. Sync must `update()` (or demand fresh) indexes on
  both sides before comparing — comparing stale indexes silently lies.
- Follow the project's **plan/execute split** (`models.PlannedMove` is the pattern):
  `compare()` and `plan()` are pure; `execute(plan)` is the only thing that writes.
- Drives may be on different filesystems (ext4 vs NTFS/exFAT is the realistic case):
  mtime precision differs, permissions may not survive. Rely on **size + checksum** for
  equality, never mtime equality across drives.

## Requirements

### Comparison
`compare(root_a, root_b)` (support N roots by comparing pairwise against a designated
reference, or natively — your choice, but 2-drive must be ergonomic) returns a typed
diff classifying every relative path:

| Class            | Meaning                                                        |
|------------------|----------------------------------------------------------------|
| `identical`      | present in both, same checksum                                 |
| `missing_in_b`   | present in A only                                              |
| `missing_in_a`   | present in B only                                              |
| `mismatch`       | present in both, different checksum (content diverged)         |
| `corrupt_a` / `corrupt_b` | flagged corrupted by prompt 01's verify (size+mtime same, hash changed) — the *other* side is the repair source |

The diff must carry enough metadata (sizes, hashes, mtimes) for a UI to render a
review table and for `plan()` to act without re-reading disks.

### Sync modes
1. **`mirror`** — make B an exact copy of A (A is authoritative): copy missing files to
   B, overwrite mismatches on B, and (only with an explicit `allow_delete=True`)
   remove files that exist only on B. Deletions go through the trash mechanism once
   prompt 05 lands; until then, move to a quarantine folder under
   `<root_b>/.photorganizer/sync-removed/<timestamp>/` — **never hard-delete**.
2. **`additive` (default)** — copy in both directions so each drive ends up with the
   union; touch nothing that exists. Mismatches and corruption are **reported, not
   auto-resolved** — the plan marks them `needs_decision`, and `plan()` accepts
   per-file resolutions (keep A / keep B / skip) supplied by the caller (the UI in
   prompt 03 collects these).

### Execution safety (non-negotiable ordering)
- Copy to a temporary name on the destination (`<name>.psync-tmp`), fsync, **re-hash
  the copied bytes and compare to the source hash**, then atomically rename into
  place. A failed verify deletes the temp and records a failure — the original
  destination file (if overwriting) is untouched until the verified rename.
- Update the destination's index (prompt 01) as files land, so a post-sync `verify`
  doesn't re-hash everything.
- Preserve mtimes on copied files (best effort on exFAT).
- Check free space on the destination against the plan's total bytes **before**
  starting; fail early with a clear message.
- Cancellation between files leaves both libraries valid: completed files are
  complete, nothing half-written outside `.psync-tmp` leftovers (which execute cleans
  up on the next run).

### Verification
`verify_identical(root_a, root_b)` — after a sync (or standalone, for the "are my two
backups really the same?" question): compare fresh indexes and return a typed report
that is empty **iff** the trees are content-identical. This is the command the owner
runs for peace of mind; its output must be unambiguous.

### Models
Typed dataclasses for the diff entry, the sync plan item (source, dest, action,
bytes, resolution), and the sync/verify reports. `OperationResult` conventions apply.

## Edge cases
- Same relative path, different case (`IMG_1.JPG` vs `img_1.jpg`) landing on a
  case-insensitive destination — detect and report as a conflict, don't silently
  clobber.
- Destination disk fills mid-run despite the pre-check: fail that file, keep the plan
  resumable (re-running plan+execute finishes the remainder).
- `.photorganizer/` metadata dirs are never synced between drives (each drive owns its
  index).
- Zero-byte and unreadable files: report, skip, continue.
- Paths that exceed OS limits or contain characters invalid on the destination
  filesystem: fail per-file with a clear message, not a crash.

## Done when
- Two synthetic libraries with known differences (missing files both ways, a content
  mismatch, an injected corruption with preserved mtime) produce a diff that
  classifies every case correctly.
- `additive` execute yields the union on both drives; `mirror` with
  `allow_delete=True` yields byte-identical trees and quarantines (not deletes) B-only
  files; `verify_identical` then returns clean, and a test proves it via independent
  re-hashing (not by trusting the index).
- Killing execute mid-copy (test simulates via cancellation token) leaves no partial
  files in place and a re-run completes the sync.
- A corrupted-on-A file is repaired from B only via an explicit resolution, and the
  repaired file's hash matches B's.
- `ruff` + `mypy` clean; full test coverage of the table above.
