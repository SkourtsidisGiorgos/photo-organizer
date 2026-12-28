"""Sync view — compare and reconcile two library roots, drive-to-drive (prompt 03).

Mirrors the wiring pattern of the other views: :func:`~photorganizer.core.sync.compare` and
:func:`~photorganizer.core.sync.execute` run on a :class:`Worker`, never on the UI thread;
:func:`~photorganizer.core.sync.plan` is pure and cheap enough to re-run on the UI thread every
time a mode/resolution control changes, so the Sync button's enabled state and the summary bar
always reflect exactly what execute() would do.

The diff is rendered as one table per kind of difference rather than one combined grouped table,
so the groups that can realistically be huge (missing files, on a fresh backup drive; moved
files, after reorganizing one drive) stay plain-item tables with no per-row widgets, while only
the two groups that are normally tiny (mismatch/corruption — the "your disk is dying" signal) pay
for a per-row resolution combo box. Moved and deleted files are decided for all at once.
Corruption rows pre-select the healthy side and flag the bad one; mismatch rows default to "no
decision" so a real choice is required before Sync unlocks.

A plan is good for one sync of the two folders it was made for: syncing, or picking another
folder, throws it away. Plans that look like a mistake (see ``SyncPlan.risks``) need an extra yes.

"Verify identical" is not a separate engine call: it re-runs the same compare() worker job and
renders the same identical/diff state, which is exactly what "did the sync actually work" means.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import QObject, Signal

from photorganizer.core.sync import (
    CaseConflict,
    DeletionPolicy,
    DiffEntry,
    FileState,
    Layout,
    LibraryDiff,
    Resolution,
    SyncMode,
    SyncPlan,
    SyncReport,
    compare,
    execute,
    plan,
)
from photorganizer.gui.views.settings import SettingsKey, SettingsStore, follow_library
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLineEdit, QTableWidget, QWidget

    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

_MISSING_A_COLUMNS = ("Path", "Size", "Modified")
_MISSING_B_COLUMNS = ("Path", "Size", "Modified")
_MISMATCH_COLUMNS = ("Path", "Size A", "Size B", "Resolution")
_CORRUPTION_COLUMNS = ("Path", "Status", "Size (healthy side)", "Resolution")
_MOVED_COLUMNS = ("Path on A", "Path on B", "Size")
_DELETED_COLUMNS = ("Path", "Deleted from", "Still on", "Size")
_UNREADABLE_COLUMNS = ("Path", "Can't be read on")

#: (label, resolution) — the first entry (``None``) forces an explicit choice.
_RESOLUTION_CHOICES: tuple[tuple[str, Resolution | None], ...] = (
    ("— Decide —", None),
    ("Keep A", "keep_a"),
    ("Keep B", "keep_b"),
    ("Skip", "skip"),
)

_MODE_CHOICES: tuple[tuple[str, SyncMode], ...] = (
    ("Copy what is missing, both ways", "additive"),
    ("Make B an exact copy of A", "mirror"),
)


#: What to do with files both drives have, in different folders.
_LAYOUT_CHOICES: tuple[tuple[str, Layout | None], ...] = (
    ("Leave them", None),
    ("Use A's folders", "keep_a"),
    ("Use B's folders", "keep_b"),
)

#: What to do with files that were deleted from one drive with this app. Additive mode only.
_DELETION_CHOICES: tuple[tuple[str, DeletionPolicy | None], ...] = (
    ("Leave them", None),
    ("Delete the other copy too (to its trash)", "apply"),
    ("Restore the deleted copy", "restore"),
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


def _fmt_size(entry: DiffEntry) -> str:
    state = entry.a or entry.b
    return humanize.naturalsize(state.size) if state is not None else "—"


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
        self._verb = "Comparing"
        self._diff: LibraryDiff | None = None
        self._plan_preview: SyncPlan | None = None
        self._last_report: SyncReport | None = None
        self._resolution_combos: dict[str, QComboBox] = {}
        self.signals = _ViewSignals()
        #: Replaceable confirm hook: returns True to proceed with moving files to the trash.
        self.confirm_mirror_delete: Callable[[int], bool] = self._confirm_mirror_delete_dialog
        #: Replaceable confirm hook: returns True to run a plan that looks like a mistake.
        self.confirm_risks: Callable[[list[str]], bool] = self._confirm_risks_dialog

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
                "Sync",
                "Shows how the two drives differ, and lets you decide about each difference. "
                "Nothing is copied, replaced or deleted until you press Sync. For the usual "
                "routine, the Backup page is enough.",
            )
        )

        # --- Folder pickers ----------------------------------------------------------------
        paths_box = QGroupBox("Drives")
        paths_layout = QVBoxLayout(paths_box)

        self.a_edit = QLineEdit(store.get_str(SettingsKey.LAST_SYNC_ROOT_A))
        self.a_edit.setPlaceholderText("The folder with your photos on the first drive")
        a_browse = self._a_browse = QPushButton("Browse…")
        a_browse.clicked.connect(lambda: self._browse(self.a_edit))
        paths_layout.addLayout(self._labeled_row("Drive A:", self.a_edit, a_browse))

        self.b_edit = QLineEdit(store.get_str(SettingsKey.LAST_SYNC_ROOT_B))
        self.b_edit.setPlaceholderText("The folder with your photos on the second drive")
        b_browse = self._b_browse = QPushButton("Browse…")
        b_browse.clicked.connect(lambda: self._browse(self.b_edit))
        paths_layout.addLayout(self._labeled_row("Drive B:", self.b_edit, b_browse))
        for edit, key in (
            (self.a_edit, SettingsKey.LAST_SYNC_ROOT_A),
            (self.b_edit, SettingsKey.LAST_SYNC_ROOT_B),
        ):
            follow_library(shell, "Sync", edit, functools.partial(store.get_str, key))

        root.addWidget(paths_box)

        # --- Options -------------------------------------------------------------------------
        options_box = QGroupBox("Options")
        options_layout = QVBoxLayout(options_box)
        mode_row = QHBoxLayout()
        options_layout.addLayout(mode_row)

        self.mode_combo = QComboBox()
        for label, value in _MODE_CHOICES:
            self.mode_combo.addItem(label, value)
        stored_mode = store.get_str(SettingsKey.SYNC_MODE)
        index = self.mode_combo.findData(stored_mode)
        self.mode_combo.setCurrentIndex(index if index >= 0 else 0)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)

        self.allow_delete_check = QCheckBox("Also delete what only B has")
        self.allow_delete_check.setToolTip(
            "Only when B becomes an exact copy of A. The files go to B's trash."
        )
        self.allow_delete_check.setEnabled(self._current_mode() == "mirror")
        self.allow_delete_check.stateChanged.connect(lambda _v: self._recompute_plan_preview())

        self.deep_verify_check = QCheckBox("Read every file (takes hours, finds damage)")
        self.deep_verify_check.setToolTip(
            "Off: files whose size and date haven't changed since the last compare are trusted. "
            "On: every file on both drives is read again. Use the next time you press Compare."
        )

        mode_row.addWidget(QLabel("Mode:"))
        mode_row.addWidget(self.mode_combo)
        mode_row.addWidget(self.allow_delete_check)
        mode_row.addWidget(self.deep_verify_check)
        mode_row.addStretch(1)

        # Neither choice is remembered: what was right for one sync may be wrong for the next.
        self.layout_combo = QComboBox()
        for label, layout_choice in _LAYOUT_CHOICES:
            self.layout_combo.addItem(label, layout_choice)
        self.deletions_combo = QComboBox()
        for label, deletion_choice in _DELETION_CHOICES:
            self.deletions_combo.addItem(label, deletion_choice)
        self.deletions_combo.setEnabled(self._current_mode() == "additive")
        self.layout_combo.currentIndexChanged.connect(lambda _i: self._recompute_plan_preview())
        self.deletions_combo.currentIndexChanged.connect(lambda _i: self._recompute_plan_preview())

        choices_row = QHBoxLayout()
        choices_row.addWidget(QLabel("Files in different folders:"))
        choices_row.addWidget(self.layout_combo)
        choices_row.addWidget(QLabel("Files deleted from one drive:"))
        choices_row.addWidget(self.deletions_combo)
        choices_row.addStretch(1)
        options_layout.addLayout(choices_row)
        root.addWidget(options_box)

        # --- Action buttons --------------------------------------------------------------
        actions = QHBoxLayout()
        self.compare_btn = QPushButton("Compare")
        mark_variant(self.compare_btn, "primary")
        self.compare_btn.setToolTip("Find the differences. Changes no photos.")
        self.compare_btn.clicked.connect(self._on_compare)
        self.sync_btn = QPushButton("Sync")
        self.sync_btn.setToolTip("Do it. Not possible while a file needs your decision.")
        self.sync_btn.setEnabled(False)
        self.sync_btn.clicked.connect(self._on_sync)
        self.verify_btn = QPushButton("Check again")
        self.verify_btn.setToolTip(
            "Compare again, to be sure that both drives have the same files now"
        )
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
        self.tabs.addTab(self.missing_a_table, "Only on B")
        self.missing_b_table = self._build_table(_MISSING_B_COLUMNS)
        self.tabs.addTab(self.missing_b_table, "Only on A")
        self.mismatch_table = self._build_table(_MISMATCH_COLUMNS)
        self.tabs.addTab(self.mismatch_table, "Different")
        self.corruption_table = self._build_table(_CORRUPTION_COLUMNS)
        self.tabs.addTab(self.corruption_table, "Damaged")
        self.moved_table = self._build_table(_MOVED_COLUMNS)
        self.tabs.addTab(self.moved_table, "Moved")
        self.deleted_table = self._build_table(_DELETED_COLUMNS)
        self.tabs.addTab(self.deleted_table, "Deleted")
        self.unreadable_table = self._build_table(_UNREADABLE_COLUMNS)
        self.tabs.addTab(self.unreadable_table, "Unreadable")
        #: Every table in tab order; the matching tab titles get a row count appended.
        self._tables = (
            self.missing_a_table,
            self.missing_b_table,
            self.mismatch_table,
            self.corruption_table,
            self.moved_table,
            self.deleted_table,
            self.unreadable_table,
        )
        self._tab_titles = [self.tabs.tabText(i) for i in range(self.tabs.count())]

        for table in self._tables:
            table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            polish_table(table)
            fit_columns(table, *((0, 1) if table is self.moved_table else (0,)))
            say_when_empty(table, "Nothing here.")

        self.tabs.setMinimumHeight(220)
        root.addWidget(self.tabs, 1)

        # --- Summary bar -------------------------------------------------------------------
        self.summary_label = QLabel("No compare yet.")
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        self.a_edit.textChanged.connect(self._forget_diff)
        self.b_edit.textChanged.connect(self._forget_diff)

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
            "Confirm removals",
            f"This sync moves {count} file(s) to the trash of the drive they are on. "
            "They can be restored from Settings → Trash. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _confirm_risks_dialog(self, risks: list[str]) -> bool:
        from PySide6.QtWidgets import QMessageBox

        reply = QMessageBox.warning(
            self.widget,
            "This sync may be a mistake",
            "\n\n".join([*risks, "Sync anyway?"]),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _set_running(self, running: bool) -> None:
        for control in (self.a_edit, self.b_edit, self._a_browse, self._b_browse):
            control.setEnabled(not running)
        self.compare_btn.setEnabled(not running)
        self.verify_btn.setEnabled(not running)
        self.sync_btn.setEnabled(
            not running and self._plan_preview is not None and not self._plan_preview.needs_decision
        )
        self.cancel_btn.setEnabled(running)

    def _on_mode_changed(self) -> None:
        mode = self._current_mode()
        self.allow_delete_check.setEnabled(mode == "mirror")
        self.deletions_combo.setEnabled(mode == "additive")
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
        self._verb = "Comparing"
        self._forget_diff()
        deep_verify = self.deep_verify_check.isChecked()

        captured: list[LibraryDiff] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            diff = compare(
                root_a, root_b, deep_verify=deep_verify, progress=rep, is_cancelled=cancel
            )
            captured.append(diff)
            return OperationResult(processed=len(diff.entries))

        def on_done(_result: object) -> None:
            self._set_diff(captured[0])
            self._shell.set_status("Compare complete")
            self._finish_worker()

        self._start_worker(job, on_done, drive_progress=True)

    def show_diff(self, diff: LibraryDiff) -> None:
        """Show a compare that was made elsewhere, ready to be decided on."""
        if self._worker is not None:
            return
        self.a_edit.setText(str(diff.root_a))
        self.b_edit.setText(str(diff.root_b))
        self._set_diff(diff)

    def _forget_diff(self) -> None:
        """Drop the last compare and its plan, so Sync needs a new compare."""
        self._diff = None
        self._plan_preview = None
        self.identical_banner.setVisible(False)
        self.case_conflicts_label.setVisible(False)
        self._fill_tables(None)
        self._update_summary()
        self.sync_btn.setEnabled(False)

    def _set_diff(self, diff: LibraryDiff) -> None:
        self._diff = diff
        if not diff.complete:
            logger.warning("Compare was cancelled; results are incomplete — re-run Compare.")
        self._fill_tables(diff)
        self._set_case_conflicts(diff.case_conflicts)
        self.identical_banner.setVisible(False)
        if diff.is_identical:
            self._show_identical(diff)
        filled = [i for i, table in enumerate(self._tables) if table.rowCount()]
        if filled and self.tabs.currentIndex() not in filled:
            self.tabs.setCurrentIndex(filled[0])
        self._recompute_plan_preview()

    def _fill_tables(self, diff: LibraryDiff | None) -> None:
        """Show ``diff`` (or nothing) in the tables, with a count on each tab."""
        self._resolution_combos = {}
        found = diff if diff is not None else LibraryDiff(root_a=Path(), root_b=Path())
        self._fill_plain_table(self.missing_a_table, found.by_status("missing_in_a"), side="b")
        self._fill_plain_table(self.missing_b_table, found.by_status("missing_in_b"), side="a")
        self._fill_decision_table(
            self.mismatch_table, found.by_status("mismatch"), corruption=False
        )
        corrupt = found.by_status("corrupt_a") + found.by_status("corrupt_b")
        self._fill_decision_table(self.corruption_table, corrupt, corruption=True)
        self._fill_text_table(
            self.moved_table,
            [(e.relative_path, e.path_in_b or "", _fmt_size(e)) for e in found.by_status("moved")],
        )
        self._fill_text_table(
            self.deleted_table,
            [
                (e.relative_path, gone, kept, _fmt_size(e))
                for gone, kept, status in (("A", "B", "deleted_in_a"), ("B", "A", "deleted_in_b"))
                for e in found.entries
                if e.status == status
            ],
        )
        self._fill_text_table(
            self.unreadable_table,
            [(f"{folder}/ (whole folder)", "A") for folder in found.unreadable_dirs_a]
            + [(f"{folder}/ (whole folder)", "B") for folder in found.unreadable_dirs_b]
            + [
                (e.relative_path, " and ".join(e.unreadable_on))
                for e in found.by_status("unreadable")
            ],
        )
        for i, (table, title) in enumerate(zip(self._tables, self._tab_titles, strict=True)):
            rows = table.rowCount()
            self.tabs.setTabText(i, f"{title} ({rows:,})" if rows else title)

    def _fill_text_table(self, table: QTableWidget, rows: Sequence[tuple[str, ...]]) -> None:
        from PySide6.QtWidgets import QTableWidgetItem

        table.setRowCount(len(rows))
        for row, cells in enumerate(rows):
            for col, text in enumerate(cells):
                table.setItem(row, col, QTableWidgetItem(text))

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
            layout=self.layout_combo.currentData(),
            deletions=self.deletions_combo.currentData(),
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
        if not diff.complete:
            self.summary_label.setText(
                "The compare was stopped before the end, so this list is incomplete. "
                "Compare again to sync."
            )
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
            f"{needs:,} need decision" + "".join(f" · {note}" for note in self._summary_notes(diff))
        )

    def _summary_notes(self, diff: LibraryDiff) -> list[str]:
        """What else the user should know: removals, and differences the plan leaves alone."""
        items = self._plan_preview.items if self._plan_preview is not None else []
        moves = sum(1 for i in items if i.action == "move")
        removals = sum(1 for i in items if i.action == "quarantine")
        left = [i.reason for i in items if i.action == "skip"]
        moved_left = left.count("moved")
        deleted_left = left.count("deleted_in_a") + left.count("deleted_in_b")
        unreadable = (
            diff.counts["unreadable"] + len(diff.unreadable_dirs_a) + len(diff.unreadable_dirs_b)
        )
        notes = (
            (moves, f"{moves:,} to move to the other drive's folder"),
            (removals, f"{removals:,} to move to the trash"),
            (moved_left, f"{moved_left:,} in different folders, left alone"),
            (deleted_left, f"{deleted_left:,} deleted from one drive, left alone"),
            (unreadable, f"⚠ {unreadable:,} can't be read"),
        )
        return [text for count, text in notes if count]

    # --- Sync -----------------------------------------------------------------------------

    def _on_sync(self) -> None:
        preview = self._plan_preview
        if preview is None or preview.needs_decision:
            logger.warning("Resolve all mismatches and corruption before syncing.")
            return

        quarantine_count = sum(1 for i in preview.items if i.action == "quarantine")
        if quarantine_count and not self.confirm_mirror_delete(quarantine_count):
            logger.info("Sync cancelled — removals not confirmed.")
            return
        if preview.risks and not self.confirm_risks(preview.risks):
            logger.info("Sync cancelled — risks not accepted.")
            return

        logger.info("Starting sync (%s)…", preview.mode)
        self._shell.set_status("Syncing…")
        self._verb = "Syncing"

        captured: list[SyncReport] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            # Reaching this point means the user has seen the risks, if any, and said yes.
            report = execute(preview, accept_risks=True, progress=rep, is_cancelled=cancel)
            captured.append(report)
            return OperationResult(
                processed=report.copied + report.overwritten + report.moved + report.quarantined,
                skipped=report.skipped + report.needs_decision,
                failed=report.failed,
                total_bytes=report.total_bytes,
                duration_seconds=report.duration_seconds,
                failed_files=[Path(f.relative_path) for f in report.failed_files],
            )

        def on_done(_result: object) -> None:
            self._last_report = captured[0]
            self._forget_diff()  # the drives changed; that plan must not run again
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
        parts = [
            f"{report.copied} copied",
            f"{report.overwritten} overwritten",
            f"{report.moved} moved",
            f"{report.quarantined} moved to the trash",
            f"{report.failed} failed",
        ]
        if report.unreadable:
            parts.append(f"⚠ {report.unreadable} unreadable, not synced")
        self.summary_label.setText(
            f"{'Sync stopped early' if report.cancelled else 'Synced'}: {', '.join(parts)} — "
            f"{humanize.naturalsize(report.total_bytes)} in "
            f"{humanize.naturaldelta(report.duration_seconds)} ({speed}). "
            + (
                "Replaced and removed files can be restored from Settings → Trash. "
                if report.trash_operations
                else ""
            )
            + "Press Verify identical to confirm."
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
        if self._total_files:
            self._shell.set_status(f"{self._verb} {files_done:,}/{self._total_files:,}…")

    def _on_failed(self, message: str) -> None:
        logger.error("%s failed: %s", self._verb, message)
        self._forget_diff()
        self.summary_label.setText(f"⚠ {self._verb} failed: {message}")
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
