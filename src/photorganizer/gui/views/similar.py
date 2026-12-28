"""The Similar photos tab: pictures that look alike, side by side, to keep the best.

Shares its workings with the Duplicates tab, with three differences. The pictures are large, as
looking at them is the whole point. These are different files, so nothing is chosen for deletion
until the user does it. And what goes is deleted from both drives at once.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import humanize
from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QVBoxLayout,
)

from photorganizer.core import library, remove, similar
from photorganizer.core import trash as trash_module
from photorganizer.core.dedupe import GroupSelection, ReviewGroup
from photorganizer.gui.views.duplicates import DuplicatesReviewSection
from photorganizer.gui.views.settings import SettingsKey
from photorganizer.gui.widgets import picture_icon
from photorganizer.gui.workers import CancelToken, QtProgressReporter
from photorganizer.models import OperationResult

_PICTURE = QSize(230, 190)
_TILE = QSize(250, 270)


class SimilarReviewSection(DuplicatesReviewSection):
    """Find pictures that look alike, review them, and delete the worse ones."""

    _THINGS = "photo(s)"
    _MEMBERS = "photos"
    _NOTHING_CHOSEN = "Delete unticked photos"

    def _build_layout(self) -> None:
        self._last_report: remove.RemoveReport | None = None
        self.scan_btn.setText("Find similar photos")
        self.totals_label.setText(
            "Finds small copies, such as those from chats, and photos of one view taken within "
            "seconds. The first time, every picture has to be read, which takes a while."
        )
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        top = QGridLayout()
        self.both_check = QCheckBox("Also delete from:")
        self.both_check.setChecked(self._store.get_bool(SettingsKey.GALLERY_DELETE_ON_BOTH))
        self.both_check.clicked.connect(
            lambda on: self._store.set(SettingsKey.GALLERY_DELETE_ON_BOTH, bool(on))
        )
        self.other_edit = QLineEdit(self._store.synced_partner(self.dir_edit.text().strip()))
        self.other_edit.setPlaceholderText("The same library folder on the other drive")
        self.dir_edit.textChanged.connect(self._on_folder_changed)
        browse_other = QPushButton("Browse…")
        browse_other.clicked.connect(self._on_browse_other)
        top.addWidget(QLabel("Folder:"), 0, 0)
        top.addWidget(self.dir_edit, 0, 1)
        top.addWidget(self.browse_btn, 0, 2)
        top.addWidget(self.scan_btn, 0, 3)
        top.addWidget(self.both_check, 1, 0)
        top.addWidget(self.other_edit, 1, 1)
        top.addWidget(browse_other, 1, 2)
        top.addWidget(self.cancel_btn, 1, 3)
        root.addLayout(top)
        root.addWidget(self.totals_label)

        self.tiles = QListWidget()
        self.tiles.setViewMode(QListView.ViewMode.IconMode)
        self.tiles.setResizeMode(QListView.ResizeMode.Adjust)
        self.tiles.setMovement(QListView.Movement.Static)
        self.tiles.setIconSize(_PICTURE)
        self.tiles.setGridSize(_TILE)
        self.tiles.setWordWrap(True)
        self.tiles.itemChanged.connect(self._on_tile_changed)
        self.tiles.itemDoubleClicked.connect(
            lambda item: self._on_open_requested(self.tiles.row(item))
        )
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self.group_list)
        splitter.addWidget(self.tiles)
        splitter.setStretchFactor(1, 1)
        root.addWidget(splitter, 1)

        actions = QHBoxLayout()
        for label, action in (
            ("Keep only the best (★)", self._keep_best),
            ("Keep all", self._keep_all),
            ("Untick smaller copies in all groups", self._untick_smaller_copies),
        ):
            button = QPushButton(label)
            button.clicked.connect(lambda _checked=False, run=action: run())
            actions.addWidget(button)
        actions.addStretch(1)
        actions.addWidget(self.undo_btn)
        actions.addWidget(self.delete_btn)
        root.addLayout(actions)
        root.addWidget(self.summary_label)

    def _on_folder_changed(self, text: str) -> None:
        if partner := self._store.synced_partner(text.strip()):
            self.other_edit.setText(partner)

    def _on_browse_other(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self.widget, "Select the library folder on the other drive", self.other_edit.text()
        )
        if chosen:
            self.other_edit.setText(chosen)

    # --- Choosing ---------------------------------------------------------------------------

    def _select_after_scan(self) -> None:
        self._selections = [GroupSelection(set(range(len(g.members)))) for g in self._review_groups]
        self._refresh_group_list()
        if not self._review_groups:
            self.totals_label.setText("No photos look alike here.")

    def _choose(self, kept: set[int]) -> None:
        self._selections[self._current_group].kept = kept
        self._populate_detail_rows()
        self._refresh_current_list_item()

    def _keep_best(self) -> None:
        if 0 <= self._current_group < len(self._review_groups):
            self._choose({0})

    def _keep_all(self) -> None:
        if 0 <= self._current_group < len(self._review_groups):
            self._choose(set(range(len(self._review_groups[self._current_group].members))))

    def _untick_smaller_copies(self) -> None:
        for group, selection in zip(self._review_groups, self._selections, strict=True):
            if 0 in selection.kept:
                selection.kept -= similar.smaller_copies(group)
        self._refresh_group_list()
        if 0 <= self._current_group < len(self._review_groups):
            self._populate_detail_rows()

    def _on_tile_changed(self, item: QListWidgetItem) -> None:
        if not 0 <= self._current_group < len(self._review_groups):
            return
        kept = self._selections[self._current_group].kept
        if item.checkState() == Qt.CheckState.Checked:
            kept.add(self.tiles.row(item))
        else:
            kept.discard(self.tiles.row(item))
        self._refresh_current_list_item()

    # --- Showing ----------------------------------------------------------------------------

    def _update_totals(self) -> None:
        super()._update_totals()
        if self._review_groups:
            self.totals_label.setText(f"{self.totals_label.text()}. Ticked photos stay.")

    def _group_summary(self, index: int) -> str:
        group = self._review_groups[index]
        going = self._selections[index].to_delete(group)
        count = f"{len(group.members)} photos"
        if not self._selections[index].kept:
            return f"{group.note}: {count}\nNothing ticked, so all stay"
        if not going:
            return f"{group.note}: {count}\nKeep all"
        size = humanize.naturalsize(sum(m.size for m in going))
        return f"{group.note}: {count}\nDelete {len(going)}, saves {size}"

    def _clear_members(self) -> None:
        self.tiles.clear()

    def _populate_detail_rows(self) -> None:
        group = self._review_groups[self._current_group]
        kept = self._selections[self._current_group].kept
        root = library.find_root(self._directory) if self._directory is not None else None
        self.tiles.blockSignals(True)
        self.tiles.clear()
        for row, member in enumerate(group.members):
            folder = member.path.parent
            if root is not None and folder.is_relative_to(root):
                folder = folder.relative_to(root)
            shape = f"{member.dimensions[0]}x{member.dimensions[1]}, " if member.dimensions else ""
            item = QListWidgetItem(
                f"{'★ ' if row == 0 else ''}{member.path.name}\n"
                f"{shape}{humanize.naturalsize(member.size)}\n{folder}"
            )
            item.setToolTip(str(member.path))
            item.setFlags(
                Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsSelectable
                | Qt.ItemFlag.ItemIsUserCheckable
            )
            item.setCheckState(Qt.CheckState.Checked if row in kept else Qt.CheckState.Unchecked)
            if (picture := self._thumbnail_paths.get(row)) is not None:
                item.setIcon(picture_icon(picture))
            self.tiles.addItem(item)
        self.tiles.blockSignals(False)

    def _set_picture(self, row: int, path: Path) -> None:
        item = self.tiles.item(row)
        if item is not None:
            self.tiles.blockSignals(True)
            item.setIcon(picture_icon(path))
            self.tiles.blockSignals(False)
            self.tiles.viewport().update()

    # --- Jobs -------------------------------------------------------------------------------

    def _find_groups(
        self, directory: Path
    ) -> Callable[[QtProgressReporter, CancelToken], list[ReviewGroup]]:
        root = library.find_root(directory) or directory

        def find(rep: QtProgressReporter, cancel: CancelToken) -> list[ReviewGroup]:
            return similar.find_similar(
                root, within=directory, reporter=rep, is_cancelled=cancel
            ).groups

        return find

    def _other_drive(self) -> Path | None:
        """Where to delete too, or ``None`` if the user doesn't want it."""
        text = self.other_edit.text().strip()
        return Path(text) if text and self.both_check.isChecked() else None

    def _confirm_delete_dialog(self, files: int, total_bytes: int) -> bool:
        other = self._other_drive()
        text = f"Move {files:,} photo(s), {humanize.naturalsize(total_bytes)}, to the trash"
        if other is None:
            text += " of this folder only? The other drive keeps its copies until the next sync."
        elif other.is_dir():
            text += " on both drives?"
        else:
            text += (
                f"? The other drive isn't connected ({other}), so its copies stay there until "
                "the next sync."
            )
        reply = QMessageBox.question(
            self.widget,
            "Delete photos",
            text + " You can undo this.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _describe_delete(self, result: OperationResult) -> str:
        if self._last_report is None:
            return super()._describe_delete(result)
        return self._last_report.describe()

    def _delete_chosen(
        self, directory: Path
    ) -> Callable[[QtProgressReporter, CancelToken], OperationResult]:
        root = library.find_root(directory) or directory
        groups, selections = list(self._review_groups), list(self._selections)
        other = self._other_drive()

        def delete(rep: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
            report = similar.delete_reviewed(
                root, groups, selections, other_root=other, reporter=rep
            )
            self._last_report = report
            return OperationResult(
                processed=len(report.library.deleted),
                failed=len(report.library.failed),
                total_bytes=report.library.freed_bytes,
                operation_id=report.library.operation_id,
            )

        return delete

    def _undo_delete(self, directory: Path, operation_id: str) -> trash_module.UndoReport:
        if self._last_report is None:
            return super()._undo_delete(directory, operation_id)
        return remove.undo(self._last_report)
