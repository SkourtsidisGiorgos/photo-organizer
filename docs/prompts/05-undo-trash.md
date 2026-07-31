# Prompt 05 — Trash-based deletion & undo

**Phase:** Safe handling · **Depends on:** rewrite complete · **Blocks:** 06
(duplicate review deletes through this)
**Recommended model:** Claude Sonnet

## Goal

Today dedupe and the cleaners (blur / small / blank-black / dng+jpg-pair) delete files
outright. For a library of irreplaceable memories that is unacceptable: one bad
threshold or mis-click must always be recoverable. Route **every** destructive
operation through a managed trash with a manifest, and provide **Undo** in both
frontends — restore everything from the last operation (or any listed past operation)
to the exact original paths.

## Context you must respect

- Core module (suggest `core/trash.py`), frontend-agnostic, no `print`, typed.
- Every current deletion site must switch to it: `core/dedupe.py`, all cleaners in
  `core/clean.py`, and the sync engine's mirror-delete quarantine (prompt 02) should
  converge on this mechanism when both exist.
- Plan/execute discipline stays: cleaners still *plan* deletions; only `execute`
  moves files to trash.

## Requirements

### Trash mechanics
- Per-library trash at `<root>/.photorganizer/trash/<operation-id>/`, where
  `operation-id` is timestamp + operation kind (e.g. `2026-07-08T21-14-03_dedupe`).
- Files are **moved** (rename when same filesystem; copy+verify+delete when crossing
  filesystems, e.g. trash configured on another drive — same-drive is the default and
  the fast path). Original relative structure preserved inside the operation folder
  so restores are unambiguous.
- Each operation folder contains a `manifest.json`: schema version, operation kind,
  timestamp, and per file: original absolute path, path in trash, size, and checksum
  if the library index (prompt 01) already knows it (don't force hashing just to
  delete).
- The manifest is written **before** files start moving (as intent) and finalized
  after (as record) — a crash mid-trash must leave enough information to finish or
  roll back.
- Optional alternative backend via `send2trash` (OS trash) selectable in Settings;
  the managed folder remains the default because it supports precise undo. Keep the
  backend behind one small interface.

### Undo / restore
- `list_operations(root)` → typed entries (id, kind, time, file count, total bytes).
- `undo(root, operation_id)` → move every file back to its original path.
  - Original path now occupied (a new file took its place): do **not** overwrite —
    restore alongside with a ` (restored)` suffix and report it.
  - Partial restore failures are reported per file; the manifest tracks what was
    restored so undo is idempotent/resumable.
- `purge(root, *, older_than: timedelta)` → permanently delete old trash operations;
  never called automatically without a user-configured retention (Settings default:
  keep 30 days, purge on app start with a log line — visible, not silent).

### Frontend integration
- CLI: `photorganizer trash list <root>`, `photorganizer undo <root> [operation-id]`
  (default: most recent), `photorganizer trash purge <root> --older-than 30d`
  (confirmation required). Dedupe/clean command output ends with the operation id and
  the exact undo command.
- GUI: after any destructive run, the completion state shows "Moved N files to trash
  — **Undo**" (button wired to the operation just performed). Settings view gets a
  Trash section: backend choice, retention, list of operations with per-row Restore,
  and current trash size.

## Edge cases
- Two operations trash files with the same relative path → separate operation folders
  keep them distinct; undo restores each correctly.
- Trash folder excluded from scan/organize/dedupe/clean/sync/index (extend the
  `.photorganizer/` exclusion from prompt 01 if present; otherwise add the exclusion
  in `core/scan.py` now).
- Undo across a restart (manifest is the source of truth, nothing in memory).
- Disk-full while trashing on a cross-filesystem backend: per-file failure, originals
  untouched (copy-verify-delete ordering).

## Done when
- Dedupe and every cleaner produce zero direct `unlink`/`remove` calls (grep-able) —
  all deletions flow through trash.
- Delete via dedupe → `photorganizer undo` restores every file to its exact original
  path and the library is byte-identical to before (test proves via hashing).
- Undo works after simulated restart; occupied-path restore uses the suffix rule.
- GUI Undo button restores the last operation; Settings lists and restores older ones.
- Purge respects retention and requires confirmation in the CLI.
- Tests cover manifest crash-safety (kill between manifest-write and moves),
  idempotent undo, cross-filesystem trash, and exclusion from scanning.
  `ruff` + `mypy` clean.
