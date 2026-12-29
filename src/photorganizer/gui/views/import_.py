"""Import view — pull new media from a phone/camera/SD card into the library (prompt 04).

Mirrors the wiring pattern of the other views: :func:`~photorganizer.core.importer.plan_import`
and :func:`~photorganizer.core.importer.execute_import` run on a :class:`Worker`, never on the
UI thread. Scan hashes the source (the slow, honest phase — progress tracks bytes) and shows a
preview table with one row per source file: filename, taken date (flagged when low-confidence),
destination folder, and classification. Import only ever copies the ``new`` rows; the source is
never written to. The result says whether the card may be formatted, and lists every file on it
that is not in the library.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import QObject, Signal

from photorganizer.core.importer import (
    FailedImport,
    ImportPlan,
    ImportPlanItem,
    ImportResult,
    execute_import,
    is_source_fully_imported,
    plan_import,
)
from photorganizer.core.scan import describe_types
from photorganizer.core.templates import DEFAULT_TEMPLATE
from photorganizer.gui.views.settings import SettingsKey, SettingsStore, follow_library
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import DuplicatePolicy, OperationResult

if TYPE_CHECKING:
    from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QWidget

    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

_PREVIEW_COLUMNS = ("Source", "Taken", "Destination", "Status")

_STATUS_LABELS: dict[str, str] = {
    "new": "New",
    "already_imported": "Already in library",
    "duplicate_in_source": "Duplicate on source",
}

_DUPLICATE_CHOICES: tuple[tuple[str, DuplicatePolicy], ...] = (
    ("Rename on conflict", DuplicatePolicy.RENAME),
    ("Skip duplicates", DuplicatePolicy.SKIP),
    ("Replace existing", DuplicatePolicy.REPLACE),
)

#: How many recent source paths to remember.
_MAX_RECENT_SOURCES = 8


class _ViewSignals(QObject):
    """Internal signals for the Import view (also a clean hook for tests)."""

    #: Emitted on the UI thread whenever a Scan/Import job has fully settled.
    job_finished = Signal()


class ImportView:
    """The Import screen. Build it, then read :attr:`widget` to mount it in the shell."""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        from PySide6.QtWidgets import (
            QAbstractItemView,
            QComboBox,
            QGroupBox,
            QHBoxLayout,
            QHeaderView,
            QLabel,
            QLineEdit,
            QPushButton,
            QStackedWidget,
            QTableWidget,
            QVBoxLayout,
            QWidget,
        )

        self._shell = shell
        self._store = store
        self._worker: Worker | None = None
        self._total_files = 0
        self._plan: ImportPlan | None = None
        self.signals = _ViewSignals()

        from photorganizer.gui.widgets import (
            fit_columns,
            make_header,
            mark_variant,
            polish_table,
            say_when_empty,
        )

        folder_page = QWidget()
        root = QVBoxLayout(folder_page)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        root.addWidget(
            make_header(
                "Import",
                "Copies new photos and videos from a phone, camera, or SD card into your library. "
                "What you have already is skipped, whatever its name. The source stays as it is.",
            )
        )

        phone_row = QHBoxLayout()
        self.phone_btn = QPushButton("Import from phone…")
        self.phone_btn.setToolTip("Copy new photos straight from a phone connected by USB")
        self.phone_btn.clicked.connect(self._open_phone_page)
        phone_row.addWidget(self.phone_btn)
        phone_row.addWidget(QLabel("or choose a folder, camera, or SD card below."))
        phone_row.addStretch(1)
        root.addLayout(phone_row)

        # --- Source / library pickers -----------------------------------------------------
        paths_box = QGroupBox("Folders")
        paths_layout = QVBoxLayout(paths_box)

        last_source = store.get_str(SettingsKey.LAST_IMPORT_SOURCE)
        self.source_edit = QLineEdit(last_source)
        self.source_edit.setPlaceholderText("Source folder (phone transfer, SD card, downloads)")
        source_browse = QPushButton("Browse…")
        source_browse.clicked.connect(lambda: self._browse(self.source_edit))
        paths_layout.addLayout(self._labeled_row("From:", self.source_edit, source_browse))

        self.recent_combo = QComboBox()
        self.recent_combo.addItem("Recent sources…", "")
        for path in store.get_list(SettingsKey.RECENT_IMPORT_SOURCES):
            self.recent_combo.addItem(path, path)
        self.recent_combo.currentIndexChanged.connect(self._on_recent_selected)
        self.recent_combo.setVisible(self.recent_combo.count() > 1)
        paths_layout.addWidget(self.recent_combo)

        self.library_edit = QLineEdit(
            store.get_str(SettingsKey.LAST_IMPORT_LIBRARY)
            or store.get_str(SettingsKey.LAST_ORGANIZE_DEST)
        )
        self.library_edit.setPlaceholderText("The folder with your photos")
        find = functools.partial(store.library, SettingsKey.LAST_IMPORT_LIBRARY)
        follow_library(shell, "Import", self.library_edit, find)
        library_browse = QPushButton("Browse…")
        library_browse.clicked.connect(lambda: self._browse(self.library_edit))
        paths_layout.addLayout(self._labeled_row("To library:", self.library_edit, library_browse))

        root.addWidget(paths_box)

        # --- Options -----------------------------------------------------------------------
        options_box = QGroupBox("Options")
        options_layout = QHBoxLayout(options_box)

        self.duplicate_combo = QComboBox()
        for label, policy in _DUPLICATE_CHOICES:
            self.duplicate_combo.addItem(label, policy)
        self._select_policy(store.get_str(SettingsKey.IMPORT_DUPLICATE_POLICY))

        options_layout.addWidget(QLabel("If a different file has the same name:"))
        options_layout.addWidget(self.duplicate_combo)
        options_layout.addStretch(1)
        root.addWidget(options_box)

        # --- Action buttons ------------------------------------------------------------------
        actions = QHBoxLayout()
        self.scan_btn = QPushButton("Scan")
        self.scan_btn.setToolTip("Hash the source and classify every file — never writes")
        self.scan_btn.clicked.connect(self._on_scan)
        self.import_btn = QPushButton("Import")
        mark_variant(self.import_btn, "primary")
        self.import_btn.setToolTip("Copy new files into the library")
        self.import_btn.setEnabled(False)
        self.import_btn.clicked.connect(self._on_import)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._on_cancel)
        actions.addWidget(self.scan_btn)
        actions.addWidget(self.import_btn)
        actions.addWidget(self.cancel_btn)
        actions.addStretch(1)
        root.addLayout(actions)

        # --- Preview table -------------------------------------------------------------------
        self.table = QTableWidget(0, len(_PREVIEW_COLUMNS))
        self.table.setHorizontalHeaderLabels(list(_PREVIEW_COLUMNS))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        polish_table(self.table)
        fit_columns(self.table, 0, 2)
        self.table.setMinimumHeight(160)
        say_when_empty(self.table, "Press Scan to see what is new. Nothing is copied by a scan.")
        root.addWidget(self.table, 1)

        # --- Summary + failures --------------------------------------------------------------
        summary_box = QGroupBox("Result")
        summary_layout = QVBoxLayout(summary_box)
        self.summary_label = QLabel("No scan yet.")
        self.summary_label.setWordWrap(True)
        summary_layout.addWidget(self.summary_label)

        self.failed_list = QTableWidget(0, 2)
        self.failed_list.setHorizontalHeaderLabels(["Not in the library", "Why"])
        self.failed_list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.failed_list.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        polish_table(self.failed_list)
        self.failed_list.setVisible(False)
        summary_layout.addWidget(self.failed_list)

        root.addWidget(summary_box)

        from photorganizer.gui.views.phone_import import PhoneImportPage
        from photorganizer.gui.views.phone_space import PhoneSpacePage

        self.phone_page = PhoneImportPage(
            shell, store, self._close_phone_page, self._open_space_page
        )
        self.space_page = PhoneSpacePage(shell, store, lambda: self.pages.setCurrentIndex(1))
        self.pages = QStackedWidget()
        self.pages.addWidget(folder_page)
        self.pages.addWidget(self.phone_page.widget)
        self.pages.addWidget(self.space_page.widget)
        self.widget: QWidget = self.pages

        # A plan is only good for the folders and options it was made with.
        self.source_edit.textChanged.connect(self._forget_plan)
        self.library_edit.textChanged.connect(self._forget_plan)
        self.duplicate_combo.currentIndexChanged.connect(self._forget_plan)

    # --- Phone page -----------------------------------------------------------------------

    def _open_phone_page(self) -> None:
        if library := self.library_edit.text().strip():
            self.phone_page.library_edit.setText(library)
        self.pages.setCurrentIndex(1)

    def _open_space_page(self) -> None:
        self.space_page.set_library(self.phone_page.library_edit.text().strip())
        self.pages.setCurrentIndex(2)

    def _close_phone_page(self) -> None:
        if library := self.phone_page.library_edit.text().strip():
            self.library_edit.setText(library)
        self.pages.setCurrentIndex(0)

    # --- UI helpers -----------------------------------------------------------------------

    def _labeled_row(self, label: str, edit: QWidget, button: QWidget) -> QHBoxLayout:
        from PySide6.QtWidgets import QHBoxLayout, QLabel

        row = QHBoxLayout()
        tag = QLabel(label)
        tag.setMinimumWidth(70)
        row.addWidget(tag)
        row.addWidget(edit, 1)
        row.addWidget(button)
        return row

    def _browse(self, edit: QLineEdit) -> None:
        from PySide6.QtWidgets import QFileDialog

        chosen = QFileDialog.getExistingDirectory(self.widget, "Select folder", edit.text())
        if chosen:
            edit.setText(chosen)

    def _on_recent_selected(self) -> None:
        path = self.recent_combo.currentData()
        if path:
            self.source_edit.setText(path)

    def _select_policy(self, value: str) -> None:
        for i in range(self.duplicate_combo.count()):
            data = self.duplicate_combo.itemData(i)
            if isinstance(data, DuplicatePolicy) and data.value == value:
                self.duplicate_combo.setCurrentIndex(i)
                return

    def _remember_source(self, source: str) -> None:
        recent = [p for p in self._store.get_list(SettingsKey.RECENT_IMPORT_SOURCES) if p != source]
        recent.insert(0, source)
        self._store.set(SettingsKey.RECENT_IMPORT_SOURCES, recent[:_MAX_RECENT_SOURCES])

    def _set_running(self, running: bool) -> None:
        self.scan_btn.setEnabled(not running)
        self.import_btn.setEnabled(
            not running and self._plan is not None and bool(self._plan.new_items)
        )
        self.cancel_btn.setEnabled(running)
        for control in (
            self.source_edit,
            self.library_edit,
            self.recent_combo,
            self.duplicate_combo,
            self.phone_btn,
        ):
            control.setEnabled(not running)

    def _forget_plan(self) -> None:
        self._plan = None
        self.import_btn.setEnabled(False)

    # --- Scan -------------------------------------------------------------------------------

    def _build_paths(self) -> tuple[Path, Path] | None:
        source_text = self.source_edit.text().strip()
        library_text = self.library_edit.text().strip()
        if not source_text or not library_text:
            logger.warning("Select both a source and a library folder first.")
            return None
        source = Path(source_text)
        library = Path(library_text)
        if not source.is_dir():
            logger.warning("Source folder does not exist: %s", source_text)
            return None
        return source, library

    def _on_scan(self) -> None:
        paths = self._build_paths()
        if paths is None:
            return
        source, library = paths
        policy = self.duplicate_combo.currentData()
        assert isinstance(policy, DuplicatePolicy)

        self._store.update(
            {
                SettingsKey.LAST_IMPORT_SOURCE: str(source),
                SettingsKey.LAST_IMPORT_LIBRARY: str(library),
                SettingsKey.IMPORT_DUPLICATE_POLICY: policy.value,
            }
        )
        self._remember_source(str(source))

        logger.info("Scanning %s against library %s…", source, library)
        self._shell.set_status("Scanning…")

        template = self._store.get_str(SettingsKey.ORGANIZE_TEMPLATE) or DEFAULT_TEMPLATE
        pair_companions = self._store.get_bool(SettingsKey.PAIR_COMPANIONS)
        captured: list[ImportPlan] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            imp_plan = plan_import(
                source,
                library,
                duplicate_policy=policy,
                template=template,
                pair_companions=pair_companions,
                progress=rep,
                is_cancelled=cancel,
            )
            captured.append(imp_plan)
            return OperationResult(processed=len(imp_plan.items))

        def on_done(_result: object) -> None:
            self._set_plan(captured[0])
            self._shell.set_status("Scan complete")
            self._finish_worker()

        self._start_worker(job, on_done, drive_progress=True)

    def _set_plan(self, imp_plan: ImportPlan) -> None:
        self._show_not_imported(imp_plan, [])
        self._fill_table(imp_plan.items)
        if not imp_plan.complete:
            self._forget_plan()
            self.summary_label.setText("The scan was stopped before the end. Scan again to import.")
            return
        self._plan = imp_plan

        if not imp_plan.items:
            self.summary_label.setText(
                "No supported photos or videos found in this source."
                + self._left_behind_note(imp_plan)
            )
            return
        self._update_summary(imp_plan)

    def _fill_table(self, items: list[ImportPlanItem]) -> None:
        from PySide6.QtWidgets import QTableWidgetItem

        from photorganizer.gui.widgets import date_note

        self.table.setRowCount(len(items))
        for row, item in enumerate(items):
            taken = item.taken.strftime("%Y-%m-%d %H:%M:%S") + date_note(item.date_source)
            dest_text = self._destination_text(item)
            cells = (
                item.source.name,
                taken,
                dest_text,
                _STATUS_LABELS[item.classification],
            )
            for col, text in enumerate(cells):
                self.table.setItem(row, col, QTableWidgetItem(text))

    def _update_summary(self, imp_plan: ImportPlan) -> None:
        counts = imp_plan.counts
        self.summary_label.setText(
            f"{counts['new']} new ({humanize.naturalsize(imp_plan.new_bytes)}) · "
            f"{counts['already_imported']} already in library · "
            f"{counts['duplicate_in_source']} duplicate(s) on source."
            + (
                " Everything on the source is already in the library."
                if is_source_fully_imported(imp_plan, ImportResult())
                else self._left_behind_note(imp_plan)
            )
        )

    def _destination_text(self, item: ImportPlanItem) -> str:
        """Where the file goes, relative to the library."""
        library = Path(self.library_edit.text().strip())
        try:
            return item.dest.relative_to(library).as_posix()
        except ValueError:
            return str(item.dest)

    def _left_behind_note(self, imp_plan: ImportPlan) -> str:
        notes = []
        if imp_plan.unsupported:
            notes.append(
                f" {len(imp_plan.unsupported)} file(s) are not photos or videos and won't be "
                f"imported: {describe_types(imp_plan.unsupported)}."
            )
        if imp_plan.scan_failures:
            notes.append(f" {len(imp_plan.scan_failures)} file(s)/folder(s) could not be read.")
        return "".join(notes)

    def _show_not_imported(self, imp_plan: ImportPlan, failed: list[FailedImport]) -> None:
        """List every file that is on the source but not in the library, with the reason."""
        from PySide6.QtWidgets import QTableWidgetItem

        rows = [(f.source, f.error) for f in failed]
        rows += [(path, "Could not be read") for path in imp_plan.scan_failures]
        rows += [(path, "Not a photo or video") for path in imp_plan.unsupported]
        self.failed_list.setRowCount(len(rows))
        for row, (path, reason) in enumerate(rows):
            self.failed_list.setItem(row, 0, QTableWidgetItem(str(path)))
            self.failed_list.setItem(row, 1, QTableWidgetItem(reason))
        self.failed_list.setVisible(bool(rows))

    # --- Import -----------------------------------------------------------------------------

    def _on_import(self) -> None:
        imp_plan = self._plan
        if imp_plan is None or not imp_plan.new_items:
            logger.warning("Scan first — nothing to import.")
            return

        logger.info("Importing %d new file(s)…", len(imp_plan.new_items))
        self._shell.set_status("Importing…")

        captured: list[ImportResult] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            result = execute_import(imp_plan, progress=rep, is_cancelled=cancel)
            captured.append(result)
            return OperationResult(
                processed=result.imported,
                skipped=result.skipped_already_present + result.skipped_source_duplicate,
                failed=result.failed,
                total_bytes=result.total_bytes,
                duration_seconds=result.duration_seconds,
                failed_files=[f.source for f in result.failed_files],
            )

        def on_done(_result: object) -> None:
            self._show_import_summary(imp_plan, captured[0])
            self._forget_plan()  # done; importing more needs a new scan
            self._shell.set_status("Done")
            self._finish_worker()

        self._start_worker(job, on_done, drive_progress=True)

    def _show_import_summary(self, imp_plan: ImportPlan, result: ImportResult) -> None:
        speed = (
            humanize.naturalsize(result.average_speed_bps) + "/s"
            if result.duration_seconds > 0
            else "—"
        )
        failure_note = f" ⚠ {result.failed} failed" if result.failed else ""
        if is_source_fully_imported(imp_plan, result):
            verdict = (
                "Everything on the source is in the library, verified by checksum. "
                "Sync your backup drive before formatting the source."
            )
        else:
            reasons = []
            if result.cancelled:
                reasons.append("the import was stopped early")
            if result.failed:
                reasons.append(f"{result.failed} file(s) failed")
            if imp_plan.left_behind:
                reasons.append(f"{len(imp_plan.left_behind)} file(s) were not imported")
            why = "; ".join(reasons) or "not everything was checked"
            verdict = f"⚠ Do NOT format the source yet: {why}."
        self.summary_label.setText(
            f"Imported {result.imported}, {result.skipped_already_present} already present, "
            f"{result.skipped_source_duplicate} source duplicate(s){failure_note} — "
            f"{humanize.naturalsize(result.total_bytes)} in "
            f"{humanize.naturaldelta(result.duration_seconds)} ({speed}). "
            f"Source not modified. {verdict}"
        )
        self._show_not_imported(imp_plan, result.failed_files)

    # --- Worker lifecycle -----------------------------------------------------------------

    def _start_worker(
        self,
        job: Callable[[QtProgressReporter, CancelToken], OperationResult],
        on_done: Callable[[object], None],
        *,
        drive_progress: bool = False,
    ) -> None:
        reporter = QtProgressReporter()
        worker = Worker(job, reporter)
        self._worker = worker

        worker.deliver_to(
            self.widget,
            on_done,
            self._on_failed,
            on_started=self._on_started if drive_progress else None,
            on_progress=self._on_progress if drive_progress else None,
        )

        self._set_running(True)
        worker.start()

    def _on_started(self, total_files: int, total_bytes: int) -> None:
        self._total_files = total_files
        self._shell.set_progress(0, max(total_files, 1))

    def _on_progress(self, files_done: int, bytes_done: int) -> None:
        self._shell.set_progress(files_done, max(self._total_files, 1))

    def _on_failed(self, message: str) -> None:
        logger.error("Import operation failed: %s", message)
        self._shell.set_status("Failed")
        self._finish_worker()

    def _finish_worker(self) -> None:
        if self._worker is not None and self._worker.is_cancelled():
            self._shell.set_status("Cancelled")
        self._worker = None
        self._shell.clear_progress()
        self._set_running(False)
        self.signals.job_finished.emit()

    def _on_cancel(self) -> None:
        if self._worker is not None:
            logger.info("Cancelling…")
            self._shell.set_status("Cancelling…")
            self._worker.cancel()
