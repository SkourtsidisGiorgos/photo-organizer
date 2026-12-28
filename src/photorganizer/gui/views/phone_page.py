"""What the two phone pages of the Import screen share: finding a phone and running jobs."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from photorganizer.core import phone
from photorganizer.gui.views.settings import SettingsStore
from photorganizer.gui.widgets import polish_table
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

KEY_ROLE = int(Qt.ItemDataRole.UserRole) + 1


class PageSignals(QObject):
    """Internal signals, also a clean hook for tests."""

    #: Emitted on the UI thread whenever a job has fully settled.
    job_finished = Signal()


def make_table(columns: tuple[str, ...]) -> QTableWidget:
    """An empty table that only shows things."""
    table = QTableWidget(0, len(columns))
    table.setHorizontalHeaderLabels(list(columns))
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    polish_table(table)
    return table


def fill_reasons(table: QTableWidget, reasons: dict[str, str]) -> None:
    """Show ``{file: why}`` in a table with two columns, or hide it if there is nothing."""
    table.setRowCount(len(reasons))
    for row, (path, why) in enumerate(sorted(reasons.items())):
        table.setItem(row, 0, QTableWidgetItem(path))
        table.setItem(row, 1, QTableWidgetItem(why))
    table.setVisible(bool(reasons))


def ticked(table: QTableWidget) -> list[str]:
    """The keys (see :data:`KEY_ROLE`) of the ticked rows."""
    rows = (table.item(row, 0) for row in range(table.rowCount()))
    return [
        str(item.data(KEY_ROLE))
        for item in rows
        if item is not None and item.checkState() == Qt.CheckState.Checked
    ]


class PhonePage:
    """Base of the phone pages. Subclasses build :attr:`widget` out of these parts."""

    #: What the job is called in the log when it fails.
    _job_name = "Phone job"
    #: Shown when every file was handled but the job isn't over yet.
    _almost_done = "Almost done…"
    #: Added to the progress while the job runs.
    _hint = " Keep the phone unlocked and connected."

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        self._shell = shell
        self._store = store
        self._worker: Worker | None = None
        self._totals = (0, 0)
        self._started = 0.0
        self.signals = PageSignals()
        self.widget = QWidget()
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.phone_combo = QComboBox()
        self.phone_combo.setVisible(False)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self._on_cancel)

    def _set_running(self, running: bool) -> None:
        raise NotImplementedError

    def _show_phones(self, phones: list[phone.Phone], current: phone.Phone | None) -> None:
        self.phone_combo.clear()
        for found in phones:
            self.phone_combo.addItem(found.name, found.uri)
            if found == current:
                self.phone_combo.setCurrentIndex(self.phone_combo.count() - 1)
        self.phone_combo.setVisible(len(phones) > 1)

    # --- Worker lifecycle -------------------------------------------------------------------

    def _start_worker(
        self,
        job: Callable[[QtProgressReporter, CancelToken], OperationResult],
        on_done: Callable[[object], None],
        status: str,
    ) -> None:
        worker = Worker(job, QtProgressReporter())
        self._worker = worker
        worker.deliver_to(
            self.widget,
            on_done,
            self._on_failed,
            on_started=self._on_started,
            on_progress=self._on_progress,
        )
        self._shell.set_status(status)
        self._set_running(True)
        worker.start()

    def _on_started(self, total_files: int, total_bytes: int) -> None:
        self._totals = (total_files, total_bytes)
        self._shell.set_progress(0, max(total_files, 1))

    def _on_progress(self, files_done: int, bytes_done: int) -> None:
        files, size = self._totals
        self._shell.set_progress(files_done, max(files, 1))
        if files_done >= files:
            self.status_label.setText(self._almost_done)
            return
        seconds = time.monotonic() - self._started
        text = (
            f"{files_done:,} of {files:,} files, {humanize.naturalsize(bytes_done)} of "
            f"{humanize.naturalsize(size)}"
        )
        if seconds > 5 and bytes_done:
            speed = bytes_done / seconds
            left = humanize.naturaldelta((size - bytes_done) / speed)
            text += f", {humanize.naturalsize(speed)}/s, about {left} left"
        self.status_label.setText(f"{text}.{self._hint}")

    def _on_failed(self, message: str) -> None:
        self.status_label.setText(message)
        logger.error("%s failed: %s", self._job_name, message)
        self._finish_worker("Failed")

    def _finish_worker(self, status: str) -> None:
        cancelled = self._worker is not None and self._worker.is_cancelled()
        self._worker = None
        self._shell.clear_progress()
        self._shell.set_status("Cancelled" if cancelled else status)
        self._set_running(False)
        self.signals.job_finished.emit()

    def _on_cancel(self) -> None:
        if self._worker is not None:
            self._shell.set_status("Cancelling…")
            self.status_label.setText("Stopping…")
            self._worker.cancel()
