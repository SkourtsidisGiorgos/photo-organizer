# Photo Organizer — Rewrite Plan (Overview & Shared Context)

> **This file is context, not a task.** Every prompt in this folder is standalone and
> re-states what it needs — but read this once to understand the destination. Each
> numbered file (`01-…`, `02-…`) is a self-contained prompt you hand to a fresh LLM
> agent. Run them roughly in order; dependencies are noted at the top of each prompt.

## Why we are rewriting

The current codebase (`photo_organizer.py`, `photo_organizer_app.py`, the two
`remove_duplicates*.py`, `cloud_backup.py`, `ai_features.py`, …) works but is a mess:

- **Monolith GUI** — `photo_organizer_app.py` is ~60 KB with *duplicated methods*
  (`run_organizer` / `_organizer_thread` defined twice) and a `PrintRedirector` class
  copy-pasted into every worker method.
- **Logging is broken by design** — workers `print()` to stdout, and the GUI captures
  stdout by redirecting it from background threads. This races, so **logs don't reliably
  appear** in the UI (the user's known complaint).
- **Duplicated code** — `remove_duplicates.py` and `remove_duplicates_fast.py` are
  near-identical copies.
- **Half-baked heavy features** — `cloud_backup.py` (~58 KB) and `ai_features.py`
  (~60 KB) are marked *In progress* / *TODO* and drag down the whole app.
- **Tkinter** — root cause of the "not smooth" feel.

## What we MUST preserve (non-negotiable)

The **single most important behavior**: organizing photos into **`<dest>/YEAR/MM/`**
folders based on **when the photo was taken**. Date resolution order, preserved exactly:

1. EXIF date from the image (`DateTimeOriginal` → `DateTimeDigitized` → `DateTime`).
2. If unavailable, metadata via `exiftool` (`DateTimeOriginal` → `CreateDate` →
   `MediaCreateDate` → `TrackCreateDate`) — also how RAW & video dates are read.
3. Fallback to filesystem time (`st_ctime` on Windows, else `st_mtime`).
4. Last resort: now.

Year = `YYYY`, month = zero-padded `MM` (e.g. `2023/07/`). See `02-core-dates.md` and
`03-core-organizer.md` for the authoritative spec ported from `photo_organizer.py`.

## Decisions (locked by the project owner)

- **GUI:** PySide6 / Qt. Native desktop, `QThread` workers, real signals/slots.
- **Scope (phase 1):** core + CLI + GUI for **Organize, Clean, Convert** only.
  **Cloud backup and AI features are DROPPED** from the rewrite and deferred to a
  plugin interface (see `90-future-plugins.md`). Do not port `cloud_backup*.py` or
  `ai_features.py`.
- **Prompt style:** goal-oriented. Prompts state intent + constraints + done-criteria;
  the agent chooses implementation details within those bounds.
- **Language:** Python 3.11+. Reuse the existing Python imaging stack
  (Pillow, rawpy, opencv, exiftool).

## Target architecture (src layout)

```
pyproject.toml
src/photorganizer/
  __init__.py
  logging_setup.py        # central logging config; the ONLY logging entry point
  models.py               # dataclasses + enums (MediaFile, PlannedMove, DuplicatePolicy…)
  events.py               # progress/event protocol shared by core, CLI, GUI
  core/
    scan.py               # discover supported media files under a root
    dates.py              # taken-date resolution (EXIF→exiftool→fs→now)
    organizer.py          # plan + execute year/month organization (the crown jewel)
    dedupe.py             # duplicate detection + removal (merge of the two old files)
    clean.py              # blur, small-image, dng+jpg-pair cleaners
    convert.py            # RAW -> JPG
  cli/
    main.py               # Typer CLI wrapping core
  gui/
    app.py                # PySide6 application shell + navigation
    log_bus.py            # logging.Handler -> Qt signal (fixes the log bug)
    workers.py            # QThread/QRunnable wrappers around core operations
    views/{organize,clean,convert,settings}.py
tests/
  conftest.py             # synthetic-photo fixtures (Pillow-generated, real EXIF)
  test_*.py
```

## Cross-cutting rules every agent MUST follow

1. **No `print()` in `core/`, `cli/`, or `gui/`.** Use `logging.getLogger(__name__)`.
   This is the fix for "logs don't appear" — one logging pipeline, GUI attaches a handler.
2. **Core is GUI-agnostic and CLI-agnostic.** `core/` must not import PySide6, Typer, or
   `print`. It reports progress through the `events.py` protocol (callbacks/generators),
   never by touching a UI.
3. **Dry-run is first-class** everywhere a file is moved/deleted/written.
4. **Pure planning vs. execution are separate** — e.g. `organizer.plan()` returns the list
   of intended moves without touching disk; `organizer.execute(plan)` performs them. This
   makes dry-run trivial and testable.
5. **Type-hinted, `ruff`+`mypy` clean, formatted with `ruff format`.**
6. **Every behavior preserved from the old code gets a test** proving parity.

## Prompt index

| #  | File                          | Phase     | Depends on |
|----|-------------------------------|-----------|------------|
| 01 | `01-scaffold.md`              | Rewrite   | —          |
| 02 | `02-core-dates.md`            | Rewrite   | 01         |
| 03 | `03-core-organizer.md`        | Rewrite   | 01, 02     |
| 04 | `04-core-dedupe.md`           | Rewrite   | 01         |
| 05 | `05-core-clean.md`            | Rewrite   | 01         |
| 06 | `06-core-convert.md`          | Rewrite   | 01         |
| 07 | `07-cli.md`                   | Rewrite   | 02–06      |
| 08 | `08-gui-shell-and-logbus.md`  | Rewrite   | 01         |
| 09 | `09-gui-organize-view.md`     | Rewrite   | 03, 08     |
| 10 | `10-gui-clean-convert-views.md`| Rewrite  | 04,05,06,08|
| 11 | `11-tests.md`                 | Rewrite   | 02–06      |
| 12 | `12-packaging.md`             | Rewrite   | all above  |
| 20 | `20-improvements.md`          | Improve   | rewrite done |
| 30 | `30-new-features.md`          | Features  | rewrite done |
| 90 | `90-future-plugins.md`        | Deferred  | rewrite done |

## Migration / cutover

The old scripts stay in the repo root until the rewrite reaches parity. New code lives
under `src/photorganizer/`. The final packaging prompt (`12`) flips entry points and
moves the legacy files into `legacy/` (kept for reference, not deleted).
