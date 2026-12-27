"""Central logging configuration — the single logging entry point for the whole app.

This module is the structural fix for the legacy "logs don't appear" bug *and* the home of
the two-tier logging policy:

- **Raw logs go to a file.** Every record (DEBUG and up) is written to a rotating log file
  with gzip compaction of rotated segments and a bounded retention count. This is the full
  diagnostic trail.
- **Frontends see only useful messages.** Display handlers attached via ``extra_handlers``
  (e.g. the GUI's Qt log panel) are automatically filtered by :class:`UserMessageFilter` so
  they receive only messages explicitly surfaced for the user (marked by
  :func:`photorganizer.events.log_and_report`) plus warnings and errors — never the full
  firehose of INFO/DEBUG diagnostics.

Rules enforced by convention across the codebase:

- No module produces user-facing output with ``print`` — it logs instead.
- ``core`` only logs; it never configures logging or attaches handlers.
- The CLI configures logging with a :class:`rich.logging.RichHandler` (uncurated — a
  terminal user asked for the command and can see everything at the chosen level).
- The GUI passes its Qt log handler via ``extra_handlers`` (curated by default).
"""

from __future__ import annotations

import gzip
import logging
import logging.handlers
import os
import shutil
from collections.abc import Iterable
from pathlib import Path

#: Name of the root logger for the whole package. Every module uses a child of this.
ROOT_LOGGER_NAME = "photorganizer"

#: LogRecord attribute set by :func:`photorganizer.events.log_and_report` to mark a message
#: as worth surfacing to the user (as opposed to a routine diagnostic).
USER_MESSAGE_ATTR = "photorganizer_user"

_DISPLAY_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_DISPLAY_DATEFMT = "%H:%M:%S"
_FILE_FORMAT = "%(asctime)s %(levelname)-7s [%(process)d] %(name)s: %(message)s"

# Rotating-file defaults: ~1 MB per segment, keep 5 compacted older segments.
_FILE_MAX_BYTES = 1_000_000
_FILE_BACKUP_COUNT = 5

# Marker so repeated calls don't stack duplicate handlers on the root logger.
_CONFIGURED_HANDLERS: set[int] = set()
#: Handlers a person reads. The chosen level applies to these; the log file gets everything.
_DISPLAY_HANDLERS: list[logging.Handler] = []
_FILE_HANDLER_ATTACHED = False


class UserMessageFilter(logging.Filter):
    """Pass only records worth showing a frontend user.

    A record passes if it was explicitly marked user-facing (see
    :func:`photorganizer.events.log_and_report`) or if it is a warning/error. Routine INFO
    and DEBUG diagnostics are dropped so the app's log panel stays signal, not noise — the
    full detail still goes to the log file.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return getattr(record, USER_MESSAGE_ATTR, False) or record.levelno >= logging.WARNING


def get_logger(name: str | None = None) -> logging.Logger:
    """Return a logger under the package root.

    ``name`` is typically ``__name__``; passing ``None`` returns the package root logger.
    """
    if name is None or name == ROOT_LOGGER_NAME:
        return logging.getLogger(ROOT_LOGGER_NAME)
    if name.startswith(ROOT_LOGGER_NAME + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{ROOT_LOGGER_NAME}.{name}")


def default_log_dir() -> Path:
    """Resolve the directory for log files.

    Honors ``PHOTORGANIZER_LOG_DIR`` if set (used by tests to stay hermetic), otherwise uses
    a per-user state directory: ``%LOCALAPPDATA%`` on Windows, ``$XDG_STATE_HOME`` or
    ``~/.local/state`` elsewhere.
    """
    env = os.environ.get("PHOTORGANIZER_LOG_DIR")
    if env:
        return Path(env)
    if os.name == "nt":
        win_base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
        return win_base / "photorganizer" / "logs"
    xdg = os.environ.get("XDG_STATE_HOME")
    posix_base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return posix_base / "photorganizer" / "logs"


def _gzip_rotator(source: str, dest: str) -> None:
    """Compact a rotated log segment with gzip, then remove the uncompressed source."""
    with Path(source).open("rb") as sf, gzip.open(dest, "wb") as df:
        shutil.copyfileobj(sf, df)
    Path(source).unlink(missing_ok=True)


def _make_file_handler(log_dir: Path) -> logging.handlers.RotatingFileHandler:
    """Build the rotating, gzip-compacted, retention-bounded file handler (captures DEBUG+)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        log_dir / "photorganizer.log",
        maxBytes=_FILE_MAX_BYTES,
        backupCount=_FILE_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter(_FILE_FORMAT))
    handler.rotator = _gzip_rotator
    handler.namer = lambda name: name + ".gz"
    return handler


