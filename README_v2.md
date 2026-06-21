# Photo Organizer 2.0 (rewrite — in progress)

A clean rewrite of the photo organizer. It sorts photos and videos into `YEAR/MM/` folders
by **capture date**, and cleans/converts a collection — exposed through both a CLI and a
PySide6 desktop app sharing one UI-agnostic core.

> **Status:** scaffolding stage. The package skeleton, tooling, logging spine, shared
> models, and progress protocol are in place (prompt 01). Core operations, CLI subcommands,
> and the GUI are built by the subsequent prompts in [`docs/rewrite/`](docs/rewrite/). The
> legacy app still lives in the repo root until cutover (prompt 12).

## Architecture

```
src/photorganizer/
  logging_setup.py   # the single logging entry point (no print anywhere)
  models.py          # shared dataclasses + enums (MediaFile, PlannedMove, ...)
  events.py          # ProgressReporter protocol shared by core/CLI/GUI
  core/              # pure operations: scan, dates, organizer, dedupe, clean, convert
  cli/               # Typer CLI
  gui/               # PySide6 desktop app
tests/
```

Design rules: `core/` never imports a UI toolkit and never calls `print`; long operations
report via `events.ProgressReporter`; destructive operations default to dry-run.

## Develop

```bash
python -m venv venv && source venv/bin/activate
pip install -e ".[dev]"

make lint        # ruff check
make format      # ruff format
make typecheck   # mypy src
make test        # pytest
make run-gui     # launch the desktop app
```

CLI: `photorganizer --help` · GUI: `photorganizer-gui`.

See [`docs/rewrite/00-OVERVIEW.md`](docs/rewrite/00-OVERVIEW.md) for the full rewrite plan.
