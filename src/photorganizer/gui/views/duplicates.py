"""Interactive duplicate review (prompt 06).

Lives as the **Duplicates** tab inside the Clean view (``gui/views/clean.py``), replacing
the old plain-table sub-section. Deduplication is one of Clean's four cleanup flows and the
review stage is a richer Scan+Delete for that same tab — it doesn't need its own entry in
``gui/app.py``'s sidebar (which is reserved for whole-workflow destinations: Import,
Organize, Clean, Convert, Sync, Settings). Keeping it inside Clean also means the Undo
affordance, folder picker, and worker-driven Scan/Delete pattern established there carry
over instead of being reinvented for a fifth top-level section.

Layout: a group list on the left (cheap text rows — "Group 3 of 41 — 4 copies, 3 will be
deleted, saves 24.6 MB" — so 1000+ groups cost nothing extra; only the *currently selected*
group's handful of members ever get thumbnails decoded) and a detail panel on the right
(member table with thumbnail/name/folder/size/dimensions/taken-date, a keep checkbox per
row, and bulk pickers). Thumbnails decode lazily on a :class:`~photorganizer.gui.workers.
Worker` via :mod:`photorganizer.core.thumbnails` and are discarded if the user has already
moved on to a different group by the time they arrive.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import humanize
from PySide6.QtCore import QObject, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QLabel, QTableWidget

from photorganizer.core import library, remove, thumbnails
from photorganizer.core.dedupe import (
    BulkStrategy,
    Dedupe,
    GroupSelection,
    ReviewGroup,
    choose_keeper,
    delete_reviewed,
)
from photorganizer.gui.views.other_drive import OtherDrive
from photorganizer.gui.views.settings import SettingsKey, SettingsStore, follow_library
from photorganizer.gui.widgets import date_note, picture_icon
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow

logger = logging.getLogger(__name__)

_COL_KEEP, _COL_THUMB, _COL_NAME, _COL_FOLDER, _COL_SIZE, _COL_DIMS, _COL_TAKEN = range(7)
_COLUMNS = ("Keep", "", "Filename", "Folder", "Size", "Dimensions", "Taken")
_THUMB_ICON_SIZE = 64

_BULK_LABELS: tuple[tuple[str, BulkStrategy], ...] = (
    ("Suggested", "suggested"),
    ("Newest", "newest"),
    ("Oldest", "oldest"),
    ("Largest", "largest"),
)


class _ReviewSignals(QObject):
    """Internal signals for the review section — also a clean hook for tests."""

    #: Emitted on the UI thread once a Scan job has fully settled.
    scan_finished = Signal()
    #: Emitted on the UI thread once a Delete or Undo job has fully settled.
    delete_finished = Signal()
    #: Emitted with the group index once that group's thumbnails have all been set.
    thumbnails_loaded = Signal(int)


class _MemberTable(QTableWidget):
    """The per-group member table: adds keyboard picking and open-in-viewer.

    Arrow-key row navigation is Qt's default behavior for a table with a selection model —
    nothing extra is needed for that. This subclass only adds what Qt doesn't give for free:
    Space/Enter re-picks the focused row as keeper, and double-click opens the file.
    """

    pick_keeper_requested = Signal(int)
    open_requested = Signal(int)

    def __init__(self) -> None:
        super().__init__(0, len(_COLUMNS))
        self.cellDoubleClicked.connect(lambda row, _col: self.open_requested.emit(row))

    def keyPressEvent(self, event: object) -> None:
        from PySide6.QtGui import QKeyEvent

        assert isinstance(event, QKeyEvent)
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            row = self.currentRow()
            if row >= 0:
                self.pick_keeper_requested.emit(row)
            return
        super().keyPressEvent(event)


class DuplicatesReviewSection:
    """The Duplicates tab: find groups, review side by side, delete through trash.

    The Similar photos tab is a subclass. It has its own layout, finds and deletes in its own way
    (see "What another kind of review does differently"), and shares everything else.
    """

    _THINGS = "duplicate(s)"
    _MEMBERS = "copies"
    _NOTHING_CHOSEN = "Delete duplicates"
    _DELETE = staticmethod(delete_reviewed)

    def __init__(self, shell: MainWindow, store: SettingsStore) -> None:
        from PySide6.QtWidgets import QLineEdit, QListWidget, QPushButton, QWidget

        from photorganizer.gui.widgets import mark_variant

        self._shell = shell
        self._store = store
        self._worker: Worker | None = None
        self._total_files = 0
        self._thumb_workers: list[Worker] = []
        self._directory: Path | None = None
        self._review_groups: list[ReviewGroup] = []
        self._selections: list[GroupSelection] = []
        self._keeper_index: list[int] = []
        self._current_group = -1
        self._thumbnail_paths: dict[int, Path] = {}
        self.signals = _ReviewSignals()
        #: Replaceable confirm hook (files, bytes) -> proceed?; tests swap this out.
        self.confirm_delete: Callable[[int, int], bool] = self._confirm_delete_dialog

        self.widget = QWidget()
        self.dir_edit = QLineEdit()
        find = functools.partial(store.library, SettingsKey.LAST_CLEAN_DIR)
        follow_library(shell, "Clean", self.dir_edit, find)
        self.dir_edit.setPlaceholderText("Folder to scan")
        self.browse_btn = QPushButton("Browse…")
        self.browse_btn.clicked.connect(self._on_browse)
        self.scan_btn = QPushButton("Find duplicates")
        mark_variant(self.scan_btn, "primary")
        self.scan_btn.clicked.connect(self._on_scan)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._on_cancel)
        self.other = OtherDrive(shell, store, self.dir_edit)
        self._last_report: remove.RemoveReport | None = None
        self.totals_label = QLabel("No scan yet.")
        self.totals_label.setWordWrap(True)
        self.group_list = QListWidget()
        self.group_list.setMinimumWidth(180)
        self.group_list.setMaximumWidth(340)
        self.group_list.currentRowChanged.connect(self._on_group_selected)
        self.delete_btn = QPushButton(self._NOTHING_CHOSEN)
        mark_variant(self.delete_btn, "danger")
        self.delete_btn.setEnabled(False)
        self.delete_btn.clicked.connect(self._on_delete)
        self.undo_btn = QPushButton("Undo")
        mark_variant(self.undo_btn, "primary")
        self.undo_btn.setVisible(False)
        self.undo_btn.clicked.connect(self._on_undo)
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        self._build_layout()

    def _build_layout(self) -> None:
        from PySide6.QtWidgets import (
            QAbstractItemView,
            QComboBox,
            QHBoxLayout,
            QHeaderView,
            QPushButton,
            QSizePolicy,
            QSpinBox,
            QSplitter,
            QVBoxLayout,
            QWidget,
        )

        from photorganizer.gui.widgets import polish_table, say_when_empty

        root = QVBoxLayout(self.widget)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        root.addLayout(self.other.rows(self.browse_btn, self.scan_btn, self.cancel_btn))

        options_layout = QHBoxLayout()
        self.min_size_spin = QSpinBox()
        self.min_size_spin.setRange(0, 1_000_000_000)
        self.min_size_spin.setSuffix(" bytes")
        self.min_size_spin.setValue(1024)
        options_layout.addWidget(QLabel("Ignore files under:"))
        options_layout.addWidget(self.min_size_spin)

        self.default_strategy_combo = QComboBox()
        for label, value in _BULK_LABELS:
            self.default_strategy_combo.addItem(label, value)
        self._select_data(
            self.default_strategy_combo, self._store.get_str(SettingsKey.DUPLICATE_BULK_STRATEGY)
        )
        self.default_strategy_combo.currentIndexChanged.connect(self._on_default_strategy_changed)
        options_layout.addWidget(QLabel("Keep from each group:"))
        options_layout.addWidget(self.default_strategy_combo)
        options_layout.addStretch(1)
        root.addLayout(options_layout)

        root.addWidget(self.totals_label)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        splitter.addWidget(self.group_list)

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)

        bulk_row = QHBoxLayout()
        bulk_row.addWidget(QLabel("In every group, keep:"))
        for label, strategy in _BULK_LABELS:
            btn = QPushButton(label)
            btn.clicked.connect(lambda _checked=False, s=strategy: self._apply_bulk(s))
            bulk_row.addWidget(btn)
        reset_btn = QPushButton("Reset this group")
        reset_btn.clicked.connect(self._reset_current_group)
        bulk_row.addWidget(reset_btn)
        bulk_row.addStretch(1)
        detail_layout.addLayout(bulk_row)

        self.table = _MemberTable()
        self.table.setHorizontalHeaderLabels(list(_COLUMNS))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setIconSize(QSize(_THUMB_ICON_SIZE, _THUMB_ICON_SIZE))
        header = self.table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(_COL_NAME, QHeaderView.ResizeMode.Stretch)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.pick_keeper_requested.connect(self._pick_keeper)
        self.table.open_requested.connect(self._on_open_requested)
        polish_table(self.table)
        say_when_empty(self.table, "The copies of the group you choose on the left show up here.")
        self.table.setMinimumHeight(220)
        self.table.verticalHeader().setDefaultSectionSize(_THUMB_ICON_SIZE + 8)
        self.table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        detail_layout.addWidget(self.table, 1)

        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter, 1)

        delete_row = QHBoxLayout()
        delete_row.addWidget(self.delete_btn)
        delete_row.addWidget(self.undo_btn)
        delete_row.addStretch(1)
        root.addLayout(delete_row)

        root.addWidget(self.summary_label)

    # --- What another kind of review does differently -----------------------------------

    def _find_groups(
        self, directory: Path
    ) -> Callable[[QtProgressReporter, CancelToken], list[ReviewGroup]]:
        """What to run in the background to find the groups. Called on the UI thread."""
        engine = self._build_dedupe(directory)

        def find(rep: QtProgressReporter, cancel: CancelToken) -> list[ReviewGroup]:
            groups = engine.find(reporter=rep, is_cancelled=cancel)
            return engine.enrich(groups, is_cancelled=cancel)

        return find

    def _select_after_scan(self) -> None:
        strategy: BulkStrategy = self._store.get_str(  # type: ignore[assignment]
            SettingsKey.DUPLICATE_BULK_STRATEGY
        )
        self._apply_bulk(strategy)

    def _delete_chosen(
        self, directory: Path
    ) -> Callable[[QtProgressReporter, CancelToken], OperationResult]:
        """What to run in the background to delete what is chosen. Called on the UI thread."""
        root = library.find_root(directory) or directory
        groups, selections = list(self._review_groups), list(self._selections)
        other = self.other.path_for(directory)

        def delete(rep: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
            report = self._DELETE(root, groups, selections, other_root=other, reporter=rep)
            self._last_report = report
            return OperationResult(
                processed=len(report.library.deleted),
                failed=len(report.library.failed),
                total_bytes=report.library.freed_bytes,
                operation_id=report.library.operation_id,
            )

        return delete

    def _clear_members(self) -> None:
        self.table.setRowCount(0)

    def _set_picture(self, row: int, path: Path) -> None:
        item = self.table.item(row, _COL_THUMB)
        if item is not None:
            item.setIcon(picture_icon(path))

    # --- small helpers ----------------------------------------------------------------

    @staticmethod
    def _select_data(combo: object, data: str) -> None:
        from PySide6.QtWidgets import QComboBox

        assert isinstance(combo, QComboBox)
        index = combo.findData(data)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _on_browse(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        chosen = QFileDialog.getExistingDirectory(
            self.widget, "Select folder", self.dir_edit.text()
        )
        if chosen:
            self.dir_edit.setText(chosen)

    def _directory_from_edit(self) -> Path | None:
        text = self.dir_edit.text().strip()
        if not text:
            logger.warning("Select a folder to scan first.")
            return None
        path = Path(text)
        if not path.is_dir():
            logger.warning("Folder does not exist: %s", text)
            return None
        self._store.set(SettingsKey.LAST_CLEAN_DIR, text)
        return path

    def _confirm_delete_dialog(self, files: int, total_bytes: int) -> bool:
        assert self._directory is not None
        return self.other.ask(self.widget, self._directory, files, total_bytes)

    def _on_default_strategy_changed(self) -> None:
        self._store.set(
            SettingsKey.DUPLICATE_BULK_STRATEGY, self.default_strategy_combo.currentData()
        )

    # --- Scan ---------------------------------------------------------------------------

    def _build_dedupe(self, directory: Path) -> Dedupe:
        return Dedupe(directory, min_size=self.min_size_spin.value())

    def _on_scan(self) -> None:
        directory = self._directory_from_edit()
        if directory is None:
            return
        logger.info("Scanning %s for duplicate groups…", directory)
        self._shell.set_status("Scanning…")
        find = self._find_groups(directory)
        captured: list[ReviewGroup] = []

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            captured.extend(find(rep, cancel))
            return OperationResult(processed=len(captured))

        def on_done(_result: object) -> None:
            self._directory = directory
            self._review_groups = captured
            self._selections = [GroupSelection() for _ in captured]
            self._keeper_index = [0] * len(captured)
            self._select_after_scan()
            logger.info("Found %d duplicate group(s).", len(captured))
            self._shell.set_status("Done")
            self._finish_worker()
            self.signals.scan_finished.emit()

        self._start_worker(job, on_done)

    # --- Group list / detail --------------------------------------------------------

    def _group_summary(self, index: int) -> str:
        group = self._review_groups[index]
        selection = self._selections[index]
        to_delete = selection.to_delete(group)
        total = len(self._review_groups)
        if not to_delete:
            return f"{index + 1} of {total}: {len(group.members)} {self._MEMBERS}\nKeep all"
        reclaim = humanize.naturalsize(sum(m.size for m in to_delete))
        return (
            f"{index + 1} of {total}: {len(group.members)} {self._MEMBERS}\n"
            f"Delete {len(to_delete)}, saves {reclaim}"
        )

    def _refresh_group_list(self) -> None:
        self.group_list.blockSignals(True)
        current = self.group_list.currentRow()
        self.group_list.clear()
        for i in range(len(self._review_groups)):
            self.group_list.addItem(self._group_summary(i))
        self.group_list.blockSignals(False)
        if 0 <= current < self.group_list.count():
            self.group_list.setCurrentRow(current)
        elif self._review_groups:
            self.group_list.setCurrentRow(0)
        self._update_totals()

    def _refresh_current_list_item(self) -> None:
        if 0 <= self._current_group < self.group_list.count():
            item = self.group_list.item(self._current_group)
            if item is not None:
                item.setText(self._group_summary(self._current_group))
        self._update_totals()

    def _totals(self) -> tuple[int, int]:
        files = 0
        total_bytes = 0
        for group, selection in zip(self._review_groups, self._selections, strict=True):
            to_delete = selection.to_delete(group)
            files += len(to_delete)
            total_bytes += sum(m.size for m in to_delete)
        return files, total_bytes

    def _update_totals(self) -> None:
        files, total_bytes = self._totals()
        if not self._review_groups:
            self.totals_label.setText("No scan yet.")
            self.delete_btn.setEnabled(False)
            self.delete_btn.setText(self._NOTHING_CHOSEN)
            return
        self.totals_label.setText(
            f"{len(self._review_groups)} group(s) found — delete {files} file(s), "
            f"{humanize.naturalsize(total_bytes)} → trash"
        )
        self.delete_btn.setEnabled(files > 0)
        self.delete_btn.setText(
            f"Delete {files} {self._THINGS}, {humanize.naturalsize(total_bytes)} → trash"
            if files
            else self._NOTHING_CHOSEN
        )

    def _on_group_selected(self, row: int) -> None:
        self._current_group = row
        if row < 0 or row >= len(self._review_groups):
            self._clear_members()
            return
        self._thumbnail_paths = {}
        self._populate_detail_rows()
        self._load_thumbnails(row)

    def _populate_detail_rows(self) -> None:
        from PySide6.QtWidgets import QTableWidgetItem

        group = self._review_groups[self._current_group]
        selection = self._selections[self._current_group]
        keeper = self._keeper_index[self._current_group]
        root = library.find_root(self._directory) if self._directory is not None else None

        self.table.blockSignals(True)
        self.table.setRowCount(len(group.members))
        for row, member in enumerate(group.members):
            keep_item = QTableWidgetItem()
            keep_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            keep_item.setCheckState(
                Qt.CheckState.Checked if row in selection.kept else Qt.CheckState.Unchecked
            )
            self.table.setItem(row, _COL_KEEP, keep_item)

            thumb_item = QTableWidgetItem()
            cached = self._thumbnail_paths.get(row)
            if cached is not None:
                thumb_item.setIcon(picture_icon(cached))
            self.table.setItem(row, _COL_THUMB, thumb_item)

            name = member.path.name
            if row == keeper:
                name = f"★ {name}"
            self.table.setItem(row, _COL_NAME, QTableWidgetItem(name))
            folder = member.path.parent
            if root is not None and folder.is_relative_to(root):
                folder = folder.relative_to(root)
            folder_item = QTableWidgetItem(str(folder))
            folder_item.setToolTip(str(member.path.parent))
            self.table.setItem(row, _COL_FOLDER, folder_item)
            self.table.setItem(row, _COL_SIZE, QTableWidgetItem(humanize.naturalsize(member.size)))
            dims = f"{member.dimensions[0]}x{member.dimensions[1]}" if member.dimensions else "—"
            self.table.setItem(row, _COL_DIMS, QTableWidgetItem(dims))
            taken_text = member.taken.strftime("%Y-%m-%d %H:%M:%S") + date_note(member.date_source)
            self.table.setItem(row, _COL_TAKEN, QTableWidgetItem(taken_text))
        self.table.blockSignals(False)

    def _load_thumbnails(self, row: int) -> None:
        directory = self._directory
        if directory is None:
            return
        group = self._review_groups[row]
        for running in self._thumb_workers:
            running.cancel()  # only the group on screen matters
        members = list(group.members)
        captured: dict[int, Path] = {}

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            for i, member in enumerate(members):
                if cancel.is_cancelled():
                    break
                thumb = thumbnails.get_thumbnail(directory, member.path)
                captured[i] = thumb.path
            return OperationResult(processed=len(captured))

        def on_done(_result: object) -> None:
            if worker in self._thumb_workers:
                self._thumb_workers.remove(worker)
            # Moved to another group, or scanned again: never show one photo's thumbnail next
            # to another photo's name, this is where people decide what to delete.
            if worker.is_cancelled() or self._current_group != row:
                return
            if self._review_groups[row] is not group:
                return
            self._thumbnail_paths.update(captured)
            for i, path in captured.items():
                self._set_picture(i, path)
            self.signals.thumbnails_loaded.emit(row)

        def on_failed(message: str) -> None:
            if worker in self._thumb_workers:
                self._thumb_workers.remove(worker)
            logger.warning("Thumbnail decode failed for group %d: %s", row, message)

        worker = Worker(job, QtProgressReporter(), background=True)
        self._thumb_workers.append(worker)
        worker.deliver_to(self.widget, on_done, on_failed)
        worker.start()

    # --- Selection changes ------------------------------------------------------------

    def _on_cell_clicked(self, row: int, column: int) -> None:
        if column == _COL_KEEP:
            return
        self._pick_keeper(row)

    def _pick_keeper(self, row: int) -> None:
        """Clicking a row re-picks *the* keeper: replaces the keep set with this one member.

        Checking additional boxes afterwards (see :meth:`_on_item_changed`) is the
        independent, additive way to keep more than one — clicking is deliberately a reset
        to "just this one", matching prompt 06's "one click on any other member re-picks the
        keeper".
        """
        g = self._current_group
        if g < 0:
            return
        self._keeper_index[g] = row
        self._selections[g].kept = {row}
        self._populate_detail_rows()
        self._refresh_current_list_item()

    def _on_item_changed(self, item: object) -> None:
        from PySide6.QtWidgets import QTableWidgetItem

        assert isinstance(item, QTableWidgetItem)
        if item.column() != _COL_KEEP:
            return
        g = self._current_group
        if g < 0:
            return
        row = item.row()
        checked = item.checkState() == Qt.CheckState.Checked
        if checked:
            self._selections[g].kept.add(row)
        else:
            self._selections[g].kept.discard(row)
        self._refresh_current_list_item()

    def _apply_bulk(self, strategy: BulkStrategy) -> None:
        for i, group in enumerate(self._review_groups):
            idx = choose_keeper(group, strategy)
            self._keeper_index[i] = idx
            self._selections[i] = GroupSelection.keeping_only(idx)
        self._refresh_group_list()
        if 0 <= self._current_group < len(self._review_groups):
            self._populate_detail_rows()

    def _reset_current_group(self) -> None:
        g = self._current_group
        if g < 0 or g >= len(self._review_groups):
            return
        group = self._review_groups[g]
        self._keeper_index[g] = group.suggested_keeper
        self._selections[g] = GroupSelection.default_for(group)
        self._populate_detail_rows()
        self._refresh_current_list_item()

    def _on_open_requested(self, row: int) -> None:
        g = self._current_group
        if g < 0 or g >= len(self._review_groups):
            return
        members = self._review_groups[g].members
        if row < 0 or row >= len(members):
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(members[row].path)))

    # --- Delete / undo -----------------------------------------------------------------

    def _on_delete(self) -> None:
        if self._directory is None or not self._review_groups:
            logger.warning("Scan first; nothing to delete.")
            return
        files, total_bytes = self._totals()
        if files == 0:
            logger.info("Nothing selected for deletion.")
            return
        if not self.confirm_delete(files, total_bytes):
            logger.info("Deletion cancelled by user.")
            return

        directory = self._directory
        delete = self._delete_chosen(directory)
        logger.info("Deleting %d reviewed duplicate(s)…", files)
        self._shell.set_status("Deleting…")

        def on_done(result: object) -> None:
            assert isinstance(result, OperationResult)
            self._review_groups = []
            self._selections = []
            self._keeper_index = []
            self._current_group = -1
            self.group_list.clear()
            self._clear_members()
            assert self._last_report is not None
            self.summary_label.setText(self._last_report.describe())
            if result.operation_id:
                self.undo_btn.setText(f"Undo (restore {result.processed} file(s))")
                self.undo_btn.setVisible(True)
            self._update_totals()
            self._shell.set_status("Done")
            self._finish_worker()
            self.signals.delete_finished.emit()

        self._start_worker(delete, on_done)

    def _on_undo(self) -> None:
        report = self._last_report
        if report is None:
            return
        logger.info("Undoing the last deletion…")
        self._shell.set_status("Undoing…")

        def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
            undo_report = remove.undo(report, reporter=rep)
            return OperationResult(
                processed=undo_report.restored,
                failed=undo_report.failed,
                skipped=undo_report.already_restored,
            )

        def on_done(result: object) -> None:
            assert isinstance(result, OperationResult)
            self.summary_label.setText(
                f"Restored {result.processed} file(s), {result.failed} failed."
            )
            self.undo_btn.setVisible(False)
            self._last_report = None
            self._shell.set_status("Done")
            self._finish_worker()
            self.signals.delete_finished.emit()

        self._start_worker(job, on_done)

    # --- Worker lifecycle -----------------------------------------------------------------

    def _start_worker(
        self,
        job: Callable[[QtProgressReporter, CancelToken], OperationResult],
        on_done: Callable[[object], None],
    ) -> None:
        reporter = QtProgressReporter()
        worker = Worker(job, reporter)
        self._worker = worker
        worker.deliver_to(
            self.widget,
            on_done,
            self._on_failed,
            on_started=self._on_started,
            on_progress=self._on_progress,
        )
        self.scan_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        worker.start()

    def _on_started(self, total_files: int, total_bytes: int) -> None:
        self._total_files = total_files
        self._shell.set_progress(0, max(total_files, 1))

    def _on_progress(self, files_done: int, bytes_done: int) -> None:
        self._shell.set_progress(files_done, max(self._total_files, 1))

    def _on_failed(self, message: str) -> None:
        logger.error("Duplicate review operation failed: %s", message)
        self._shell.set_status("Failed")
        self._finish_worker()

    def _finish_worker(self) -> None:
        if self._worker is not None and self._worker.is_cancelled():
            self._shell.set_status("Cancelled")
        self._worker = None
        self._shell.clear_progress()
        self.scan_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)

    def _on_cancel(self) -> None:
        if self._worker is not None:
            logger.info("Cancelling…")
            self._shell.set_status("Cancelling…")
            self._worker.cancel()
