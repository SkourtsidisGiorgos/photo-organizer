"""photorganizer — organize, clean, and convert a photo collection.

The package is split into UI-agnostic layers:

- :mod:`photorganizer.core` — pure operations (scan, dates, organize, dedupe, clean,
  convert). Never imports a UI toolkit and never calls ``print``.
- :mod:`photorganizer.cli` — a Typer command-line wrapper around the core.
- :mod:`photorganizer.gui` — a PySide6 desktop application around the core.

Cross-cutting infrastructure lives in :mod:`photorganizer.logging_setup`,
:mod:`photorganizer.models`, and :mod:`photorganizer.events`.
"""

__version__ = "2.0.0"
