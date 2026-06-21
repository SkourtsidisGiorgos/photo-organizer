# Prompt 11 — Test suite, fixtures, parity checks

**Phase:** Rewrite · **Depends on:** 02–06 (and ideally 07) · **Hand to:** one agent.

> Note: prompts 02–06 each ship their own unit tests. This prompt is the **integration +
> parity + fixtures** layer that ties them together and proves the rewrite matches the
> legacy behavior the owner cares about. If run as one big effort, fold these into each
> module instead.

## Goal

A `tests/` suite (pytest) with reusable synthetic-media fixtures and end-to-end tests
proving the rewrite preserves the legacy behaviors — above all, correct `YEAR/MM/`
organization by capture date.

## Build

1. **`conftest.py` fixtures** that generate *real* media on the fly (no committing big
   binaries):
   - `make_jpeg(date=None, size=(w,h))` — a Pillow-written JPEG; when `date` is given, write
     real EXIF `DateTimeOriginal` (use `piexif` or Pillow EXIF) so date-resolution is
     genuinely exercised.
   - `make_blurry_jpeg` / `make_sharp_jpeg` — for the blur cleaner.
   - `make_small_jpeg` — under the dimension threshold.
   - `make_dng_jpg_pair` — a `.jpg` + a stub `.dng` sharing a base name.
   - A `photo_tree` fixture assembling a messy source dir: varied EXIF dates, some EXIF-less
     (→ filesystem date), a name collision, an exact duplicate, a same-name/different-content
     pair, a burst sequence.

2. **Organizer integration tests** — run plan+execute over `photo_tree` and assert the exact
   `YEAR/MM/` destinations, per-`DuplicatePolicy` outcomes, dry-run writes nothing,
   move-vs-copy, integrity, failed/skipped counts.

3. **Dedupe / clean / convert integration tests** — dry-run reports correctly, `delete/apply`
   removes exactly the right files, hard-links and burst sequences are protected,
   convert produces JPGs (rawpy mocked where needed).

4. **Logging contract test** — assert that calling core operations emits through `logging`
   and that **no module under `src/photorganizer/core` calls `print`** (a simple AST or
   source grep test is fine). This guards the original "logs don't appear" regression.

5. **CLI smoke tests** (if prompt 07 is done) via Typer's `CliRunner`: each subcommand runs
   in dry-run and exits 0; destructive ones don't delete without `--delete`.

## Constraints

- Tests are hermetic (use `tmp_path`), fast, and deterministic. No network. No reliance on a
  system `exiftool` for the core date tests — monkeypatch the exiftool wrapper; gate any
  real-exiftool test behind an availability check.

## Done when

- `pytest` is green; coverage meaningfully covers `core/`.
- The "no `print` in core" guard test passes.
- CI (added in prompt 12) runs the suite headless.
