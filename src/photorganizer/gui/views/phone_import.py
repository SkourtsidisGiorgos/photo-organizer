"""The "Import from phone" page of the Import screen.

Finds a phone connected by USB, shows what is new on it by group (camera, screenshots, chats),
and imports the chosen groups. All reading and copying is in :mod:`photorganizer.core.phone` and
runs on a :class:`Worker`.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from photorganizer.core import phone
from photorganizer.core.templates import DEFAULT_TEMPLATE
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.widgets import make_header, mark_variant, polish_table
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

_COLUMNS = ("Import", "New files", "Size", "Imported before", "Goes to")
_KEY_ROLE = int(Qt.ItemDataRole.UserRole) + 1

_HOW_TO = (
    "Connect the phone with a USB cable, unlock it, and choose “File transfer” on it. "
    "Then click “Find photos”."
)
_NO_PHONE = "No phone found. " + _HOW_TO


def _readable(template: str) -> str:
    """``{year}/{month}`` as ``YEAR/MONTH``."""
    return re.sub(r"\{(\w+)[^}]*\}", lambda match: match[1].upper(), template)


class _PageSignals(QObject):
    """Internal signals, also a clean hook for tests."""

    #: Emitted on the UI thread whenever a job has fully settled.
    job_finished = Signal()


class PhoneImportPage:
    """Build it, then read :attr:`widget` to mount it."""

    def __init__(
        self, shell: MainWindow, store: SettingsStore, on_back: Callable[[], None]
    ) -> None:
        self._shell = shell
        self._store = store
        self._worker: Worker | None = None
        self._scan: phone.PhoneScan | None = None
        self._totals = (0, 0)
        self._started = 0.0
        self.signals = _PageSignals()

        self.widget = QWidget()
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)
        root.addWidget(
            make_header(
                "Import from phone",
                "Copies new photos and videos from your phone into the library, and checks every "
                "copy. Nothing on the phone is changed or deleted.",
            )
        )

        library_row = QHBoxLayout()
        self.library_edit = QLineEdit(store.get_str(SettingsKey.LAST_IMPORT_LIBRARY))
        self.library_edit.setPlaceholderText("Library folder, such as the photos folder on drive A")
        self.library_edit.textChanged.connect(self._forget_scan)
        self.browse_btn = QPushButton("Browse…")
        self.browse_btn.clicked.connect(self._browse)
        library_row.addWidget(QLabel("Library:"))
        library_row.addWidget(self.library_edit, 1)
        library_row.addWidget(self.browse_btn)
        root.addLayout(library_row)

        actions = QHBoxLayout()
        self.back_btn = QPushButton("< Back")
        self.back_btn.clicked.connect(on_back)
        self.find_btn = QPushButton("Find photos")
        self.find_btn.clicked.connect(self._on_find)
        self.phone_combo = QComboBox()
        self.phone_combo.setVisible(False)
        self.import_btn = QPushButton("Import")
        mark_variant(self.import_btn, "primary")
        self.import_btn.clicked.connect(self._on_import)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self._on_cancel)
        for button in (self.back_btn, self.find_btn, self.phone_combo, self.import_btn):
            actions.addWidget(button)
        actions.addWidget(self.cancel_btn)
        actions.addStretch(1)
        root.addLayout(actions)

        self.status_label = QLabel(_HOW_TO)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(list(_COLUMNS))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.itemChanged.connect(self._update_import_button)
        polish_table(self.table)
        root.addWidget(self.table, 1)

        self.failed_table = QTableWidget(0, 2)
        self.failed_table.setHorizontalHeaderLabels(["Not imported", "Why"])
        self.failed_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.failed_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        polish_table(self.failed_table)
        self.failed_table.setVisible(False)
        root.addWidget(self.failed_table)
        self._set_running(False)

    # --- Controls ---------------------------------------------------------------------------

    def _browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self.widget, "Select the library folder", self.library_edit.text()
        )
        if chosen:
            self.library_edit.setText(chosen)

    def _library(self) -> Path | None:
        text = self.library_edit.text().strip()
        if not text or not Path(text).is_dir():
            self.status_label.setText(
                "Choose your library folder first."
                if not text
                else f"The library folder isn't there. Is the drive connected? {text}"
            )
            return None
        self._store.set(SettingsKey.LAST_IMPORT_LIBRARY, text)
        return Path(text)

    def _forget_scan(self, *_args: object) -> None:
        """What is new depends on the library, so another one needs a new look at the phone."""
        self._scan = None
        self.table.setRowCount(0)
        self._update_import_button()

    def chosen_groups(self) -> list[str]:
        """The keys of the ticked groups."""
        rows = (self.table.item(row, 0) for row in range(self.table.rowCount()))
        return [
            str(item.data(_KEY_ROLE))
            for item in rows
            if item is not None and item.checkState() == Qt.CheckState.Checked
        ]

    def _update_import_button(self, *_args: object) -> None:
        chosen = self.chosen_groups()
        groups = [g for g in (self._scan.groups if self._scan else []) if g.group.key in chosen]
        count = sum(len(g.new) for g in groups)
        size = humanize.naturalsize(sum(g.new_bytes for g in groups))
        self.import_btn.setText(f"Import {count} file(s), {size}" if count else "Import")
        self.import_btn.setEnabled(count > 0 and self._worker is None)

    def _set_running(self, running: bool) -> None:
        for control in (self.find_btn, self.library_edit, self.browse_btn, self.phone_combo):
            control.setEnabled(not running)
        self.back_btn.setEnabled(not running)
        self.table.setEnabled(not running)
        self.cancel_btn.setEnabled(running)
        self._update_import_button()

    # --- Find -------------------------------------------------------------------------------

    def _on_find(self) -> None:
        library = self._library()
        if library is None:
            return
        self._forget_scan()
        self.failed_table.setVisible(False)
        self.status_label.setText("Looking for a phone…")
        wanted = self.phone_combo.currentData()
        phones: list[phone.Phone] = []
        scans: list[phone.PhoneScan] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            phones.extend(phone.find_phones())
            if phones:
                chosen = next((p for p in phones if p.uri == wanted), phones[0])
                scans.append(phone.scan_phone(chosen, library, reporter=rep, is_cancelled=cancel))
            return OperationResult(processed=len(phones))

        def on_done(_result: object) -> None:
            self._show_phones(phones, scans[0].phone if scans else None)
            if not scans:
                self.status_label.setText(_NO_PHONE)
            elif not scans[0].complete:
                self.status_label.setText("Stopped before the end. Click “Find photos” to restart.")
            else:
                self._show_scan(scans[0])
            self._finish_worker("Done")

        self._start_worker(job, on_done, "Reading the phone…")
        self.status_label.setText(
            "Reading the list of files on the phone. With thousands of photos this takes a minute "
            "or two. Keep the phone unlocked."
        )

    def _show_phones(self, phones: list[phone.Phone], current: phone.Phone | None) -> None:
        self.phone_combo.clear()
        for found in phones:
            self.phone_combo.addItem(found.name, found.uri)
            if found == current:
                self.phone_combo.setCurrentIndex(self.phone_combo.count() - 1)
        self.phone_combo.setVisible(len(phones) > 1)

    def _show_scan(self, scan: phone.PhoneScan) -> None:
        self._scan = scan
        template = self._store.get_str(SettingsKey.ORGANIZE_TEMPLATE) or DEFAULT_TEMPLATE
        self.table.setRowCount(len(scan.groups))
        for row, found in enumerate(scan.groups):
            check = QTableWidgetItem(found.group.label)
            check.setData(_KEY_ROLE, found.group.key)
            if found.new:
                check.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                check.setCheckState(
                    Qt.CheckState.Checked if found.group.suggested else Qt.CheckState.Unchecked
                )
            cells = (
                f"{len(found.new):,}",
                humanize.naturalsize(found.new_bytes) if found.new else "—",
                f"{found.imported_before:,}",
                _readable(found.group.template or template),
            )
            self.table.setItem(row, 0, check)
            for column, text in enumerate(cells, start=1):
                self.table.setItem(row, column, QTableWidgetItem(text))
        new = sum(len(g.new) for g in scan.groups)
        if not scan.groups:
            text = f"No photos or videos found on {scan.phone.name}."
        elif not new:
            text = f"Nothing new on {scan.phone.name}: everything was imported before."
        else:
            text = f"{new:,} new file(s) on {scan.phone.name}. Tick what you want to import."
        self.status_label.setText(text)

    # --- Import -----------------------------------------------------------------------------

    def _on_import(self) -> None:
        scan, groups = self._scan, self.chosen_groups()
        if scan is None or not groups or self._worker is not None:
            return
        template = self._store.get_str(SettingsKey.ORGANIZE_TEMPLATE) or DEFAULT_TEMPLATE
        pair_companions = self._store.get_bool(SettingsKey.PAIR_COMPANIONS)
        results: list[phone.PhoneImportResult] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            result = phone.import_from_phone(
                scan,
                groups,
                template=template,
                pair_companions=pair_companions,
                reporter=rep,
                is_cancelled=cancel,
            )
            results.append(result)
            return OperationResult(processed=result.imported, failed=len(result.failed))

        def on_done(_result: object) -> None:
            self._forget_scan()  # what was new isn't any more
            self._show_result(results[0])
            self._finish_worker("Done")

        self._started = time.monotonic()
        self._start_worker(job, on_done, "Importing from the phone…")
        self.status_label.setText("Starting. Keep the phone unlocked and connected.")

    def _show_result(self, result: phone.PhoneImportResult) -> None:
        parts = [f"Imported {result.imported:,} file(s)"]
        if result.already_in_library:
            parts.append(f"{result.already_in_library:,} were already in the library")
        if result.failed:
            parts.append(f"{len(result.failed):,} failed")
        text = ", ".join(parts) + "."
        if result.stopped:
            text += f" ⚠ {result.stopped}"
        elif result.cancelled:
            text += " Stopped early. Click “Find photos” to continue with the rest."
        elif result.failed:
            text += " Click “Find photos” to try those again."
        else:
            text += (
                " Now sync your other drive, and keep the photos on the phone until that is done."
            )
        self.status_label.setText(text)
        self.failed_table.setRowCount(len(result.failed))
        for row, (path, why) in enumerate(sorted(result.failed.items())):
            self.failed_table.setItem(row, 0, QTableWidgetItem(path))
            self.failed_table.setItem(row, 1, QTableWidgetItem(why))
        self.failed_table.setVisible(bool(result.failed))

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
            self.status_label.setText("Everything is off the phone. Adding the last files…")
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
        self.status_label.setText(text + ". Keep the phone unlocked and connected.")

    def _on_failed(self, message: str) -> None:
        self.status_label.setText(message)
        logger.error("Phone import failed: %s", message)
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
