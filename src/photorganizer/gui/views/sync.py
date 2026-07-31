"""Sync view — compare and reconcile two library roots, drive-to-drive (prompt 03).

Mirrors the wiring pattern of the other views: :func:`~photorganizer.core.sync.compare` and
:func:`~photorganizer.core.sync.execute` run on a :class:`Worker`, never on the UI thread;
:func:`~photorganizer.core.sync.plan` is pure and cheap enough to re-run on the UI thread every
time a mode/resolution control changes, so the Sync button's enabled state and the summary bar
always reflect exactly what execute() would do.

The diff is rendered as four tables (missing-in-A, missing-in-B, mismatch, corruption) rather
than one combined grouped table, so the two groups that can realistically be huge (missing
files, on a fresh backup drive) stay plain-item tables with no per-row widgets, while only the
two groups that are normally tiny (mismatch/corruption — the "your disk is dying" signal) pay
for a per-row resolution combo box. Corruption rows pre-select the healthy side and flag the bad
one; mismatch rows default to "no decision" so a real choice is required before Sync unlocks.

"Verify identical" is not a separate engine call: it re-runs the same compare() worker job and
renders the same identical/diff state, which is exactly what "did the sync actually work" means.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import QObject, Signal

from photorganizer.core.sync import (
    CaseConflict,
    DiffEntry,
    FileState,
    LibraryDiff,
    Resolution,
    SyncMode,
    SyncPlan,
    SyncReport,
    compare,
    execute,
    plan,
)
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLineEdit, QTableWidget, QWidget

    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

_MISSING_A_COLUMNS = ("Path", "Size (B)", "Modified")
_MISSING_B_COLUMNS = ("Path", "Size (A)", "Modified")
_MISMATCH_COLUMNS = ("Path", "Size A", "Size B", "Resolution")
_CORRUPTION_COLUMNS = ("Path", "Status", "Size (healthy side)", "Resolution")

#: (label, resolution) — the first entry (``None``) forces an explicit choice.
_RESOLUTION_CHOICES: tuple[tuple[str, Resolution | None], ...] = (
    ("— Decide —", None),
    ("Keep A", "keep_a"),
    ("Keep B", "keep_b"),
    ("Skip", "skip"),
)

_MODE_CHOICES: tuple[tuple[str, SyncMode], ...] = (
    ("Additive (copy only, both directions)", "additive"),
    ("Mirror (B becomes an exact copy of A)", "mirror"),
)


class _ViewSignals(QObject):
    """Internal signals for the Sync view (also a clean hook for tests)."""

    #: Emitted on the UI thread whenever a Compare/Sync job has fully settled.
    job_finished = Signal()


def _default_resolution(entry: DiffEntry) -> Resolution | None:
    """Pre-select the healthy side for corruption; force an explicit choice for mismatches."""
    if entry.status == "corrupt_a":
        return "keep_b"
    if entry.status == "corrupt_b":
        return "keep_a"
    return None


def _fmt_mtime(state: FileState) -> str:
    return datetime.fromtimestamp(state.mtime_ns / 1e9).strftime("%Y-%m-%d %H:%M:%S")


class SyncView:
    """The Sync screen. Build it, then read :attr:`widget` to mount it in the shell."""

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
            QTabWidget,
            QVBoxLayout,
            QWidget,
        )

        self._shell = shell
        self._store = store
        self._worker: Worker | None = None
        self._total_files = 0
        self._diff: LibraryDiff | None = None
        self._plan_preview: SyncPlan | None = None
        self._last_report: SyncReport | None = None
        self._resolution_combos: dict[str, QComboBox] = {}
        self.signals = _ViewSignals()
        #: Replaceable confirm hook: returns True to proceed with a mirror deletion.
        self.confirm_mirror_delete: Callable[[int], bool] = self._confirm_mirror_delete_dialog

        from photorganizer.gui.widgets import make_header, mark_variant, polish_table

        self.widget = QWidget()
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        root.addWidget(
            make_header(
                "Sync",
                "Compare two library roots (e.g. the primary drive and a backup) and "
                "reconcile them. Compare never writes; nothing is copied, overwritten, or "
                "quarantined until you press Sync.",
            )
        )

        # --- Folder pickers ----------------------------------------------------------------
        paths_box = QGroupBox("Library roots")
        paths_layout = QVBoxLayout(paths_box)

        self.a_edit = QLineEdit(store.get_str(SettingsKey.LAST_SYNC_ROOT_A))
        self.a_edit.setPlaceholderText("Root A (e.g. primary drive)")
        a_browse = QPushButton("Browse…")
        a_browse.clicked.connect(lambda: self._browse(self.a_edit))
        paths_layout.addLayout(self._labeled_row("A:", self.a_edit, a_browse))

        self.b_edit = QLineEdit(store.get_str(SettingsKey.LAST_SYNC_ROOT_B))
        self.b_edit.setPlaceholderText("Root B (e.g. backup drive)")
        b_browse = QPushButton("Browse…")
        b_browse.clicked.connect(lambda: self._browse(self.b_edit))
        paths_layout.addLayout(self._labeled_row("B:", self.b_edit, b_browse))

        root.addWidget(paths_box)

        # --- Options -------------------------------------------------------------------------
        options_box = QGroupBox("Options")
        options_layout = QHBoxLayout(options_box)

        self.mode_combo = QComboBox()
        for label, value in _MODE_CHOICES:
            self.mode_combo.addItem(label, value)
        stored_mode = store.get_str(SettingsKey.SYNC_MODE)
        index = self.mode_combo.findData(stored_mode)
        self.mode_combo.setCurrentIndex(index if index >= 0 else 0)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)

        self.allow_delete_check = QCheckBox("Allow delete (quarantine B-only files)")
        self.allow_delete_check.setToolTip(
            "Mirror mode only. Files are moved to a recovery folder, never hard-deleted."
        )
        self.allow_delete_check.setEnabled(self._current_mode() == "mirror")
        self.allow_delete_check.stateChanged.connect(lambda _v: self._recompute_plan_preview())

        options_layout.addWidget(QLabel("Mode:"))
        options_layout.addWidget(self.mode_combo)
        options_layout.addWidget(self.allow_delete_check)
        options_layout.addStretch(1)
        root.addWidget(options_box)

        # --- Action buttons --------------------------------------------------------------
        actions = QHBoxLayout()
        self.compare_btn = QPushButton("Compare")
        mark_variant(self.compare_btn, "primary")
        self.compare_btn.setToolTip("Diff the two roots by content — never writes")
        self.compare_btn.clicked.connect(self._on_compare)
        self.sync_btn = QPushButton("Sync")
        self.sync_btn.setToolTip("Apply the plan (disabled while any file needs a decision)")
        self.sync_btn.setEnabled(False)
        self.sync_btn.clicked.connect(self._on_sync)
        self.verify_btn = QPushButton("Verify identical")
        self.verify_btn.setToolTip("Re-compare and confirm the two roots now match")
        self.verify_btn.setEnabled(False)
        self.verify_btn.clicked.connect(self._on_compare)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._on_cancel)
        actions.addWidget(self.compare_btn)
        actions.addWidget(self.sync_btn)
        actions.addWidget(self.verify_btn)
        actions.addWidget(self.cancel_btn)
        actions.addStretch(1)
        root.addLayout(actions)

        # --- Identical banner (hidden unless the last compare found no differences) -------
        self.identical_banner = QLabel("")
        self.identical_banner.setStyleSheet(
            "background: #1F8A4C; color: white; font-weight: 600; "
            "border-radius: 6px; padding: 10px 14px;"
        )
        self.identical_banner.setVisible(False)
        root.addWidget(self.identical_banner)

        self.case_conflicts_label = QLabel("")
        self.case_conflicts_label.setWordWrap(True)
        self.case_conflicts_label.setStyleSheet("color: #E5484D;")
        self.case_conflicts_label.setVisible(False)
        root.addWidget(self.case_conflicts_label)

        # --- Diff tables, one per class -------------------------------------------------
        self.tabs = QTabWidget()

        self.missing_a_table = self._build_table(_MISSING_A_COLUMNS)
        self.tabs.addTab(self.missing_a_table, "Missing in A")
        self.missing_b_table = self._build_table(_MISSING_B_COLUMNS)
        self.tabs.addTab(self.missing_b_table, "Missing in B")
        self.mismatch_table = self._build_table(_MISMATCH_COLUMNS)
        self.tabs.addTab(self.mismatch_table, "Mismatches")
        self.corruption_table = self._build_table(_CORRUPTION_COLUMNS)
        self.tabs.addTab(self.corruption_table, "Corruption")

        for table in (
            self.missing_a_table,
            self.missing_b_table,
            self.mismatch_table,
            self.corruption_table,
        ):
            table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
            polish_table(table)

        root.addWidget(self.tabs, 1)

        # --- Summary bar -------------------------------------------------------------------
        self.summary_label = QLabel("No compare yet.")
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

    # --- UI helpers -----------------------------------------------------------------------

    def _build_table(self, columns: tuple[str, ...]) -> QTableWidget:
        from PySide6.QtWidgets import QTableWidget

        table = QTableWidget(0, len(columns))
        table.setHorizontalHeaderLabels(list(columns))
        return table

    def _labeled_row(self, label: str, edit: QWidget, button: QWidget) -> QHBoxLayout:
        from PySide6.QtWidgets import QHBoxLayout, QLabel

        row = QHBoxLayout()
        tag = QLabel(label)
        tag.setMinimumWidth(20)
        row.addWidget(tag)
        row.addWidget(edit, 1)
        row.addWidget(button)
        return row

    def _browse(self, edit: QLineEdit) -> None:
        from PySide6.QtWidgets import QFileDialog

        chosen = QFileDialog.getExistingDirectory(self.widget, "Select folder", edit.text())
        if chosen:
            edit.setText(chosen)

    def _path(self, edit: QLineEdit) -> Path | None:
        text = edit.text().strip()
        if not text:
            logger.warning("Select both library roots first.")
            return None
        path = Path(text)
        if not path.is_dir():
            logger.warning("Folder does not exist: %s", text)
            return None
        return path

    def _current_mode(self) -> SyncMode:
        data = self.mode_combo.currentData()
        return "mirror" if data == "mirror" else "additive"

    def _confirm_mirror_delete_dialog(self, count: int) -> bool:
        from PySide6.QtWidgets import QMessageBox

        reply = QMessageBox.question(
            self.widget,
            "Confirm mirror sync",
            f"Mirror mode will quarantine {count} file(s) that exist only on B "
            "(moved to a recovery folder, never deleted). Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _set_running(self, running: bool) -> None:
        self.compare_btn.setEnabled(not running)
        self.verify_btn.setEnabled(not running)
        self.sync_btn.setEnabled(
            not running
            and self._plan_preview is not None
            and not self._plan_preview.needs_decision
        )
        self.cancel_btn.setEnabled(running)

    def _on_mode_changed(self) -> None:
        mode = self._current_mode()
        self.allow_delete_check.setEnabled(mode == "mirror")
        if mode != "mirror":
            self.allow_delete_check.setChecked(False)
        self._store.set(SettingsKey.SYNC_MODE, mode)
        self._recompute_plan_preview()

    # --- Compare --------------------------------------------------------------------------

    def _on_compare(self) -> None:
        root_a = self._path(self.a_edit)
        root_b = self._path(self.b_edit)
        if root_a is None or root_b is None:
            return
        self._store.update(
            {
                SettingsKey.LAST_SYNC_ROOT_A: str(root_a),
                SettingsKey.LAST_SYNC_ROOT_B: str(root_b),
            }
        )
        logger.info("Comparing %s <-> %s…", root_a, root_b)
        self._shell.set_status("Comparing…")
        self.identical_banner.setVisible(False)

        captured: list[LibraryDiff] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            diff = compare(root_a, root_b, progress=rep, is_cancelled=cancel)
            captured.append(diff)
            return OperationResult(processed=len(diff.entries))

        def on_done(_result: object) -> None:
            self._set_diff(captured[0])
            self._shell.set_status("Compare complete")
            self._finish_worker()

        self._start_worker(job, on_done, drive_progress=True)

    def _set_diff(self, diff: LibraryDiff) -> None:
        self._diff = diff
        self._resolution_combos = {}

        if not diff.complete:
            logger.warning("Compare was cancelled; results are incomplete — re-run Compare.")

        if diff.is_identical:
            self._show_identical(diff)
            for table in (
                self.missing_a_table,
                self.missing_b_table,
                self.mismatch_table,
                self.corruption_table,
            ):
                table.setRowCount(0)
            self.case_conflicts_label.setVisible(False)
            self._plan_preview = None
            self._update_summary()
            return

        self.identical_banner.setVisible(False)
        self._fill_plain_table(self.missing_a_table, diff.by_status("missing_in_a"), side="b")
        self._fill_plain_table(self.missing_b_table, diff.by_status("missing_in_b"), side="a")
        self._fill_decision_table(self.mismatch_table, diff.by_status("mismatch"), corruption=False)
        corrupt = diff.by_status("corrupt_a") + diff.by_status("corrupt_b")
        self._fill_decision_table(self.corruption_table, corrupt, corruption=True)
        self._set_case_conflicts(diff.case_conflicts)
        self._recompute_plan_preview()

    def _show_identical(self, diff: LibraryDiff) -> None:
        identical = diff.by_status("identical")
        total_bytes = sum(e.a.size for e in identical if e.a is not None)
        self.identical_banner.setText(
            f"✓ Drives are identical — {len(identical):,} files, "
            f"{humanize.naturalsize(total_bytes)}"
        )
        self.identical_banner.setVisible(True)
        logger.info(
            "Drives are identical: %d file(s), %s.",
            len(identical),
            humanize.naturalsize(total_bytes),
        )

    def _fill_plain_table(
        self, table: QTableWidget, entries: list[DiffEntry], *, side: str
    ) -> None:
        from PySide6.QtWidgets import QTableWidgetItem

        table.setRowCount(len(entries))
        for row, entry in enumerate(entries):
            state = entry.a if side == "a" else entry.b
            assert state is not None
            table.setItem(row, 0, QTableWidgetItem(entry.relative_path))
            table.setItem(row, 1, QTableWidgetItem(humanize.naturalsize(state.size)))
            table.setItem(row, 2, QTableWidgetItem(_fmt_mtime(state)))

    def _fill_decision_table(
        self, table: QTableWidget, entries: list[DiffEntry], *, corruption: bool
    ) -> None:
        from PySide6.QtGui import QColor
        from PySide6.QtWidgets import QComboBox, QTableWidgetItem

        table.setRowCount(len(entries))
        for row, entry in enumerate(entries):
            table.setItem(row, 0, QTableWidgetItem(entry.relative_path))

            if corruption:
                bad_side = "A" if entry.status == "corrupt_a" else "B"
                flag = QTableWidgetItem(f"⚠ Corrupt on {bad_side}")
                flag.setForeground(QColor("#E5484D"))
                table.setItem(row, 1, flag)
                healthy = entry.b if entry.status == "corrupt_a" else entry.a
                size_text = humanize.naturalsize(healthy.size) if healthy is not None else "—"
                table.setItem(row, 2, QTableWidgetItem(size_text))
            else:
                size_a = humanize.naturalsize(entry.a.size) if entry.a is not None else "—"
                size_b = humanize.naturalsize(entry.b.size) if entry.b is not None else "—"
                table.setItem(row, 1, QTableWidgetItem(size_a))
                table.setItem(row, 2, QTableWidgetItem(size_b))

            combo = QComboBox()
            for label, value in _RESOLUTION_CHOICES:
                combo.addItem(label, value)
            default = _default_resolution(entry)
            if default is not None:
                data_index = combo.findData(default)
                if data_index >= 0:
                    combo.setCurrentIndex(data_index)
            combo.currentIndexChanged.connect(self._on_resolution_changed)
            self._resolution_combos[entry.relative_path] = combo
            table.setCellWidget(row, 3, combo)

    def _set_case_conflicts(self, conflicts: list[CaseConflict]) -> None:
        if not conflicts:
            self.case_conflicts_label.setVisible(False)
            return
        shown = conflicts[:5]
        text = "; ".join(" / ".join(c.variants) for c in shown)
        if len(conflicts) > 5:
            text += f" … and {len(conflicts) - 5} more"
        self.case_conflicts_label.setText(
            f"⚠ {len(conflicts)} case conflict(s) excluded from sync (paths differ only by "
            f"letter case — unsafe to copy automatically; rename manually): {text}"
        )
        self.case_conflicts_label.setVisible(True)

    # --- Plan preview / summary -------------------------------------------------------------

    def _on_resolution_changed(self) -> None:
        self._recompute_plan_preview()

    def _collect_resolutions(self) -> dict[str, Resolution]:
        result: dict[str, Resolution] = {}
        for rel, combo in self._resolution_combos.items():
            value = combo.currentData()
            if value is not None:
                result[rel] = value
        return result

    def _recompute_plan_preview(self) -> None:
        if self._diff is None or not self._diff.complete or self._diff.is_identical:
            self._plan_preview = None
            self._update_summary()
            self._set_running(False)
            return

        self._plan_preview = plan(
            self._diff,
            self._current_mode(),
            allow_delete=self.allow_delete_check.isChecked(),
            resolutions=self._collect_resolutions(),
        )
        self._update_summary()
        self._set_running(False)

    def _update_summary(self) -> None:
        diff = self._diff
        if diff is None:
            self.summary_label.setText("No compare yet.")
            return
        if diff.is_identical:
            self.summary_label.setText("No differences.")
            return

        count_a = sum(1 for e in diff.entries if e.a is not None)
        count_b = sum(1 for e in diff.entries if e.b is not None)
        preview = self._plan_preview
        to_sync = (
            sum(1 for i in preview.items if i.action in ("copy", "overwrite")) if preview else 0
        )
        to_sync_bytes = preview.total_copy_bytes if preview else 0
        needs = len(preview.needs_decision) if preview else 0
        self.summary_label.setText(
            f"A: {count_a:,} files · B: {count_b:,} files · "
            f"{to_sync:,} to sync ({humanize.naturalsize(to_sync_bytes)}) · "
            f"{needs:,} need decision"
        )

    # --- Sync -----------------------------------------------------------------------------

    def _on_sync(self) -> None:
        preview = self._plan_preview
        if preview is None or preview.needs_decision:
            logger.warning("Resolve all mismatches and corruption before syncing.")
            return

        quarantine_count = sum(1 for i in preview.items if i.action == "quarantine")
        if quarantine_count and not self.confirm_mirror_delete(quarantine_count):
            logger.info("Sync cancelled — mirror deletion not confirmed.")
            return

        logger.info("Starting sync (%s)…", preview.mode)
        self._shell.set_status("Syncing…")

        captured: list[SyncReport] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            report = execute(preview, progress=rep, is_cancelled=cancel)
            captured.append(report)
            return OperationResult(
                processed=report.copied + report.overwritten + report.quarantined,
                skipped=report.skipped + report.needs_decision,
                failed=report.failed,
                total_bytes=report.total_bytes,
                duration_seconds=report.duration_seconds,
                failed_files=[Path(f.relative_path) for f in report.failed_files],
            )

        def on_done(_result: object) -> None:
            self._last_report = captured[0]
            self._show_sync_summary(captured[0])
            self._shell.set_status("Done")
            self._finish_worker()

        self._start_worker(job, on_done, drive_progress=True)

    def _show_sync_summary(self, report: SyncReport) -> None:
        speed = (
            humanize.naturalsize(report.total_bytes / report.duration_seconds) + "/s"
            if report.duration_seconds > 0
            else "—"
        )
        self.summary_label.setText(
            f"Synced: {report.copied} copied, {report.overwritten} overwritten, "
            f"{report.quarantined} quarantined, {report.failed} failed — "
            f"{humanize.naturalsize(report.total_bytes)} in "
            f"{humanize.naturaldelta(report.duration_seconds)} ({speed}). "
            "Press Verify identical to confirm."
        )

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

        worker.finished.connect(on_done)
        worker.failed.connect(self._on_failed)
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
        if self._total_files:
            self._shell.set_status(f"Hashing {files_done:,}/{self._total_files:,}…")

    def _on_failed(self, message: str) -> None:
        logger.error("Sync operation failed: %s", message)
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
