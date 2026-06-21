"""UI-agnostic core operations.

Every module here logs through :mod:`logging` and reports progress through
:mod:`photorganizer.events`. Nothing in this package may import a UI toolkit (PySide6),
the CLI framework (Typer), or call ``print``.
"""
