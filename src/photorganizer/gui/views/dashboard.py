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

import functools
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QStyledItemDelegate

from photorganizer.core import index as index_module
from photorganizer.core import stats as stats_core
from photorganizer.core.stats import Inventory, LibraryReport
from photorganizer.core.templates import DEFAULT_TEMPLATE
from photorganizer.events import NULL_REPORTER, log_and_report
from photorganizer.gui.theme import ACCENT
from photorganizer.gui.views.settings import SettingsKey, SettingsStore, follow_library
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from PySide6.QtCore import QModelIndex, QPersistentModelIndex
    from PySide6.QtWidgets import QGroupBox, QLabel, QStyleOptionViewItem

    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

_YEAR_COLUMNS = ("Year", "Files", "Size", "")
#: How much of the bar of a year is filled, from 0 to 1.
_SHARE_ROLE = int(Qt.ItemDataRole.UserRole)

#: One health finding: display text, an optional action button label, and its callback.
_HealthFlag = tuple[str, "str | None", "Callable[[], None] | None"]


class _BarDelegate(QStyledItemDelegate):
    """Draws a bar as long as the cell's share of the largest year."""

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        super().paint(painter, option, index)
        share = float(index.data(_SHARE_ROLE) or 0)
        if share <= 0:
            return
        room = option.rect.adjusted(6, 8, -12, -8)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(ACCENT))
        room.setWidth(max(4, round(room.width() * share)))
        painter.drawRoundedRect(room, 4, 4)
        painter.restore()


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
            QLabel,
            QLineEdit,
            QPushButton,
            QTableWidget,
            QVBoxLayout,
            QWidget,
        )

        from photorganizer.gui.widgets import fit_columns, make_header, mark_variant, polish_table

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
                "What is in your library, and is everything in order? Nothing is changed here.",
            )
        )

        # --- Library picker ----------------------------------------------------------------
        picker_box = QGroupBox("Library")
        picker_layout = QHBoxLayout(picker_box)
        self.root_edit = QLineEdit()
        self.root_edit.setPlaceholderText("The folder with your photos")
        find = functools.partial(store.library, SettingsKey.LAST_DASHBOARD_ROOT)
        follow_library(shell, "Dashboard", self.root_edit, find)
        shell.when_shown("Dashboard", self._refresh_if_new)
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

        self.source_label = QLabel("Choose the folder with your photos, then press Refresh.")
        self.source_label.setWordWrap(True)
        root.addWidget(self.source_label)

        # --- Headline tiles ------------------------------------------------------------------
        tiles_row = QHBoxLayout()
        self._tile_values: dict[str, QLabel] = {}
        for key, caption in (
            ("files", "Files"),
            ("size", "Size"),
            ("years", "Years"),
            ("health", "Things to look at"),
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
        polish_table(self.year_table)
        fit_columns(self.year_table, 3)
        self.year_table.setItemDelegateForColumn(3, _BarDelegate(self.year_table))
        self.year_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.year_table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._fit_year_table()
        year_layout.addWidget(self.year_table)
        root.addWidget(year_box)

        # --- Health ----------------------------------------------------------------------------
        health_box = QGroupBox("Things to look at")
        self.health_layout = QVBoxLayout(health_box)
        self._health_placeholder = QLabel("Press Refresh to see them.")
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
        root.addStretch(1)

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

    def _refresh_if_new(self) -> None:
        """Show the report by itself when the user comes to this page, but only once.

        Not without an index: then every photo would be opened to find its date.
        """
        folder = self.root_edit.text().strip()
        idle = self._report is None and self._worker is None
        if idle and folder and index_module.index_exists(Path(folder)):
            self._refresh(quiet=True)

    def _on_refresh(self) -> None:
        self._refresh(quiet=False)

    def _refresh(self, *, quiet: bool) -> None:
        """Make the report. ``quiet`` leaves the status and progress bar to other jobs."""
        root_path = self._root()
        if root_path is None:
            return
        logger.info("Computing library stats for %s…", root_path)
        if not quiet:
            self._shell.set_status("Counting your photos…")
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
            if not quiet:
                self._shell.set_status("Done")
            self._finish_worker()
            self.signals.job_finished.emit()

        self._start_worker(job, on_done, drive_progress=not quiet, background=quiet)

    def _show_report(self, report: LibraryReport) -> None:
        self._report = report
        inv = report.inventory

        when = report.generated_at.astimezone().strftime("%Y-%m-%d %H:%M")
        stopped = "" if report.complete else " Stopped before the end, so this is not everything."
        self.source_label.setText(f"As of {when}.{stopped}")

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
            bar = QTableWidgetItem()
            bar.setData(_SHARE_ROLE, y.count / maximum if maximum else 0.0)
            self.year_table.setItem(row, 3, bar)
        self._fit_year_table()

    def _fit_year_table(self) -> None:
        """Show all years; the page scrolls, not the table."""
        table = self.year_table
        rows = sum(table.rowHeight(row) for row in range(table.rowCount()))
        table.setFixedHeight(table.horizontalHeader().sizeHint().height() + rows + 6)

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
                    f"{structure.foreign_count:,} file(s) that are not photos or videos "
                    f"({humanize.naturalsize(structure.foreign_bytes)})",
                    None,
                    None,
                )
            )
        if dates.low_confidence_count:
            flags.append(
                (
                    f"{dates.low_confidence_count:,} file(s) with an uncertain date: "
                    "they carry none of their own",
                    "Review in Organize",
                    self.open_organize,
                )
            )
        if dates.suspicious_count:
            flags.append(
                (
                    f"{dates.suspicious_count:,} file(s) with an unlikely date "
                    "(before 1990, or in the future)",
                    None,
                    None,
                )
            )
        if dates.unresolved_count:
            flags.append(
                (
                    f"{dates.unresolved_count:,} file(s) whose date was not looked up yet",
                    "Update index",
                    self._on_update_index,
                )
            )

        if not storage.index_present:
            flags.append(
                (
                    "The app has not read these files yet, so it can't tell which ones are "
                    "duplicates or damaged.",
                    "Read them now",
                    self._on_update_index,
                )
            )
        elif storage.index_stale:
            flags.append(
                (
                    f"{storage.pending_files:,} file(s) are new or changed since the last look.",
                    "Read them now",
                    self._on_update_index,
                )
            )

        if storage.index_present:
            if storage.last_verify is None:
                flags.append(
                    ("The files were never checked for damage.", "Check now", self._on_run_verify)
                )
            elif storage.stale_verify_count:
                flags.append(
                    (
                        f"{storage.stale_verify_count:,} file(s) were not checked for damage "
                        f"in over {storage.stale_verify_days} days.",
                        "Check now",
                        self._on_run_verify,
                    )
                )

        if duplicates.available and duplicates.group_count:
            flags.append(
                (
                    f"Duplicates: about {humanize.naturalsize(duplicates.reclaimable_bytes)} "
                    f"could be freed, in {duplicates.group_count:,} group(s)",
                    "Look at duplicates",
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
            self.health_layout.addWidget(QLabel("✓ Everything is in order."))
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
        background: bool = False,
    ) -> None:
        reporter = QtProgressReporter()
        worker = Worker(job, reporter, background=background)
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
        if self._worker is not None and not self._worker.background:
            self._shell.clear_progress()
        self._worker = None
        self._set_running(False)

    def _on_cancel(self) -> None:
        if self._worker is not None:
            logger.info("Cancelling…")
            self._shell.set_status("Cancelling…")
            self._worker.cancel()
