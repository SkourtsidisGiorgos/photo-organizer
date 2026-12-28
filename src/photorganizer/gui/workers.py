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

import contextlib
import logging
import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal
from shiboken6 import isValid

from photorganizer.awake import keep_awake
from photorganizer.models import OperationResult

logger = logging.getLogger(__name__)

#: Every started worker whose result has not been delivered yet. Holding them here keeps a
#: ``QThread`` from being destroyed while its thread still runs, which aborts the process.
_live_workers: set[Worker] = set()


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

    # Not Signal(int, int): that is a 32-bit int, and overflows beyond 2 GB.
    #: Emitted once at the start with ``(total_files, total_bytes)``.
    started = Signal(object, object)
    #: Emitted after each file with cumulative ``(files_done, bytes_done)``.
    progress = Signal(object, object)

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
        *,
        background: bool = False,
    ) -> None:
        super().__init__(parent)
        #: Work nobody would miss (thumbnails), so closing the window doesn't ask about it.
        self.background = background
        self._fn = fn
        self._reporter = reporter
        self._cancel = CancelToken()

    @property
    def reporter(self) -> QtProgressReporter:
        return self._reporter

    def deliver_to(
        self,
        owner: QObject,
        on_done: Callable[[object], None],
        on_failed: Callable[[str], None],
        *,
        on_started: Callable[[int, int], None] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> None:
        """Connect the job's signals to slots that use ``owner`` (a view's widget).

        A job can outlive the widget that started it. Its result is dropped then, instead of
        being written into a widget that no longer exists.
        """

        def deliver_done(result: object) -> None:
            self._settle()
            if isValid(owner):
                on_done(result)

        def deliver_failed(message: str) -> None:
            self._settle()
            if isValid(owner):
                on_failed(message)

        self.finished.connect(deliver_done)
        self.failed.connect(deliver_failed)
        if on_started is not None:
            started_slot = on_started
            self._reporter.started.connect(
                lambda files, size: started_slot(files, size) if isValid(owner) else None
            )
        if on_progress is not None:
            progress_slot = on_progress
            self._reporter.progress.connect(
                lambda files, size: progress_slot(files, size) if isValid(owner) else None
            )

    def _settle(self) -> None:
        """Wait for the thread to end. It has already emitted its result, so this is instant."""
        self.wait()
        _live_workers.discard(self)

    def start(self, priority: QThread.Priority = QThread.Priority.InheritPriority) -> None:
        _live_workers.add(self)
        super().start(priority)

    def cancel(self) -> None:
        """Request cooperative cancellation; the callable must poll the token."""
        self._cancel.cancel()

    def is_cancelled(self) -> bool:
        return self._cancel.is_cancelled()

    def run(self) -> None:
        # Copying to a second drive can take hours, and nobody touches the computer meanwhile.
        awake = contextlib.nullcontext() if self.background else keep_awake("Working on photos")
        try:
            with awake:
                result = self._fn(self._reporter, self._cancel)
        except Exception as exc:
            # The view shows the message; the traceback is for the log file only.
            logger.info("Worker operation failed", exc_info=True)
            self.failed.emit(str(exc))
        else:
            self.finished.emit(result)


def running_workers() -> list[Worker]:
    """Workers whose thread is still running."""
    return [w for w in _live_workers if w.isRunning()]


def stop_all_workers() -> None:
    """Cancel every worker and block until their threads have ended."""
    for worker in list(_live_workers):
        worker.cancel()
    for worker in list(_live_workers):
        worker.wait()
    _live_workers.clear()
