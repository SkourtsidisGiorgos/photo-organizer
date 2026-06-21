"""PySide6 desktop application around :mod:`photorganizer.core`.

Importing this package must not require a running display or instantiate Qt — that happens
only inside :func:`photorganizer.gui.app.main`, so headless tools (mypy, the CLI) can import
the tree safely.
"""
