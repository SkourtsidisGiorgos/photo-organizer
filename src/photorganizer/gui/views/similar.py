"""The Similar photos tab: pictures that look alike, side by side, to keep the best.

Shares its workings with the Duplicates tab, with two differences. The pictures are large, as
looking at them is the whole point. These are different files, so nothing is chosen for deletion
until the user does it.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import humanize
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QVBoxLayout,
)

from photorganizer.core import library, similar
from photorganizer.core.dedupe import GroupSelection, ReviewGroup
from photorganizer.gui.views.duplicates import DuplicatesReviewSection
from photorganizer.gui.widgets import picture_icon
from photorganizer.gui.widgets.photo_tiles import PhotoTiles
from photorganizer.gui.workers import CancelToken, QtProgressReporter


class SimilarReviewSection(DuplicatesReviewSection):
    """Find pictures that look alike, review them, and delete the worse ones."""

    _THINGS = "photo(s)"
    _MEMBERS = "photos"
    _NOTHING_CHOSEN = "Delete unticked photos"
    _DELETE = staticmethod(similar.delete_reviewed)

    def _build_layout(self) -> None:
        self.scan_btn.setText("Find similar photos")
        self.totals_label.setText(
            "Finds small copies, such as those from chats, and photos of one view taken within "
            "seconds. The first time, every picture has to be read, which takes a while."
        )
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        root.addLayout(self.other.rows(self.browse_btn, self.scan_btn, self.cancel_btn))
        root.addWidget(self.totals_label)

        self.tiles = PhotoTiles()
        self.tiles.setMinimumHeight(290)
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
            item = self.tiles.add_photo(
                member.path,
                f"{'★ ' if row == 0 else ''}{member.path.name}\n"
                f"{shape}{humanize.naturalsize(member.size)}\n{folder}",
                ticked=row in kept,
            )
            if (picture := self._thumbnail_paths.get(row)) is not None:
                item.setIcon(picture_icon(picture))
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
