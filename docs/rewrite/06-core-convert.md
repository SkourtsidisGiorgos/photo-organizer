# Prompt 06 — Core: RAW → JPG conversion (`core/convert.py`)

**Phase:** Rewrite · **Depends on:** 01 · **Hand to:** one agent.

## Context

Port `raw_to_jpg.py` (`convert_raw_to_jpg(input_dir, output_dir, quality=95)`) into the new
core. It uses `rawpy` to demosaic RAW files and `imageio`/Pillow to write JPGs.

## Goal

`core/convert.py` exposing `convert_raw_to_jpg(source: Path, dest: Path, *, quality: int =
95, reporter: ProgressReporter = ...) -> OperationResult` that batch-converts every RAW
file under `source` into a JPG under `dest`.

## Behaviors to preserve

- Discover RAW files by the `models.SUPPORTED` raw set (`.dng .raw .cr2 .nef .arw`).
- Demosaic with `rawpy` (`postprocess`), encode JPG at the given `quality` (legacy slider
  range; keep 1–100, default 95).
- Write output preserving the base filename with a `.jpg` suffix into `dest` (create dirs).
- Skip / log files that fail to decode; continue the batch (don't abort on one bad file).
- Report per-file progress via `ProgressReporter`; summarize in `OperationResult`.

## Improvements allowed

- Optional flag to skip conversion if the destination JPG already exists.
- Preserve capture date into the output: copy EXIF DateTimeOriginal where feasible, or at
  least set the output file mtime from `core/dates.resolve_taken_date(source)` so a later
  Organize pass still files it correctly. (Document whatever you choose.)

## Constraints

- No `print`, no GUI/CLI imports. `logging` + `ProgressReporter` only.
- Conversion writes new files; never deletes the source RAW.

## Done when

- A small RAW fixture (or a mocked `rawpy` in tests) converts to a JPG of the requested
  quality in the right location; a corrupt RAW is skipped with a warning, batch continues.
- `OperationResult` counts are correct. `ruff` + `mypy` clean.

> Note: real RAW fixtures are large/binary. It's acceptable to unit-test with `rawpy`
> mocked and provide one optional integration test gated behind a fixture-present check.
