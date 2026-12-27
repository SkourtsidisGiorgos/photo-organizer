"""Dashboard view — library inventory & health at a glance (prompt 07).

First item in the shell nav (replacing its placeholder, like every other view). Read-only:
:func:`~photorganizer.core.stats.generate_report` runs on a :class:`~photorganizer.gui.
workers.Worker` (never the UI thread) and the result drives headline tiles, a photos-per-year
breakdown, and a health section whose rows link to the view that can fix each finding.

No dedicated "Index" view exists elsewhere in the GUI (prompts 01/08-10 only ever exposed
index update/verify through the CLI), so this view also owns the "Build/update index" and
"Run verify" actions surfaced by the storage-health row — the Dashboard is the natural place
for them since it is the first thing to make index freshness visible to begin with.

Export writes a Markdown (human) and a JSON (machine) copy of the same report to sibling
paths derived from one user-chosen file.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import QObject, Signal

from photorganizer.core import index as index_module
from photorganizer.core import stats as stats_core
from photorganizer.core.stats import Inventory, LibraryReport
from photorganizer.core.templates import DEFAULT_TEMPLATE
from photorganizer.events import NULL_REPORTER, log_and_report
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from PySide6.QtWidgets import QGroupBox, QLabel

    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

_YEAR_COLUMNS = ("Year", "Files", "Size", "")
_BAR_WIDTH = 30
_BAR_CHAR = "█"  # █

#: One health finding: display text, an optional action button label, and its callback.
_HealthFlag = tuple[str, "str | None", "Callable[[], None] | None"]


def _bar(count: int, maximum: int) -> str:
    """A proportional bar of block characters — no charting dependency required."""
    if maximum <= 0 or count <= 0:
        return ""
    filled = max(1, round((count / maximum) * _BAR_WIDTH))
    return _BAR_CHAR * filled


class _DashboardSignals(QObject):
    """Internal signals for the Dashboard view (also a clean hook for tests)."""

    #: Emitted on the UI thread whenever a Refresh/Update-index/Verify job has settled.
    job_finished = Signal()


class DashboardView:
    """The Dashboard screen. Build it, then read :attr:`widget` to mount it in the shell."""

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        from PySide6.QtWidgets import (
            QAbstractItemView,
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

        from photorganizer.gui.widgets import make_header, mark_variant, polish_table

        self._shell = shell
        self._store = store
        self._worker: Worker | None = None
        self._total_files = 0
        self._report: LibraryReport | None = None
        self.signals = _DashboardSignals()
        #: Overridable navigation hooks — ``main()`` wires these to a specific tab where
        #: useful (e.g. the Duplicates tab inside Clean); default is just the section.
        self.open_organize: Callable[[], None] = lambda: shell.goto("Organize")
        self.open_duplicates: Callable[[], None] = lambda: shell.goto("Clean")

        self.widget = QWidget()
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        root.addWidget(
            make_header(
                "Dashboard",
                "What's in your library, and is it healthy? Counts and sizes by year and "
                "type, plus structure/date/storage health and a duplicate estimate.",
            )
        )

        # --- Library picker ----------------------------------------------------------------
        picker_box = QGroupBox("Library")
        picker_layout = QHBoxLayout(picker_box)
        self.root_edit = QLineEdit(store.get_str(SettingsKey.LAST_DASHBOARD_ROOT))
        self.root_edit.setPlaceholderText("Library root folder")
        browse_btn = QPushButton("Browse…")
        browse_btn.clicked.connect(self._on_browse)
        self.refresh_btn = QPushButton("Refresh")
        mark_variant(self.refresh_btn, "primary")
        self.refresh_btn.clicked.connect(self._on_refresh)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._on_cancel)
        picker_layout.addWidget(QLabel("Folder:"))
        picker_layout.addWidget(self.root_edit, 1)
        picker_layout.addWidget(browse_btn)
        picker_layout.addWidget(self.refresh_btn)
        picker_layout.addWidget(self.cancel_btn)
        root.addWidget(picker_box)

        self.source_label = QLabel("No report yet — choose a library and press Refresh.")
        self.source_label.setWordWrap(True)
        root.addWidget(self.source_label)

        # --- Headline tiles ------------------------------------------------------------------
        tiles_row = QHBoxLayout()
        self._tile_values: dict[str, QLabel] = {}
        for key, caption in (
            ("files", "Files"),
            ("size", "Size"),
            ("years", "Years spanned"),
            ("health", "Health flags"),
        ):
            box, value_label = self._make_tile(caption)
            self._tile_values[key] = value_label
            tiles_row.addWidget(box)
        root.addLayout(tiles_row)

        # --- Year/month breakdown ------------------------------------------------------------
        year_box = QGroupBox("Photos per year")
        year_layout = QVBoxLayout(year_box)
        self.year_table = QTableWidget(0, len(_YEAR_COLUMNS))
        self.year_table.setHorizontalHeaderLabels(list(_YEAR_COLUMNS))
        self.year_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.year_table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        polish_table(self.year_table)
        year_layout.addWidget(self.year_table)
        root.addWidget(year_box, 1)

        # --- Health ----------------------------------------------------------------------------
        health_box = QGroupBox("Health")
        self.health_layout = QVBoxLayout(health_box)
        self._health_placeholder = QLabel("Refresh to see health findings.")
        self.health_layout.addWidget(self._health_placeholder)
        root.addWidget(health_box)

        # --- Export ------------------------------------------------------------------------
        export_row = QHBoxLayout()
        self.export_btn = QPushButton("Export report…")
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._on_export)
        export_row.addWidget(self.export_btn)
        export_row.addStretch(1)
        root.addLayout(export_row)

    # --- small helpers --------------------------------------------------------------------

    def _make_tile(self, caption: str) -> tuple[QGroupBox, QLabel]:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QGroupBox, QLabel, QVBoxLayout

        box = QGroupBox()
        layout = QVBoxLayout(box)
        value_label = QLabel("—")
        value_label.setStyleSheet("font-size: 22px; font-weight: 700;")
        value_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        caption_label = QLabel(caption)
        caption_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(value_label)
        layout.addWidget(caption_label)
        return box, value_label

    def _on_browse(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        chosen = QFileDialog.getExistingDirectory(
            self.widget, "Select library folder", self.root_edit.text()
        )
        if chosen:
            self.root_edit.setText(chosen)

    def _root(self) -> Path | None:
        text = self.root_edit.text().strip()
        if not text:
            logger.warning("Select a library folder first.")
            return None
        path = Path(text)
        if not path.is_dir():
            logger.warning("Folder does not exist: %s", text)
            return None
        self._store.set(SettingsKey.LAST_DASHBOARD_ROOT, text)
        return path

    # --- Refresh ----------------------------------------------------------------------------

    def _on_refresh(self) -> None:
        root_path = self._root()
        if root_path is None:
            return
        logger.info("Computing library stats for %s…", root_path)
        self._shell.set_status("Computing stats…")
        template = self._store.get_str(SettingsKey.ORGANIZE_TEMPLATE) or DEFAULT_TEMPLATE
        captured: list[LibraryReport] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            report = stats_core.generate_report(
                root_path, template=template, progress=rep, is_cancelled=cancel
            )
            captured.append(report)
            return OperationResult(processed=report.inventory.total_files)

        def on_done(_result: object) -> None:
            if captured:
                self._show_report(captured[0])
            logger.info("Stats refresh complete.")
            self._shell.set_status("Done")
            self._finish_worker()
            self.signals.job_finished.emit()

        self._start_worker(job, on_done, drive_progress=True)

    def _show_report(self, report: LibraryReport) -> None:
        self._report = report
        inv = report.inventory

        source_note = "content index" if report.source == "index" else "live scan"
        if not report.complete:
            source_note += " (incomplete — cancelled)"
        self.source_label.setText(
            f"Source: {source_note}. Generated "
            f"{report.generated_at.astimezone().strftime('%Y-%m-%d %H:%M:%S')}."
        )

        self._tile_values["files"].setText(f"{inv.total_files:,}")
        self._tile_values["size"].setText(humanize.naturalsize(inv.total_bytes))
        years = [y.year for y in inv.by_year]
        self._tile_values["years"].setText(f"{years[0]}-{years[-1]}" if years else "—")

        flags = self._health_flags(report)
        self._tile_values["health"].setText(str(len(flags)))

        self._fill_year_table(inv)
        self._fill_health(flags)
        self.export_btn.setEnabled(True)

    def _fill_year_table(self, inv: Inventory) -> None:
        from PySide6.QtWidgets import QTableWidgetItem

        self.year_table.setRowCount(len(inv.by_year))
        maximum = max((y.count for y in inv.by_year), default=0)
        for row, y in enumerate(inv.by_year):
            self.year_table.setItem(row, 0, QTableWidgetItem(str(y.year)))
            self.year_table.setItem(row, 1, QTableWidgetItem(f"{y.count:,}"))
            self.year_table.setItem(row, 2, QTableWidgetItem(humanize.naturalsize(y.bytes)))
            self.year_table.setItem(row, 3, QTableWidgetItem(_bar(y.count, maximum)))

    # --- Health section -----------------------------------------------------------------------

    def _health_flags(self, report: LibraryReport) -> list[_HealthFlag]:
        """Every current finding, each paired with the action (if any) that fixes it."""
        flags: list[_HealthFlag] = []
        structure = report.structure
        dates = report.dates
        storage = report.storage
        duplicates = report.duplicates

        if structure.misplaced_count:
            flags.append(
                (
                    f"{structure.misplaced_count:,} file(s) not in their YEAR/MM folder "
                    f"({humanize.naturalsize(structure.misplaced_bytes)})",
                    "Open Organize",
                    self.open_organize,
                )
            )
        if structure.foreign_count:
            flags.append(
                (
                    f"{structure.foreign_count:,} unsupported/foreign file(s) in the tree "
                    f"({humanize.naturalsize(structure.foreign_bytes)})",
                    None,
                    None,
                )
            )
        if dates.low_confidence_count:
            flags.append(
                (
                    f"{dates.low_confidence_count:,} file(s) with filesystem-only "
                    "(low-confidence) dates",
                    "Review in Organize",
                    self.open_organize,
                )
            )
        if dates.suspicious_count:
            flags.append(
                (
                    f"{dates.suspicious_count:,} file(s) with suspicious dates "
                    "(before 1990, or in the future)",
                    None,
                    None,
                )
            )
        if dates.unresolved_count:
            flags.append(
                (
                    f"{dates.unresolved_count:,} indexed file(s) have no cached date yet",
                    "Update index",
                    self._on_update_index,
                )
            )

        if not storage.index_present:
            flags.append(
                (
                    "No content index for this library — stats use a slower live scan and "
                    "no duplicate estimate is available.",
                    "Build index",
                    self._on_update_index,
                )
            )
        elif storage.index_stale:
            flags.append(
                (
                    f"Index is stale — {storage.pending_files:,} file(s) pending.",
                    "Update index",
                    self._on_update_index,
                )
            )

        if storage.index_present:
            if storage.last_verify is None:
                flags.append(("Never verified for bitrot.", "Run Verify", self._on_run_verify))
            elif storage.stale_verify_count:
                flags.append(
                    (
                        f"{storage.stale_verify_count:,} file(s) not verified in over "
                        f"{storage.stale_verify_days} day(s).",
                        "Run Verify",
                        self._on_run_verify,
                    )
                )

        if duplicates.available and duplicates.group_count:
            flags.append(
                (
                    f"Duplicates: ~{humanize.naturalsize(duplicates.reclaimable_bytes)} "
                    f"reclaimable across {duplicates.group_count:,} group(s)",
                    "Open Duplicate review",
                    self.open_duplicates,
                )
            )

        return flags

    def _fill_health(self, flags: list[_HealthFlag]) -> None:
        from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

        while self.health_layout.count():
            item = self.health_layout.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.deleteLater()

        if not flags:
            self.health_layout.addWidget(QLabel("No health issues found."))
            return

        for text, action_label, callback in flags:
            row_widget = QWidget()
            row = QHBoxLayout(row_widget)
            row.setContentsMargins(0, 0, 0, 0)
            label = QLabel(text)
            label.setWordWrap(True)
            row.addWidget(label, 1)
            if action_label is not None and callback is not None:
                btn = QPushButton(action_label)
                btn.clicked.connect(callback)
                row.addWidget(btn)
            self.health_layout.addWidget(row_widget)

    # --- Index maintenance actions (no dedicated Index view exists elsewhere) --------------

    def _on_update_index(self) -> None:
        root_path = self._root()
        if root_path is None:
            return
        logger.info("Updating content index for %s…", root_path)
        self._shell.set_status("Updating index…")

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            result = index_module.update(root_path, progress=rep, is_cancelled=cancel)
            return OperationResult(
                processed=result.processed, failed=result.failed, total_bytes=result.total_bytes
            )

        def on_done(result: object) -> None:
            assert isinstance(result, OperationResult)
            self._after_index_job(
                f"Index update: {result.processed} file(s) read, {result.failed} unreadable."
            )

        self._start_worker(job, on_done, drive_progress=True)

    def _on_run_verify(self) -> None:
        root_path = self._root()
        if root_path is None:
            return
        logger.info("Verifying content index for %s…", root_path)
        self._shell.set_status("Verifying…")

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            result = index_module.verify(root_path, progress=rep, is_cancelled=cancel)
            return OperationResult(
                processed=result.verified,
                failed=result.corrupted + result.unreadable,
                skipped=result.skipped,
            )

        def on_done(result: object) -> None:
            assert isinstance(result, OperationResult)
            self._after_index_job(
                f"Verify: {result.processed} file(s) intact, {result.failed} corrupted or "
                f"unreadable, {result.skipped} skipped."
            )

        self._start_worker(job, on_done, drive_progress=True)

    def _after_index_job(self, summary: str) -> None:
        """Report an index job, then show the new numbers unless the user cancelled it."""
        cancelled = self._worker is not None and self._worker.is_cancelled()
        log_and_report(logger, NULL_REPORTER, logging.INFO, summary)
        self._finish_worker()
        if cancelled:
            self.signals.job_finished.emit()
        else:
            self._on_refresh()

    # --- Export --------------------------------------------------------------------------

    def _on_export(self) -> None:
        if self._report is None:
            return
        from PySide6.QtWidgets import QFileDialog

        chosen, _filter = QFileDialog.getSaveFileName(
            self.widget, "Export report", "library-report.md", "Markdown (*.md);;JSON (*.json)"
        )
        if not chosen:
            return
        base = Path(chosen)
        md_path = base.with_suffix(".md")
        json_path = base.with_suffix(".json")
        stats_core.write_markdown_report(self._report, md_path)
        stats_core.write_json_report(self._report, json_path)
        logger.info("Report exported to %s and %s.", md_path, json_path)
        self._shell.set_status(f"Exported to {md_path.name} and {json_path.name}")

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

    def _set_running(self, running: bool) -> None:
        self.refresh_btn.setEnabled(not running)
        self.cancel_btn.setEnabled(running)

    def _on_started(self, total_files: int, total_bytes: int) -> None:
        self._total_files = total_files
        self._shell.set_progress(0, max(total_files, 1))

    def _on_progress(self, files_done: int, bytes_done: int) -> None:
        self._shell.set_progress(files_done, max(self._total_files, 1))

    def _on_failed(self, message: str) -> None:
        logger.error("Dashboard operation failed: %s", message)
        self._shell.set_status("Failed")
        self._finish_worker()

    def _finish_worker(self) -> None:
        if self._worker is not None and self._worker.is_cancelled():
            self._shell.set_status("Cancelled")
        self._worker = None
        self._shell.clear_progress()
        self._set_running(False)

    def _on_cancel(self) -> None:
        if self._worker is not None:
            logger.info("Cancelling…")
            self._shell.set_status("Cancelling…")
            self._worker.cancel()
