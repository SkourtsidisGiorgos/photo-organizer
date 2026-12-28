"""Organize view — pick source/dest, preview the plan, run it (prompt 09).

This view is pure wiring: it never runs core work on the UI thread and never touches a
widget from a worker thread. The flow is:

* **Preview** runs :meth:`Organizer.plan` on a :class:`Worker` and renders the resulting
  :class:`~photorganizer.models.PlannedMove` rows into a table — no disk writes. Rows whose
  date came from filesystem time or ``now()`` (low confidence) are flagged, and a checkbox
  filters the table down to just those for review. Companion-grouped rows (RAW+JPG,
  Live Photo, sidecars — see ``core/organizer.py``) show a "+ N companions" count.
* **Organize** runs :meth:`Organizer.execute` on a :class:`Worker` (honoring the Dry-run
  checkbox), driving the shell progress bar and status via the worker's
  :class:`QtProgressReporter` signals.
* **Cancel** flips the worker's cooperative cancel token, which the organizer polls.

The destination folder template and companion-pairing toggle are read from the persisted
app settings (see the Settings view) so the CLI and GUI agree on the same layout.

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

from photorganizer.core import templates
from photorganizer.core.organizer import Organizer
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.widgets import describe_source, is_uncertain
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


_PREVIEW_COLUMNS = (
    "Source",
    "Destination",
    "Action",
    "Taken",
    "Date source",
    "Companions",
)

_DUPLICATE_CHOICES: tuple[tuple[str, DuplicatePolicy], ...] = (
    ("Skip duplicates", DuplicatePolicy.SKIP),
    ("Rename on conflict", DuplicatePolicy.RENAME),
    ("Replace existing", DuplicatePolicy.REPLACE),
)


class OrganizeView:
    """The Organize screen. Build it, then read :attr:`widget` to mount it in the shell."""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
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
        self._store = store
        self._worker: Worker | None = None
        self._total_files = 0
        self.signals = _ViewSignals()

        from photorganizer.gui.widgets import (
            fit_columns,
            make_header,
            mark_variant,
            polish_table,
            say_when_empty,
        )

        self.widget = QWidget()
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        root.addWidget(
            make_header(
                "Organize",
                "Sort photos into YEAR/MM folders by the date they were taken. "
                "Preview first — nothing is written until you run Organize.",
            )
        )

        # --- Source / destination pickers ------------------------------------------------
        paths_box = QGroupBox("Folders")
        paths_layout = QVBoxLayout(paths_box)

        self.source_edit = QLineEdit(store.get_str(SettingsKey.LAST_ORGANIZE_SOURCE))
        self.source_edit.setPlaceholderText("Source folder containing photos")
        source_browse = QPushButton("Browse…")
        source_browse.clicked.connect(lambda: self._browse(self.source_edit))
        paths_layout.addLayout(self._labeled_row("Source:", self.source_edit, source_browse))

        self.dest_edit = QLineEdit(store.get_str(SettingsKey.LAST_ORGANIZE_DEST))
        self.dest_edit.setPlaceholderText("Destination root for YEAR/MM folders")
        dest_browse = QPushButton("Browse…")
        dest_browse.clicked.connect(lambda: self._browse(self.dest_edit))
        paths_layout.addLayout(self._labeled_row("Destination:", self.dest_edit, dest_browse))

        root.addWidget(paths_box)

        # --- Options ---------------------------------------------------------------------
        options_box = QGroupBox("Options")
        options_layout = QHBoxLayout(options_box)

        self.move_check = QCheckBox("Move files instead of copying them")
        self.move_check.setToolTip("Remove originals from the source after organizing")
        self.dry_run_check = QCheckBox("Only try it (changes nothing)")
        self.dry_run_check.setToolTip("Goes through all the steps and reports what would happen")
        self.dry_run_check.setChecked(True)

        self.duplicate_combo = QComboBox()
        for label, policy in _DUPLICATE_CHOICES:
            self.duplicate_combo.addItem(label, policy)
        self._select_policy(store.get_str(SettingsKey.DUPLICATE_POLICY))

        options_layout.addWidget(self.move_check)
        options_layout.addWidget(QLabel("Duplicates:"))
        options_layout.addWidget(self.duplicate_combo)
        options_layout.addWidget(self.dry_run_check)
        options_layout.addStretch(1)
        root.addWidget(options_box)

        # --- Action buttons --------------------------------------------------------------
        actions = QHBoxLayout()
        self.preview_btn = QPushButton("Preview")
        self.preview_btn.setToolTip("Show the planned moves without touching any files")
        self.preview_btn.clicked.connect(self._on_preview)
        self.organize_btn = QPushButton("Organize")
        mark_variant(self.organize_btn, "primary")
        self.organize_btn.setToolTip("Untick “Only try it” to really copy or move the files")
        self.dry_run_check.toggled.connect(self._name_the_button)
        self._name_the_button()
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
        self._last_plan: list[PlannedMove] = []
        self._last_dest_dir: Path | None = None

        filter_row = QHBoxLayout()
        self.low_confidence_only_check = QCheckBox("Show only files with an uncertain date")
        self.low_confidence_only_check.setToolTip(
            "These carry no date of their own, so the date of the file is used. Look at them "
            "before you organize."
        )
        self.low_confidence_only_check.toggled.connect(self._apply_row_filter)
        filter_row.addWidget(self.low_confidence_only_check)
        filter_row.addStretch(1)
        root.addLayout(filter_row)

        self.table = QTableWidget(0, len(_PREVIEW_COLUMNS))
        self.table.setHorizontalHeaderLabels(list(_PREVIEW_COLUMNS))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        polish_table(self.table)
        fit_columns(self.table, 0, 1)
        self.table.setMinimumHeight(160)
        say_when_empty(self.table, "Press Preview to see where each file would go.")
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
        polish_table(self.failed_list)
        self.failed_list.setVisible(False)
        summary_layout.addWidget(self.failed_list)

        self.retry_btn = QPushButton("Retry failed")
        self.retry_btn.setEnabled(False)
        self.retry_btn.setVisible(False)
        self.retry_btn.clicked.connect(self._on_retry)
        summary_layout.addWidget(self.retry_btn)

        root.addWidget(summary_box)

    # --- UI helpers -----------------------------------------------------------------------

    def _name_the_button(self) -> None:
        self.organize_btn.setText("Try it" if self.dry_run_check.isChecked() else "Organize")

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

    def _select_policy(self, value: str) -> None:
        """Preselect the duplicate-policy combo entry whose enum value is ``value``."""
        for i in range(self.duplicate_combo.count()):
            data = self.duplicate_combo.itemData(i)
            if isinstance(data, DuplicatePolicy) and data.value == value:
                self.duplicate_combo.setCurrentIndex(i)
                return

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
        # Remember the chosen folders and policy for next launch.
        self._store.update(
            {
                SettingsKey.LAST_ORGANIZE_SOURCE: source,
                SettingsKey.LAST_ORGANIZE_DEST: dest,
                SettingsKey.DUPLICATE_POLICY: policy.value,
            }
        )
        dest_path = Path(dest)
        template = self._store.get_str(SettingsKey.ORGANIZE_TEMPLATE) or templates.DEFAULT_TEMPLATE
        try:
            organizer = Organizer(
                source_path,
                dest_path,
                move_files=self.move_check.isChecked(),
                dry_run=dry_run,
                duplicate_policy=policy,
                template=template,
                pair_companions=self._store.get_bool(SettingsKey.PAIR_COMPANIONS),
            )
        except templates.TemplateError as exc:
            logger.warning("Invalid organize folder template %r: %s", template, exc)
            return None
        self._last_dest_dir = dest_path
        return organizer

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
            captured.extend(organizer.plan(should_cancel=cancel.is_cancelled))
            return OperationResult(processed=len(captured))

        def on_done(_result: object) -> None:
            self._last_plan = captured
            self._fill_table(captured)
            low_confidence = sum(is_uncertain(m.date_source) for m in captured)
            logger.info(
                "Preview complete: %d planned move(s)%s.",
                len(captured),
                f", {low_confidence} with an uncertain date" if low_confidence else "",
            )
            self._shell.set_status(f"Preview: {len(captured)} planned move(s)")
            self._finish_worker()

        self._start_worker(job, on_done)

    def _destination_text(self, move: PlannedMove) -> str:
        """The destination shown in the table: relative to the chosen destination root."""
        if self._last_dest_dir is not None:
            try:
                return move.dest.relative_to(self._last_dest_dir).as_posix()
            except ValueError:
                pass
        return str(move.dest)

    def _fill_table(self, plan: list[PlannedMove]) -> None:
        from PySide6.QtGui import QColor
        from PySide6.QtWidgets import QTableWidgetItem

        low_confidence_bg = QColor(240, 180, 40, 55)  # see-through: fits a dark window too
        self.table.setRowCount(len(plan))
        for row, move in enumerate(plan):
            taken = move.taken.strftime("%Y-%m-%d %H:%M:%S")
            low_confidence = is_uncertain(move.date_source)
            companions = f"+ {move.companion_count} companion(s)" if move.companion_count else ""
            cells = (
                move.source.name,
                self._destination_text(move),
                move.action,
                taken,
                describe_source(move.date_source),
                companions,
            )
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if low_confidence:
                    item.setBackground(low_confidence_bg)
                self.table.setItem(row, col, item)
        self._apply_row_filter()

    def _apply_row_filter(self) -> None:
        only_low_confidence = self.low_confidence_only_check.isChecked()
        for row, move in enumerate(self._last_plan):
            hide = only_low_confidence and not is_uncertain(move.date_source)
            self.table.setRowHidden(row, hide)

    # --- Organize / retry -----------------------------------------------------------------

    def _on_organize(self) -> None:
        dry_run = self.dry_run_check.isChecked()
        organizer = self._build_organizer(dry_run=dry_run)
        if organizer is None:
            return
        self._run_execute(organizer)

    def _on_retry(self) -> None:
        failed = self._last_failed()
        if not failed:
            return
        organizer = self._build_organizer(dry_run=self.dry_run_check.isChecked())
        if organizer is None:
            return
        logger.info("Retrying %d failed file(s)…", len(failed))
        self._run_execute(organizer, only=set(failed))

    def _run_execute(self, organizer: Organizer, only: set[Path] | None = None) -> None:
        """Plan and organize off the UI thread; ``only`` limits it to those source files."""
        kind = "(dry-run) " if organizer.dry_run else ""
        logger.info("Starting %sorganize…", kind)
        self._shell.set_status(f"{kind}Organizing…")

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            plan = organizer.plan(should_cancel=cancel.is_cancelled)
            if only is not None:
                plan = [m for m in plan if m.source in only]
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
            + (" Stopped before the end." if result.cancelled else "")
            + (
                " Replaced files are in the trash (Settings → Trash)."
                if result.operation_id
                else ""
            )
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
        logger.error("Organize failed: %s", message)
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
