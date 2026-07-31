"""Threading helpers to run core operations off the Qt UI thread.

Two pieces collaborate here:

* :class:`QtProgressReporter` implements :class:`photorganizer.events.ProgressReporter` by
  translating ``on_start``/``on_file``/``on_done`` (which a worker calls from a background
  thread) into Qt signals. Because the signals are emitted from a ``QObject`` and connected
  to slots living on the main thread, Qt marshals them across the thread boundary safely —
  no widget is ever touched off the UI thread.
* :class:`Worker` runs an arbitrary core callable on a :class:`~PySide6.QtCore.QThread`,
  reporting ``finished``/``failed`` and supporting cooperative cancellation: the callable is
  handed a :class:`CancelToken` it must poll, and ``cancel()`` flips the flag.

This is the contract that makes logging and progress reliable: the UI thread only ever runs
slots, and the background thread only ever emits signals.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal

from photorganizer.models import OperationResult

logger = logging.getLogger(__name__)


class CancelToken:
    """A thread-safe cooperative-cancellation flag a core callable can poll.

    Core code stays UI-agnostic: it accepts something it can call ``is_cancelled()`` on and
    bails out of its loop promptly when the flag is set.
    """

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        """Request cancellation; idempotent."""
        self._event.set()

    def is_cancelled(self) -> bool:
        """Return whether cancellation has been requested."""
        return self._event.is_set()


class QtProgressReporter(QObject):
    """A :class:`photorganizer.events.ProgressReporter` backed by Qt signals.

    The core operation calls the ``on_*`` methods from a worker thread; each one emits a Qt
    signal. Connect these to slots on the main thread to drive the progress bar and status.
    """

    #: Emitted once at the start with ``(total_files, total_bytes)``.
    started = Signal(int, int)
    #: Emitted after each file with cumulative ``(files_done, bytes_done)``.
    progress = Signal(int, int)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._files_done = 0
        self._bytes_done = 0

    def on_start(self, total_files: int, total_bytes: int) -> None:
        self._files_done = 0
        self._bytes_done = 0
        self.started.emit(total_files, total_bytes)

    def on_file(self, path: Path, bytes_done: int) -> None:
        self._files_done += 1
        self._bytes_done += bytes_done
        self.progress.emit(self._files_done, self._bytes_done)

    def on_log(self, level: int, message: str) -> None:
        # Logs flow through the logging system -> QtLogHandler, not this reporter, so the
        # log panel stays the single source of truth. Nothing to do here.
        return None

    def on_done(self, result: OperationResult) -> None:
        # Terminal completion lives on Worker (finished/failed), not here: core operations
        # already call on_done themselves as part of the shared events contract, and preview/
        # scan jobs don't. Emitting a signal here would fire it twice for execute/convert/
        # delete jobs. This is a deliberate no-op; see Worker.run.
        return None


class Worker(QThread):
    """Runs a core callable on a dedicated :class:`QThread`.

    Implemented as a ``QThread`` subclass: only :meth:`run` executes on the background
    thread, while the :class:`QtProgressReporter` it drives lives on the thread that created
    it (the UI thread), so every ``on_*`` call queues its signal back to the main thread —
    no widget is ever touched off the UI thread.

    ``fn`` is invoked with the supplied reporter and a :class:`CancelToken` so it can report
    progress and observe cancellation. Its return value (an :class:`OperationResult`) is
    delivered via :attr:`finished`; an exception via :attr:`failed`. These terminal signals
    live on ``Worker`` itself (not the reporter) so completion fires exactly once per job:
    core operations already call ``reporter.on_done(result)`` themselves on success, and
    preview/scan jobs don't, so a reporter-hosted ``finished`` signal would either double-fire
    or never fire depending on the job. ``Worker.run`` is the single place that observes the
    outcome of ``fn`` and reports it, once, regardless of what the callable did internally.
    """

    #: Emitted once on success with the operation's :class:`OperationResult`.
    finished = Signal(object)
    #: Emitted once if the operation raises, carrying the error message.
    failed = Signal(str)

    def __init__(
        self,
        fn: Callable[[QtProgressReporter, CancelToken], OperationResult],
        reporter: QtProgressReporter,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._fn = fn
        self._reporter = reporter
        self._cancel = CancelToken()

    @property
    def reporter(self) -> QtProgressReporter:
        return self._reporter

    def cancel(self) -> None:
        """Request cooperative cancellation; the callable must poll the token."""
        self._cancel.cancel()

    def is_cancelled(self) -> bool:
        return self._cancel.is_cancelled()

    def run(self) -> None:
        try:
            result = self._fn(self._reporter, self._cancel)
        except Exception as exc:
            logger.exception("Worker operation failed")
            self.failed.emit(str(exc))
        else:
            self.finished.emit(result)
