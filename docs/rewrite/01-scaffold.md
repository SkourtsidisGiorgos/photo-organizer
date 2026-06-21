# Prompt 01 — Project scaffold, tooling, logging spine

**Phase:** Rewrite · **Depends on:** nothing · **Hand to:** one agent.

## Context

You are rewriting a Python photo-management app (currently a Tkinter monolith that
`print()`s logs and races) into a clean, modular package with a PySide6 GUI and a Typer
CLI sharing one GUI-agnostic core. This prompt builds *only the skeleton*: no business
logic yet. Later prompts fill `core/`, `cli/`, `gui/`. Target Python 3.11+.

## Goal

Stand up a `src/`-layout package named `photorganizer` with modern tooling, the central
logging configuration, and the shared data models / event protocol that every later
module depends on.

## Do this

1. **`pyproject.toml`** — PEP 621, `setuptools` or `hatchling` build backend, `src/`
   layout. Runtime deps: `pillow`, `rawpy`, `opencv-python`, `imageio`, `humanize`,
   `psutil`, `typer`, `rich`, `PySide6`. Dev deps (optional extra `dev`): `pytest`,
   `pytest-qt`, `ruff`, `mypy`, `pyinstaller`. Declare two console entry points:
   `photorganizer` → `photorganizer.cli.main:app` and `photorganizer-gui` →
   `photorganizer.gui.app:main`. Configure `ruff` (lint+format) and `mypy` (strict-ish)
   in `pyproject.toml`. Keep line length 100.

2. **Package tree** with empty-but-importable modules matching `00-OVERVIEW.md` §"Target
   architecture". Each `core/*.py`, `gui/views/*.py` may contain a `# TODO: prompt NN`
   stub plus a logger. Create `tests/conftest.py` placeholder.

3. **`logging_setup.py`** — the single logging entry point. Provide:
   - `configure_logging(level=logging.INFO, *, rich=False, extra_handlers=None)` that sets
     up the root `photorganizer` logger idempotently (never add duplicate handlers).
   - When `rich=True`, attach a `rich.logging.RichHandler` (for CLI).
   - Accept caller-supplied handlers (the GUI will pass its Qt log handler here — see
     prompt 08). **No module anywhere may call `print()` for user-facing output.**

4. **`models.py`** — typed dataclasses / enums shared across layers. At minimum:
   - `class MediaKind(Enum)`: IMAGE, RAW, VIDEO.
   - `SUPPORTED` format sets ported verbatim from the legacy
     `photo_organizer.py.PhotoOrganizer.__init__`:
     - images `{.jpg .jpeg .png .tiff .bmp .gif}`
     - raw `{.dng .raw .cr2 .nef .arw}`
     - video `{.mov .mp4 .avi}`
   - `@dataclass MediaFile`: `path: Path`, `size: int`, `kind: MediaKind`.
   - `class DuplicatePolicy(Enum)`: SKIP, RENAME, REPLACE (matches legacy
     `--duplicates` choices).
   - `@dataclass PlannedMove`: `source: Path`, `dest: Path`, `taken: datetime`,
     `action: Literal["copy","move","skip"]`.
   - `@dataclass OperationResult`: counts (processed, skipped, failed), bytes, duration,
     and `failed_files: list[Path]`.

5. **`events.py`** — UI-agnostic progress protocol. Define a `Protocol`
   (`class ProgressReporter`) with methods like `on_start(total_bytes, total_files)`,
   `on_file(path, bytes_done)`, `on_log(level, msg)`, `on_done(result)`. Provide a
   no-op default and a simple callback-based implementation. Core operations accept a
   `ProgressReporter` instead of printing. This is what lets the CLI and the GUI render the
   same events differently — and is the structural fix for the broken-logging complaint.

6. **`README` stub for the new package** and a `Makefile` (or `tasks` in pyproject) with
   `lint`, `format`, `typecheck`, `test`, `run-gui` targets.

## Constraints

- `core/` must never import `typer`, `PySide6`, or call `print`.
- Everything `ruff` + `mypy` clean. `pip install -e .[dev]` must succeed.
- Do not touch or delete the legacy root scripts — they remain until cutover (prompt 12).

## Done when

- `pip install -e .[dev]` succeeds in a fresh venv.
- `python -c "import photorganizer, photorganizer.core.organizer, photorganizer.events"`
  works.
- `photorganizer --help` and `photorganizer-gui` resolve as entry points (they may print a
  "not implemented yet" message).
- `ruff check`, `ruff format --check`, and `mypy src` all pass.
