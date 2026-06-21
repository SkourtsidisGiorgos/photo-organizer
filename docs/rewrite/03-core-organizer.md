# Prompt 03 — Core: the organizer engine (`core/organizer.py`, `core/scan.py`)

**Phase:** Rewrite · **Depends on:** 01, 02 · **Hand to:** one agent.

## Context

This is the crown jewel — the feature the owner most wants preserved: sort photos/videos
into **`<dest>/YEAR/MM/`** by capture date. Port the behavior of legacy
`photo_organizer.py.PhotoOrganizer` (`organize`, `process_file`, `get_all_files`,
`handle_filename_conflict`, `is_duplicate_file`, `check_disk_space`,
`verify_file_integrity`) into a clean, **plan-then-execute** engine. Date resolution comes
from `core/dates.resolve_taken_date` (prompt 02). Progress is reported through
`events.ProgressReporter` (prompt 01) — **no `print`**.

## Goal

Two cooperating pieces:

- `core/scan.py` — `scan(root: Path) -> Iterator[MediaFile]`: recursively find files whose
  suffix is in the supported set (`models.SUPPORTED`), reading size + kind, skipping
  unreadable files with a logged warning. (Replaces legacy `get_all_files`.)
- `core/organizer.py` — an `Organizer` with **separated planning and execution**:
  - `plan(...) -> list[PlannedMove]`: pure, touches no destination files. For each scanned
    file, resolve taken-date, compute `dest = dest_root / f"{year}" / f"{month:02d}" /
    name`, and decide the action given the duplicate policy + filename conflicts.
  - `execute(plan, reporter) -> OperationResult`: performs copy/move, makes dirs, verifies
    integrity, retries, reports progress. Honors `dry_run`.

## Behavior to preserve (from legacy, exactly)

- **Folder layout:** `year = str(date.year)`, `month = str(date.month).zfill(2)` →
  `<dest>/YEAR/MM/<filename>`.
- **Copy vs move** toggle (`move_files`). Copy uses `shutil.copy2` (preserves mtime); move
  uses `shutil.move`.
- **Duplicate policy** (`DuplicatePolicy` from models):
  - `SKIP`: on a same-name conflict, do a cheap metadata duplicate check
    (`is_duplicate_file`): same size → if size 0 treat as dup; if mtimes within 2s treat as
    dup; else compare first 512 bytes. If duplicate → skip (record it). If not a dup (or
    names differ) → rename with `_N` counter.
  - `RENAME`: always rename with `_N` counter on conflict.
  - `REPLACE`: overwrite existing on conflict.
  - Reuse the unique-name generator: `stem_1.ext`, `stem_2.ext`, …
- **Dry-run:** plan is computed and logged but no filesystem writes happen.
- **Disk-space pre-check** before executing (psutil free space vs total size + 100 MB
  margin; for move, only require the margin). Abort with a clear log if insufficient.
- **Integrity check** after each transfer: destination exists and `st_size` matches source.
- **Retries:** up to 3 attempts per file; on `PermissionError` back off ~1s and retry;
  collect permanently-failed files in the result.
- **Summary** in `OperationResult`: processed / skipped-duplicates / failed counts, total
  bytes, duration, average speed, and the failed-file list (so a re-run can retry them).

## Improvements to bake in (allowed, encouraged)

- Plan/execute split (makes dry-run and tests trivial — legacy mixed them).
- Stream files instead of building a giant dict where practical, but you still need a total
  size/count up front for the disk check and progress total: do one scan pass to a list.
- Replace the per-comparison `_file_hash_cache` string-key hack with something cleaner or
  drop it (it cached pairwise byte comparisons that rarely repeat).
- Surface `DateResult.source` so a future UI can flag files dated only by filesystem/now.

## Constraints

- No `print`, no GUI/CLI imports. Report via `ProgressReporter`; log via `logging`.
- `plan()` must be deterministic and side-effect free (safe to call for a dry-run preview).
- Cross-platform path handling via `pathlib`.

## Done when

- A temp source tree of fixture images (varied EXIF dates, some without EXIF, a name
  collision, a true duplicate, a same-name-different-content pair) organizes into the
  correct `YEAR/MM/` layout under SKIP/RENAME/REPLACE.
- Dry-run produces the same plan but writes nothing.
- Move vs copy both verified; failed/ skipped counts correct in `OperationResult`.
- Disk-space abort path tested (monkeypatch psutil). `ruff` + `mypy` clean.
