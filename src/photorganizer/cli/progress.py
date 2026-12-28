"""A :class:`photorganizer.events.ProgressReporter` that renders with ``rich``."""

from __future__ import annotations

import logging
from pathlib import Path
from types import TracebackType

from rich.progress import (
    BarColumn,
    Progress,
    TaskID,
    TaskProgressColumn,
    TextColumn,
    TimeRemainingColumn,
)

from photorganizer.awake import keep_awake
from photorganizer.models import OperationResult


class RichProgressReporter:
    """Drives a ``rich`` progress bar from core progress events.

    Used as a context manager so the live display starts/stops cleanly::

        with RichProgressReporter() as reporter:
            organizer.execute(plan, reporter)
    """

    def __init__(self) -> None:
        self._progress = Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            TimeRemainingColumn(),
        )
        self._task: TaskID | None = None
        self._total = 1
        self._unit_is_bytes = False
        self._awake = keep_awake("Working on photos")

    def __enter__(self) -> RichProgressReporter:
        self._awake.__enter__()
        self._progress.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._progress.stop()
        self._awake.__exit__(None, None, None)

    def on_start(self, total_files: int, total_bytes: int) -> None:
        self._unit_is_bytes = total_bytes > 0
        self._total = max(total_bytes if total_bytes > 0 else total_files, 1)
        self._task = self._progress.add_task("Working", total=self._total)

    def on_file(self, path: Path, bytes_done: int) -> None:
        if self._task is None:
            return
        advance = bytes_done if self._unit_is_bytes else 1
        self._progress.update(self._task, advance=advance)

    def on_log(self, level: int, message: str) -> None:
        # Logging is configured separately (RichHandler); avoid double-printing here.
        return None

    def on_done(self, result: OperationResult) -> None:
        if self._task is not None:
            self._progress.update(self._task, completed=self._total)


def log_result(logger: logging.Logger, result: OperationResult) -> None:
    """Emit a concise one-line summary of an :class:`OperationResult`."""
    logger.info(
        "Summary: %d processed, %d skipped, %d failed",
        result.processed,
        result.skipped,
        result.failed,
    )
