"""Central logging configuration — the single logging entry point for the whole app.

This module is the structural fix for the legacy "logs don't appear" bug. The old GUI
captured ``sys.stdout`` from background threads, which raced and dropped output. Here we
standardise on the ``logging`` module: every layer logs through ``logging.getLogger`` and
each frontend attaches its own handler(s) via :func:`configure_logging`.

Rules enforced by convention across the codebase:

- No module produces user-facing output with ``print`` — it logs instead.
- ``core`` only logs; it never configures logging or attaches handlers.
- The CLI configures logging with a :class:`rich.logging.RichHandler`.
- The GUI passes its own Qt log handler via ``extra_handlers`` (see ``gui/log_bus.py``).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

#: Name of the root logger for the whole package. Every module uses a child of this.
ROOT_LOGGER_NAME = "photorganizer"

_DEFAULT_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_DEFAULT_DATEFMT = "%H:%M:%S"

# Marker so repeated calls don't stack duplicate handlers on the root logger.
_CONFIGURED_HANDLERS: set[int] = set()


def get_logger(name: str | None = None) -> logging.Logger:
    """Return a logger under the package root.

    ``name`` is typically ``__name__``; passing ``None`` returns the package root logger.
    """
    if name is None or name == ROOT_LOGGER_NAME:
        return logging.getLogger(ROOT_LOGGER_NAME)
    if name.startswith(ROOT_LOGGER_NAME + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{ROOT_LOGGER_NAME}.{name}")


def configure_logging(
    level: int = logging.INFO,
    *,
    rich: bool = False,
    extra_handlers: Iterable[logging.Handler] | None = None,
) -> logging.Logger:
    """Configure the package root logger idempotently and return it.

    Parameters
    ----------
    level:
        Minimum level for the package root logger.
    rich:
        When ``True`` attach a :class:`rich.logging.RichHandler` for pretty CLI output.
        Imported lazily so the GUI/core don't pay for rich unless asked.
    extra_handlers:
        Additional handlers to attach (e.g. the GUI's Qt log handler). Each handler is
        attached at most once across repeated calls, so calling this from both a frontend
        and a test never produces duplicate log lines.

    The package root logger has ``propagate = False`` so application logs do not leak into
    the Python root logger / library configuration.
    """
    logger = logging.getLogger(ROOT_LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False

    handlers: list[logging.Handler] = []

    if rich:
        from rich.logging import RichHandler

        handlers.append(
            RichHandler(rich_tracebacks=True, show_path=False, omit_repeated_times=False)
        )

    if extra_handlers:
        handlers.extend(extra_handlers)

    # If nothing was requested and the logger has no handlers yet, fall back to a plain
    # stream handler so records are not silently dropped (and to satisfy "no print").
    if not handlers and not logger.handlers:
        handlers.append(logging.StreamHandler())

    formatter = logging.Formatter(_DEFAULT_FORMAT, datefmt=_DEFAULT_DATEFMT)
    for handler in handlers:
        if id(handler) in _CONFIGURED_HANDLERS:
            continue
        # RichHandler brings its own formatting; only format the plain ones.
        if not _is_rich_handler(handler):
            handler.setFormatter(formatter)
        logger.addHandler(handler)
        _CONFIGURED_HANDLERS.add(id(handler))

    return logger


def set_level(level: int) -> None:
    """Adjust the package root log level live (used by the GUI Settings view)."""
    logging.getLogger(ROOT_LOGGER_NAME).setLevel(level)


def _is_rich_handler(handler: logging.Handler) -> bool:
    return type(handler).__name__ == "RichHandler"
