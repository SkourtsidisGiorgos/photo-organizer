"""The History page: what was done with the photos, newest first.

Reads the lines that :mod:`photorganizer.core.history` keeps on the drives, whenever the page is
opened. Drives that aren't connected can't be read, so their lines are missing then.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from photorganizer.core import care, history
from photorganizer.core.history import Event
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.widgets import make_header, polish_table
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

NOT_CONNECTED = "Connect a drive with your photos to see its history."
NOTHING_YET = "Nothing here yet. From now on, every backup, import and deletion gets a line."


class HistoryView:
    """The History screen. Read :attr:`widget` to mount it."""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        self._shell = shell
        self._store = store
        self._worker: Worker | None = None
        self._again = False
        self.widget = QWidget()
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)
        root.addWidget(
            make_header(
                "History",
                "What was done with your photos. It is saved on both drives, with the photos.",
            )
        )
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["When", "What happened"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        polish_table(self.table)
        self.table.setWordWrap(True)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        root.addWidget(self.table, 1)

        row = QHBoxLayout()
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.refresh)
        row.addWidget(self.status_label, 1)
        row.addWidget(self.refresh_btn)
        root.addLayout(row)
        shell.stack.currentChanged.connect(self._on_page_changed)

    def _on_page_changed(self, _index: int) -> None:
        if self._shell.stack.currentWidget() is self.widget:
            self.refresh()

    def refresh(self) -> None:
        """Read the history of the connected drives in the background, then show it."""
        if self._worker is not None:
            self._again = True
            return
        keys = (SettingsKey.LAST_SYNC_ROOT_A, SettingsKey.LAST_SYNC_ROOT_B)
        wanted = [self._store.get_str(key) for key in keys]
        roots: list[Path] = []
        events: list[Event] = []

        def job(_reporter: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
            places = [Path(place) for place in care.locate(wanted, []) if place]
            roots.extend(place for place in places if place.is_dir())
            events.extend(history.read(*roots))
            return OperationResult()

        def done(_result: object) -> None:
            self._finish()
            self._show(roots, events)

        def failed(message: str) -> None:
            self._finish()
            logger.error("History: %s", message)
            self.status_label.setText(f"⚠ {message}")

        self._worker = Worker(job, QtProgressReporter(), background=True)
        self._worker.deliver_to(self.widget, done, failed)
        self._worker.start()

    def _finish(self) -> None:
        self._worker = None
        if self._again:
            self._again = False
            self.refresh()

    def _show(self, roots: list[Path], events: list[Event]) -> None:
        self.table.setRowCount(len(events))
        for row, event in enumerate(events):
            when = event.at.astimezone().strftime("%Y-%m-%d %H:%M")
            self.table.setItem(row, 0, QTableWidgetItem(when))
            text = f"⚠ {event.text}" if event.problem else event.text
            self.table.setItem(row, 1, QTableWidgetItem(text))
        if not roots:
            self.status_label.setText(NOT_CONNECTED)
        elif not events:
            self.status_label.setText(NOTHING_YET)
        else:
            self.status_label.setText(f"Read from {history.names(*roots)}.")
