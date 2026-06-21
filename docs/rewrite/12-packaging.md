# Prompt 12 — Packaging, CI, docs, and legacy cutover

**Phase:** Rewrite · **Depends on:** all of 01–11 · **Hand to:** one agent.

## Context

The new `photorganizer` package now has core + CLI + GUI + tests. This prompt ships it:
packaging, CI, refreshed docs, and retiring the legacy root scripts.

## Goal

A releasable app: installable, runnable as a packaged desktop binary, CI-gated, documented,
with the old monolith moved aside (not deleted).

## Do this

1. **PyInstaller** spec/build for the GUI (`photorganizer-gui`) producing a one-folder (or
   one-file) bundle on Linux at minimum; document the `pyinstaller` invocation. Ensure
   PySide6 plugins and any data files (icons/splash) are bundled. Replace the legacy
   `setup.py`-based flow.
2. **CI** (GitHub Actions or equivalent): on push/PR run `ruff check`, `ruff format
   --check`, `mypy src`, and `pytest` headless (use `xvfb`/`QT_QPA_PLATFORM=offscreen` for
   `pytest-qt`). Optionally build the PyInstaller artifact on tags.
3. **Docs** — rewrite `README.md` for the new app: install (`pip install -e .` / packaged
   binary), `photorganizer` CLI usage, GUI walkthrough, and the safety notes (always dry-run
   first; back up before cleaning; keep RAW after convert). Remove the cloud/AI sections
   (those features are deferred — point to `docs/rewrite/90-future-plugins.md`). Keep the
   year/month organization explanation prominent.
4. **Legacy cutover** — move the old root scripts (`photo_organizer.py`,
   `photo_organizer_app.py`, `photo_organizer_launcher.py`, `remove_duplicates*.py`,
   `blur_detector.py`, `small_image_cleaner.py`, `dng_jpg_cleaner.py`, `raw_to_jpg.py`,
   `cloud_backup*.py`, `ai_features.py`, `splash_screen.py`, `setup.py`,
   `compare_folders.sh`) into a `legacy/` directory. **Do not delete** — they're the
   reference for any behavior questions. Update `.gitignore` and entry points so the new
   package is what runs.
5. **Version + changelog** — set an initial version (e.g. `2.0.0`) and a CHANGELOG noting the
   rewrite, the dropped cloud/AI features, and the logging fix.

## Constraints

- A fresh clone + `pip install -e .[dev]` + `pytest` must pass.
- `photorganizer --help` and `photorganizer-gui` work from the installed package.
- Moving legacy files must not break the new package (it must not import from root).

## Done when

- CI is green on a fresh checkout.
- The PyInstaller bundle launches the GUI on Linux.
- README reflects the new app; legacy code is archived under `legacy/`.
