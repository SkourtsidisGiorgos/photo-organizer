"""The "Import from phone" page of the Import screen.

Finds a phone connected by USB, shows what is new on it by group (camera, screenshots, chats),
and imports the chosen groups. All reading and copying is in :mod:`photorganizer.core.phone` and
runs on a :class:`Worker`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
)

from photorganizer.core import phone
from photorganizer.core.templates import DEFAULT_TEMPLATE
from photorganizer.gui.views.phone_page import KEY_ROLE, PhonePage, fill_reasons, make_table, ticked
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.widgets import make_header, mark_variant
from photorganizer.gui.workers import CancelToken, QtProgressReporter
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow

_COLUMNS = ("Import", "New files", "Size", "Imported before", "Goes to")

HOW_TO = (
    "Connect the phone with a USB cable, unlock it, and choose “File transfer” on it. "
    "Then click “Find photos”."
)
NO_PHONE = "No phone found. " + HOW_TO


def _readable(template: str) -> str:
    """``{year}/{month}`` as ``YEAR/MONTH``."""
    return re.sub(r"\{(\w+)[^}]*\}", lambda match: match[1].upper(), template)


class PhoneImportPage(PhonePage):
    """Build it, then read :attr:`widget` to mount it."""

    _job_name = "Phone import"
    _almost_done = "Everything is off the phone. Adding the last files…"

    def __init__(
        self,
        shell: MainWindow,
        store: SettingsStore,
        on_back: Callable[[], None],
        on_free_space: Callable[[], None],
    ) -> None:
        super().__init__(shell, store)
        self._scan: phone.PhoneScan | None = None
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
        self.import_btn = QPushButton("Import")
        mark_variant(self.import_btn, "primary")
        self.import_btn.clicked.connect(self._on_import)
        self.space_btn = QPushButton("Free up phone space…")
        self.space_btn.setToolTip("Delete photos from the phone that are safely on both drives")
        self.space_btn.clicked.connect(on_free_space)
        for button in (self.back_btn, self.find_btn, self.phone_combo, self.import_btn):
            actions.addWidget(button)
        actions.addWidget(self.cancel_btn)
        actions.addStretch(1)
        actions.addWidget(self.space_btn)
        root.addLayout(actions)

        self.status_label.setText(HOW_TO)
        root.addWidget(self.status_label)

        self.table = make_table(_COLUMNS)
        self.table.itemChanged.connect(self._update_import_button)
        root.addWidget(self.table, 1)

        self.failed_table = make_table(("Not imported", "Why"))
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
        return ticked(self.table)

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
        self.space_btn.setEnabled(not running)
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
                self.status_label.setText(NO_PHONE)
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

    def _show_scan(self, scan: phone.PhoneScan) -> None:
        self._scan = scan
        template = self._store.get_str(SettingsKey.ORGANIZE_TEMPLATE) or DEFAULT_TEMPLATE
        self.table.setRowCount(len(scan.groups))
        for row, found in enumerate(scan.groups):
            check = QTableWidgetItem(found.group.label)
            check.setData(KEY_ROLE, found.group.key)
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
                " Now sync your other drive. After that, “Free up phone space” can delete them "
                "from the phone."
            )
        self.status_label.setText(text)
        fill_reasons(self.failed_table, result.failed)