def configure_logging(
    level: int = logging.INFO,
    *,
    rich: bool = False,
    extra_handlers: Iterable[logging.Handler] | None = None,
    file_logging: bool = False,
    log_dir: Path | None = None,
    curate_extra_handlers: bool = True,
) -> logging.Logger:
    """Configure the package root logger idempotently and return it.

    Parameters
    ----------
    level:
        Minimum level shown in the terminal or log panel. The file handler always captures DEBUG.
    rich:
        Attach a :class:`rich.logging.RichHandler` for pretty CLI output (uncurated). A second
        call reuses the one that is there, or every line would be printed twice.
    extra_handlers:
        Additional display handlers (e.g. the GUI's Qt log handler). Attached at most once
        across repeated calls.
    file_logging:
        When ``True`` (or ``log_dir`` is given), attach the rotating file handler so the full
        raw log trail is persisted. Frontends should enable this; bare/test callers leave it
        off to avoid writing files.
    log_dir:
        Override the log directory; defaults to :func:`default_log_dir`.
    curate_extra_handlers:
        When ``True`` (default), attach :class:`UserMessageFilter` to each handler in
        ``extra_handlers`` so frontends see only user-facing + warning/error records, not the
        full diagnostic stream. The file handler and the rich CLI handler are never curated.

    The package root logger has ``propagate = False`` so application logs do not leak into
    the Python root logger / library configuration.
    """
    global _FILE_HANDLER_ATTACHED

    logger = logging.getLogger(ROOT_LOGGER_NAME)
    logger.setLevel(min(level, logging.DEBUG) if (file_logging or log_dir) else level)
    logger.propagate = False

    display_formatter = logging.Formatter(_DISPLAY_FORMAT, datefmt=_DISPLAY_DATEFMT)

    # --- Rotating file handler (full raw log), attached at most once. -----------------
    if (file_logging or log_dir is not None) and not _FILE_HANDLER_ATTACHED:
        file_handler = _make_file_handler(log_dir or default_log_dir())
        logger.addHandler(file_handler)
        _FILE_HANDLER_ATTACHED = True

    # --- Display handlers. ------------------------------------------------------------
    display_handlers: list[logging.Handler] = []
    if rich and not any(_is_rich_handler(handler) for handler in logger.handlers):
        from rich.console import Console
        from rich.logging import RichHandler

        # Logs go to stderr, never stdout: commands like `stats --json`/`sync verify` write
        # machine-readable data to stdout, and a log line interleaved there would corrupt it
        # for any pipe/redirect. This is the standard CLI convention (data on stdout,
        # diagnostics on stderr) and applies to every rich-logged command, not just one.
        display_handlers.append(
            RichHandler(
                console=Console(stderr=True),
                rich_tracebacks=True,
                show_path=False,
                omit_repeated_times=False,
            )
        )

    curated_handlers: list[logging.Handler] = list(extra_handlers or [])

    # If nothing requested and the logger still has no handlers, add a plain stream handler
    # so records are not silently dropped (and to satisfy "no print").
    if not display_handlers and not curated_handlers and not logger.handlers:
        display_handlers.append(logging.StreamHandler())

    for handler in display_handlers:
        if id(handler) in _CONFIGURED_HANDLERS:
            continue
        if not _is_rich_handler(handler):
            handler.setFormatter(display_formatter)
        logger.addHandler(handler)
        _CONFIGURED_HANDLERS.add(id(handler))
        _DISPLAY_HANDLERS.append(handler)

    for handler in curated_handlers:
        if id(handler) in _CONFIGURED_HANDLERS:
            continue
        if handler.formatter is None:
            handler.setFormatter(display_formatter)
        if curate_extra_handlers:
            handler.addFilter(UserMessageFilter())
        logger.addHandler(handler)
        _CONFIGURED_HANDLERS.add(id(handler))
        _DISPLAY_HANDLERS.append(handler)

    set_level(level)
    return logger


def set_level(level: int) -> None:
    """Adjust what the terminal or log panel shows (used live by the GUI Settings view).

    The logger itself stays at DEBUG while a file handler is attached, so the raw file trail is
    complete regardless of what the display level is set to.
    """
    logger = logging.getLogger(ROOT_LOGGER_NAME)
    logger.setLevel(min(level, logging.DEBUG) if _FILE_HANDLER_ATTACHED else level)
    for handler in _DISPLAY_HANDLERS:
        handler.setLevel(level)


def _reset_for_tests() -> None:
    """Detach all handlers and clear bookkeeping (test helper only)."""
    global _FILE_HANDLER_ATTACHED
    logger = logging.getLogger(ROOT_LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    _CONFIGURED_HANDLERS.clear()
    _DISPLAY_HANDLERS.clear()
    _FILE_HANDLER_ATTACHED = False


def _is_rich_handler(handler: logging.Handler) -> bool:
    return type(handler).__name__ == "RichHandler"
