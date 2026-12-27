# Photo Organizer 2.0 — developer notes

How the code is laid out. For what the app does and how to use it, see [`README.md`](README.md).
The legacy app is in `legacy/`.

## Architecture

```
src/photorganizer/
  logging_setup.py   # the single logging entry point (no print anywhere)
  models.py          # shared dataclasses + enums (MediaFile, PlannedMove, ...)
  events.py          # ProgressReporter protocol shared by core/CLI/GUI
  core/              # operations: import, organize, sync, index, trash, dedupe, clean, convert
                     #   fileops.py: the one verified-copy routine; trash.py: the only way to delete
  cli/               # Typer CLI
  gui/               # PySide6 desktop app
tests/
```

Design rules: `core/` never imports a UI toolkit and never calls `print`; long operations
report via `events.ProgressReporter`; files are copied only through `core/fileops.py` and removed
only through `core/trash.py`. GUI jobs connect their results with `Worker.deliver_to`.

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
