"""UI-agnostic progress reporting protocol.

Core operations are long-running and need to report progress and log lines without knowing
whether a CLI progress bar or a Qt widget is listening. They accept a
:class:`ProgressReporter`; the CLI and GUI each supply their own implementation. This is
what lets one operation drive a ``rich`` progress bar in the terminal and a ``QProgressBar``
in the desktop app from identical core code.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, runtime_checkable

from .models import OperationResult


@runtime_checkable
class ProgressReporter(Protocol):
    """Sink for progress events emitted by a core operation.

    Implementations must be safe to call frequently (once per file) and must not raise.
    """

    def on_start(self, total_files: int, total_bytes: int) -> None:
        """Called once before work begins with the totals to expect."""

    def on_file(self, path: Path, bytes_done: int) -> None:
        """Called after each file is processed; ``bytes_done`` is the file's size."""

    def on_log(self, level: int, message: str) -> None:
        """Called for human-readable progress messages (mirrors a log record)."""

    def on_done(self, result: OperationResult) -> None:
        """Called once when the operation finishes (success or partial)."""


class NullProgressReporter:
    """A reporter that ignores everything — the default when a caller does not care."""

    def on_start(self, total_files: int, total_bytes: int) -> None:
        return None

    def on_file(self, path: Path, bytes_done: int) -> None:
        return None

    def on_log(self, level: int, message: str) -> None:
        return None

    def on_done(self, result: OperationResult) -> None:
        return None


class CallbackProgressReporter:
    """A reporter backed by plain callbacks — handy for tests and simple frontends.

    Any callback may be ``None`` to ignore that event.
    """

    def __init__(
        self,
        *,
        on_start: Callable[[int, int], None] | None = None,
        on_file: Callable[[Path, int], None] | None = None,
        on_log: Callable[[int, str], None] | None = None,
        on_done: Callable[[OperationResult], None] | None = None,
    ) -> None:
        self._on_start = on_start
        self._on_file = on_file
        self._on_log = on_log
        self._on_done = on_done

    def on_start(self, total_files: int, total_bytes: int) -> None:
        if self._on_start is not None:
            self._on_start(total_files, total_bytes)

    def on_file(self, path: Path, bytes_done: int) -> None:
        if self._on_file is not None:
            self._on_file(path, bytes_done)

    def on_log(self, level: int, message: str) -> None:
        if self._on_log is not None:
            self._on_log(level, message)

    def on_done(self, result: OperationResult) -> None:
        if self._on_done is not None:
            self._on_done(result)


#: A module-level default instance for operations whose caller passes nothing.
NULL_REPORTER: ProgressReporter = NullProgressReporter()


def log_and_report(
    logger: logging.Logger,
    reporter: ProgressReporter,
    level: int,
    message: str,
) -> None:
    """Emit ``message`` to both the logging system and the progress reporter.

    Core code uses this when a message is worth both persisting (logs) and surfacing as
    live progress (reporter), keeping the two in sync without ``print``.

    The log record is tagged as user-facing (``photorganizer_user`` extra) so that frontend
    display handlers — which filter out routine diagnostics — still show it. Plain
    ``logger.*`` calls elsewhere are not tagged and therefore land only in the log file.
    """
    logger.log(level, message, extra={"photorganizer_user": True})
    reporter.on_log(level, message)
