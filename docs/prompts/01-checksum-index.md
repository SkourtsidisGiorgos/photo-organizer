# Prompt 01 — Library checksum index & integrity verification

**Phase:** Storage safety · **Depends on:** rewrite complete (`src/photorganizer/` core
in place) · **Blocks:** 02 (sync engine), 04 (import), 07 (dashboard)
**Recommended model:** Claude Sonnet

## Goal

Give every photo library a **content index**: a persistent, incrementally-updated record
of every media file's path, size, mtime, and cryptographic checksum. This is the
foundation for drive-to-drive sync (prompt 02), duplicate detection on import
(prompt 04), and — critically for a library of irreplaceable memories — **bitrot
detection**: finding files whose bytes have silently changed or become unreadable on an
aging disk.

## Context you must respect

- Code lives in `src/photorganizer/`; add `core/index.py` (name at your discretion, but
  keep it in `core/`).
- Core is frontend-agnostic: no PySide6/Typer imports, no `print()`. Progress via the
  `ProgressReporter` protocol in `events.py`; cancellation via a polled
  `is_cancelled()` token. Logging via `logging.getLogger(__name__)` and
  `events.log_and_report` for user-facing lines.
- `core/scan.py` already discovers supported media files (`models.SUPPORTED` suffixes);
  reuse it rather than re-walking directories.
- Libraries can hold tens of thousands of files across slow spinning disks — design for
  incremental work, not full re-hash on every run.

## Requirements

### Index storage
- One index per library root, stored **inside the library** in a well-known location
  (recommended: `<root>/.photorganizer/index.sqlite3` — SQLite is preferred over JSON
  for atomic updates and 100k+ row scale, but you may choose otherwise if you justify
  it and keep writes crash-safe).
- Schema (at minimum): relative path (the key — must survive the library being mounted
  at a different absolute path on another machine), size, mtime (ns precision), hash
  algorithm + digest, time the hash was computed, time the file was last verified.
- Store paths **relative to the library root** and normalized (`/` separators) so the
  same index works across OSes and mount points.
- Version the schema; refuse (with a clear error) to open a newer-versioned index.

### Hashing
- Default algorithm: a fast cryptographic hash suitable for corruption + duplicate
  detection (BLAKE2b or SHA-256; pick one, expose it in the schema so it can evolve).
- Stream files in chunks — never load a 2 GB video into memory.
- Record per-file hash failures (unreadable file, permission error) in the result
  instead of aborting the whole run.

### Operations (each is plan/execute-free — they are read/refresh operations, but keep
them pure functions or small classes consistent with `core/` style)

1. **`update(root)`** — bring the index up to date:
   - New files (on disk, not in index) → hash and add.
   - Changed files (size or mtime differs) → re-hash and update.
   - Deleted files (in index, not on disk) → remove (keep a tombstone only if you find
     it useful for sync; document the choice).
   - **Unchanged files (same size + mtime) are NOT re-hashed** — this is the fast path
     that makes daily use viable.
   - Report progress per file; return a typed summary (added/updated/removed/failed).

2. **`verify(root, *, since: timedelta | None)`** — bitrot check:
   - Re-hash files whose stored size+mtime still match, and compare digests. A mismatch
     with unchanged size+mtime is **corruption**, not an edit — flag it loudly.
   - `since` limits work to files not verified within the window (so a monthly
     "verify everything older than 90 days" cron-style run is cheap to express).
   - Returns a typed report: verified count, corrupted files, unreadable files.
   - Corruption is reported, **never auto-"fixed"** — repair is the sync engine's job
     (prompt 02), with the user deciding which copy is good.

3. **`status(root)`** — cheap summary without hashing: counted files, indexed files,
   pending (new/changed/missing) counts, last update/verify timestamps.

### Models
- Add frozen dataclasses for index entries and the update/verify reports (in
  `models.py` or a `core/index.py`-local module — keep the project's typed style).

### CLI
- Add a small Typer group to `cli/main.py` (e.g. `photorganizer index update|verify|status <root>`)
  following the existing command patterns (`RichProgressReporter`, `log_result`,
  clear banners). Verify must exit non-zero when corruption is found (scriptable).

## Edge cases to handle
- Files that vanish or change between scan and hash (log, count as failed, continue).
- The index file itself and anything under `.photorganizer/` must be excluded from
  scanning, organizing, dedupe, and cleaning (check `core/scan.py` and add the
  exclusion there so every feature inherits it).
- Symlinks: do not follow directory symlinks (loop risk); document file-symlink policy.
- Interrupted update: SQLite transaction per batch so a killed run loses at most the
  current batch, never corrupts the index.
- A library moved to a new drive letter / mount point must reuse its index untouched.

## Done when
- `photorganizer index update <root>` on a 1k-file synthetic library builds the index;
  running it again touches disk only for the scan (no re-hash) and reports 0 changes.
- Editing a file's bytes **and** mtime → next `update` re-hashes it.
- Corrupting a file's bytes while preserving mtime (test does this deliberately) →
  `verify` flags exactly that file as corrupted and exits non-zero.
- Deleting/adding files is reflected on next `update`.
- Tests cover: fresh build, incremental no-op, change detection, corruption detection,
  unreadable file, exclusion of `.photorganizer/`, relative-path portability (build
  index, "remount" library at a different tmp path, verify passes).
- `ruff` + `mypy` clean; no `print`; progress visible through a `ProgressReporter`.
