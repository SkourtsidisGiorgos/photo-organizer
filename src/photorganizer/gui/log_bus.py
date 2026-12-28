"""Bridge from the ``logging`` system to a Qt signal.

This is the structural fix for the legacy "logs don't appear" bug. The old GUI redirected
``sys.stdout`` from background threads to capture worker output, which raced and dropped
records. Here we attach a :class:`logging.Handler` to the package logger that, on every
record, *emits a Qt signal* instead of touching any widget. Qt delivers that signal to the
main thread via a queued connection, so the log panel can be updated safely from any thread
— including ``QThread`` workers — without locks or stdout tricks.

Wire it up with::

    handler = QtLogHandler()
    configure_logging(extra_handlers=[handler])
    handler.bridge.record.connect(window.append_log)
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QObject, Signal


class _LogBridge(QObject):
    """A tiny ``QObject`` carrying the Qt signal a plain handler cannot define itself.

    ``logging.Handler`` is not a ``QObject`` and cannot host Qt signals, so the handler
    delegates emission to this bridge.
    """

    #: Emitted for every log record: ``(formatted_message, levelno)``.
    record = Signal(str, int)
    #: Emitted for warnings and errors as well, with the bare message.
    warning = Signal(str)


class QtLogHandler(logging.Handler):
    """A logging handler that re-publishes records as a thread-safe Qt signal.

    The handler never touches widgets. It formats the record and emits
    :attr:`_LogBridge.record`; the main window connects that signal (a queued connection
    when the record originates off the UI thread) to append to the log panel.
    """

    def __init__(self, level: int = logging.NOTSET) -> None:
        super().__init__(level)
        self.bridge = _LogBridge()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            self.bridge.record.emit(message, record.levelno)
            if record.levelno >= logging.WARNING:
                self.bridge.warning.emit(record.getMessage())
        except Exception:
            self.handleError(record)
