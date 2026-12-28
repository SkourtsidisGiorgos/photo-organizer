"""The main window's frame: a ``QMainWindow`` that closes safely while a job is running."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QMainWindow, QMessageBox

from photorganizer.gui.workers import running_workers

_POLL_MS = 50


class AppWindow(QMainWindow):
    """Asks before closing mid-job, then stops the job and closes once it has really ended.

    Destroying a running thread aborts the process, so the window stays up until the current
    step (at most one file) is finished or undone.
    """

    def __init__(self) -> None:
        super().__init__()
        #: Replaceable confirm hook: returns True to stop the running job and close.
        self.confirm_close: Callable[[], bool] = self._confirm_close_dialog
        #: Called when the window really closes, to save where it is.
        self.about_to_close: Callable[[], None] = lambda: None
        self._closing = False
        self._close_timer = QTimer(self)
        self._close_timer.setInterval(_POLL_MS)
        self._close_timer.timeout.connect(self._close_when_idle)

    def closeEvent(self, event: QCloseEvent) -> None:
        jobs = running_workers()
        if not jobs:
            self._close_timer.stop()
            self.about_to_close()
            super().closeEvent(event)
            return
        event.ignore()
        if self._closing:
            return
        if any(not job.background for job in jobs) and not self.confirm_close():
            return
        self._closing = True
        self.statusBar().showMessage("Stopping the running job, then closing…")
        self._close_when_idle()
        self._close_timer.start()

    def _close_when_idle(self) -> None:
        # Cancel again each time: a finishing job may start another (a refresh, thumbnails).
        jobs = running_workers()
        for job in jobs:
            job.cancel()
        if not jobs:
            self.close()

    def _confirm_close_dialog(self) -> bool:
        reply = QMessageBox.question(
            self,
            "A job is still running",
            "Stop it and close? Files that are already done stay done, and nothing is left "
            "half-written.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes
