"""Organize view — pick source/dest, preview the YEAR/MM plan, run it (prompt 09).

This view is pure wiring: it never runs core work on the UI thread and never touches a
widget from a worker thread. The flow is:

* **Preview** runs :meth:`Organizer.plan` on a :class:`Worker` and renders the resulting
  :class:`~photorganizer.models.PlannedMove` rows into a table — no disk writes.
* **Organize** runs :meth:`Organizer.execute` on a :class:`Worker` (honoring the Dry-run
  checkbox), driving the shell progress bar and status via the worker's
  :class:`QtProgressReporter` signals.
* **Cancel** flips the worker's cooperative cancel token, which the organizer polls.

A summary area shows the :class:`~photorganizer.models.OperationResult` and lists failed
files with a **Retry failed** button that re-executes a plan filtered to just those files.
All user-visible output goes through ``logging`` (and thus the shared log panel); there is
no ``print`` here.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import QObject, Signal

from photorganizer.core.organizer import Organizer
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import DuplicatePolicy, OperationResult, PlannedMove

if TYPE_CHECKING:
    from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QWidget

    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)


class _ViewSignals(QObject):
    """Internal signals for the Organize view (also a clean hook for tests)."""

    #: Emitted on the UI thread whenever a Preview/Organize job has fully settled.
    job_finished = Signal()


_PREVIEW_COLUMNS = ("Source", "Destination (YEAR/MM)", "Action", "Taken", "Date source")

_DUPLICATE_CHOICES: tuple[tuple[str, DuplicatePolicy], ...] = (
    ("Skip duplicates", DuplicatePolicy.SKIP),
    ("Rename on conflict", DuplicatePolicy.RENAME),
    ("Replace existing", DuplicatePolicy.REPLACE),
)


class OrganizeView:
    """The Organize screen. Build it, then read :attr:`widget` to mount it in the shell."""

    def __init__(self, shell: MainWindow) -> None:
        from PySide6.QtWidgets import (
            QAbstractItemView,
            QCheckBox,
            QComboBox,
            QGroupBox,
            QHBoxLayout,
            QHeaderView,
            QLabel,
            QLineEdit,
            QPushButton,
            QTableWidget,
            QVBoxLayout,
            QWidget,
        )

        self._shell = shell
        self._worker: Worker | None = None
        self._total_files = 0
        self.signals = _ViewSignals()

        self.widget = QWidget()
        root = QVBoxLayout(self.widget)

        # --- Source / destination pickers ------------------------------------------------
        paths_box = QGroupBox("Folders")
        paths_layout = QVBoxLayout(paths_box)

        self.source_edit = QLineEdit()
        self.source_edit.setPlaceholderText("Source folder containing photos")
        source_browse = QPushButton("Browse…")
        source_browse.clicked.connect(lambda: self._browse(self.source_edit))
        paths_layout.addLayout(self._labeled_row("Source:", self.source_edit, source_browse))

        self.dest_edit = QLineEdit()
        self.dest_edit.setPlaceholderText("Destination root for YEAR/MM folders")
        dest_browse = QPushButton("Browse…")
        dest_browse.clicked.connect(lambda: self._browse(self.dest_edit))
        paths_layout.addLayout(self._labeled_row("Destination:", self.dest_edit, dest_browse))

        root.addWidget(paths_box)

        # --- Options ---------------------------------------------------------------------
        options_box = QGroupBox("Options")
        options_layout = QHBoxLayout(options_box)

        self.move_check = QCheckBox("Move files (instead of copy)")
        self.dry_run_check = QCheckBox("Dry run (no writes)")
        self.dry_run_check.setChecked(True)

        self.duplicate_combo = QComboBox()
        for label, policy in _DUPLICATE_CHOICES:
            self.duplicate_combo.addItem(label, policy)

        options_layout.addWidget(self.move_check)
        options_layout.addWidget(QLabel("Duplicates:"))
        options_layout.addWidget(self.duplicate_combo)
        options_layout.addWidget(self.dry_run_check)
        options_layout.addStretch(1)
        root.addWidget(options_box)

        # --- Action buttons --------------------------------------------------------------
        actions = QHBoxLayout()
        self.preview_btn = QPushButton("Preview")
        self.preview_btn.clicked.connect(self._on_preview)
        self.organize_btn = QPushButton("Organize")
        self.organize_btn.clicked.connect(self._on_organize)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._on_cancel)
        actions.addWidget(self.preview_btn)
        actions.addWidget(self.organize_btn)
        actions.addWidget(self.cancel_btn)
        actions.addStretch(1)
        root.addLayout(actions)

        # --- Preview table ---------------------------------------------------------------
        self.table = QTableWidget(0, len(_PREVIEW_COLUMNS))
        self.table.setHorizontalHeaderLabels(list(_PREVIEW_COLUMNS))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.table, 1)

        # --- Summary + retry -------------------------------------------------------------
        summary_box = QGroupBox("Result")
        summary_layout = QVBoxLayout(summary_box)
        self.summary_label = QLabel("No run yet.")
        self.summary_label.setWordWrap(True)
        summary_layout.addWidget(self.summary_label)

        self.failed_list = QTableWidget(0, 1)
        self.failed_list.setHorizontalHeaderLabels(["Failed files"])
        self.failed_list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.failed_list.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.failed_list.setVisible(False)
        summary_layout.addWidget(self.failed_list)

        self.retry_btn = QPushButton("Retry failed")
        self.retry_btn.setEnabled(False)
        self.retry_btn.setVisible(False)
        self.retry_btn.clicked.connect(self._on_retry)
        summary_layout.addWidget(self.retry_btn)

        root.addWidget(summary_box)

    # --- UI helpers -----------------------------------------------------------------------

    def _labeled_row(self, label: str, edit: QWidget, button: QWidget) -> QHBoxLayout:
        from PySide6.QtWidgets import QHBoxLayout, QLabel

        row = QHBoxLayout()
        tag = QLabel(label)
        tag.setMinimumWidth(90)
        row.addWidget(tag)
        row.addWidget(edit, 1)
        row.addWidget(button)
        return row

    def _browse(self, edit: QLineEdit) -> None:
        from PySide6.QtWidgets import QFileDialog

        chosen = QFileDialog.getExistingDirectory(self.widget, "Select folder", edit.text())
        if chosen:
            edit.setText(chosen)

    def _build_organizer(self, *, dry_run: bool) -> Organizer | None:
        source = self.source_edit.text().strip()
        dest = self.dest_edit.text().strip()
        if not source or not dest:
            logger.warning("Select both a source and a destination folder first.")
            return None
        source_path = Path(source)
        if not source_path.is_dir():
            logger.warning("Source folder does not exist: %s", source)
            return None
        policy = self.duplicate_combo.currentData()
        assert isinstance(policy, DuplicatePolicy)
        return Organizer(
            source_path,
            Path(dest),
            move_files=self.move_check.isChecked(),
            dry_run=dry_run,
            duplicate_policy=policy,
        )

    def _set_running(self, running: bool) -> None:
        self.preview_btn.setEnabled(not running)
        self.organize_btn.setEnabled(not running)
        self.retry_btn.setEnabled(not running and bool(self._last_failed()))
        self.cancel_btn.setEnabled(running)

    def _last_failed(self) -> list[Path]:
        paths: list[Path] = []
        for row in range(self.failed_list.rowCount()):
            item = self.failed_list.item(row, 0)
            if item is not None:
                paths.append(Path(item.text()))
        return paths

    # --- Preview --------------------------------------------------------------------------

    def _on_preview(self) -> None:
        organizer = self._build_organizer(dry_run=True)
        if organizer is None:
            return
        logger.info("Previewing organize plan…")
        self._shell.set_status("Previewing…")

        # Captured by both the worker job and the finished slot; the job (background thread)
        # only appends, the slot (UI thread) only reads after the worker has finished.
        captured: list[PlannedMove] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            captured.extend(organizer.plan())
            return OperationResult(processed=len(captured))

        def on_done(_result: object) -> None:
            self._fill_table(captured)
            logger.info("Preview complete: %d planned move(s).", len(captured))
            self._shell.set_status(f"Preview: {len(captured)} planned move(s)")
            self._finish_worker()

        self._start_worker(job, on_done)

    def _fill_table(self, plan: list[PlannedMove]) -> None:
        from PySide6.QtWidgets import QTableWidgetItem

        self.table.setRowCount(len(plan))
        for row, move in enumerate(plan):
            year_month = f"{move.taken.year}/{move.taken.month:02d}/{move.dest.name}"
            taken = move.taken.strftime("%Y-%m-%d %H:%M:%S")
            cells = (
                move.source.name,
                year_month,
                move.action,
                taken,
                move.date_source,
            )
            for col, text in enumerate(cells):
                self.table.setItem(row, col, QTableWidgetItem(text))

    # --- Organize / retry -----------------------------------------------------------------

    def _on_organize(self) -> None:
        dry_run = self.dry_run_check.isChecked()
        organizer = self._build_organizer(dry_run=dry_run)
        if organizer is None:
            return
        self._run_execute(organizer, plan=None)

    def _on_retry(self) -> None:
        failed = self._last_failed()
        if not failed:
            return
        organizer = self._build_organizer(dry_run=self.dry_run_check.isChecked())
        if organizer is None:
            return
        wanted = set(failed)
        plan = [m for m in organizer.plan() if m.source in wanted]
        logger.info("Retrying %d failed file(s)…", len(plan))
        self._run_execute(organizer, plan=plan)

    def _run_execute(self, organizer: Organizer, plan: list[PlannedMove] | None) -> None:
        kind = "(dry-run) " if organizer.dry_run else ""
        logger.info("Starting %sorganize…", kind)
        self._shell.set_status(f"{kind}Organizing…")

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            return organizer.execute(plan, rep, should_cancel=cancel.is_cancelled)

        self._start_worker(job, self._on_execute_done, drive_progress=True)

    def _on_execute_done(self, result: object) -> None:
        assert isinstance(result, OperationResult)
        self._show_summary(result)
        self._shell.set_status("Done")
        self._finish_worker()

    def _show_summary(self, result: OperationResult) -> None:
        from PySide6.QtWidgets import QTableWidgetItem

        speed = humanize.naturalsize(result.average_speed_bps) + "/s"
        self.summary_label.setText(
            f"Processed {result.processed}, skipped {result.skipped}, "
            f"failed {result.failed} — {humanize.naturalsize(result.total_bytes)} in "
            f"{humanize.naturaldelta(result.duration_seconds)} ({speed})."
        )

        self.failed_list.setRowCount(len(result.failed_files))
        for row, path in enumerate(result.failed_files):
            self.failed_list.setItem(row, 0, QTableWidgetItem(str(path)))
        has_failures = bool(result.failed_files)
        self.failed_list.setVisible(has_failures)
        self.retry_btn.setVisible(has_failures)
        self.retry_btn.setEnabled(has_failures)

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

        reporter.finished.connect(on_done)
        reporter.failed.connect(self._on_failed)
        if drive_progress:
            reporter.started.connect(self._on_started)
            reporter.progress.connect(self._on_progress)

        self._set_running(True)
        worker.start()

    def _on_started(self, total_files: int, total_bytes: int) -> None:
        self._total_files = total_files
        self._shell.set_progress(0, max(total_files, 1))

    def _on_progress(self, files_done: int, bytes_done: int) -> None:
        self._shell.set_progress(files_done, max(self._total_files, 1))

    def _on_failed(self, message: str) -> None:
        logger.error("Organize failed: %s", message)
        self._shell.set_status("Failed")
        self._finish_worker()

    def _finish_worker(self) -> None:
        if self._worker is not None:
            self._worker.wait(2000)
        self._worker = None
        self._set_running(False)
        self.signals.job_finished.emit()

    def _on_cancel(self) -> None:
        if self._worker is not None:
            logger.info("Cancelling…")
            self._shell.set_status("Cancelling…")
            self._worker.cancel()
