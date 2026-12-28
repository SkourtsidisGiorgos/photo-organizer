"""Photos as large tiles with a tick on each, for choosing what to delete."""

from __future__ import annotations

from bisect import bisect_left
from pathlib import Path
from typing import Final

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QResizeEvent, QShowEvent
from PySide6.QtWidgets import QListView, QListWidget, QListWidgetItem

_PICTURE: Final = QSize(230, 190)
_TILE: Final = QSize(250, 270)
_PATH_ROLE: Final = int(Qt.ItemDataRole.UserRole)


class PhotoTiles(QListWidget):
    """Tiles that can be ticked. A ticked photo stays.

    A click anywhere on a photo turns its tick, not only one on the small box. A double click opens
    the photo and leaves the tick as it was.
    """

    #: Other tiles are on screen now, and may need their pictures.
    view_changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setIconSize(_PICTURE)
        self.setGridSize(_TILE)
        self.setWordWrap(True)
        self._before_click: Qt.CheckState | None = None
        self.itemPressed.connect(self._on_pressed)
        self.itemClicked.connect(self._on_clicked)
        self.itemDoubleClicked.connect(self._on_double_clicked)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(60)  # one signal for a whole turn of the wheel
        self._timer.timeout.connect(self.view_changed)
        self.verticalScrollBar().valueChanged.connect(self._timer.start)

    def add_photo(self, path: Path, text: str, *, ticked: bool) -> QListWidgetItem:
        item = QListWidgetItem(text)
        item.setData(_PATH_ROLE, str(path))
        item.setToolTip(str(path))
        item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsUserCheckable
        )
        item.setCheckState(Qt.CheckState.Checked if ticked else Qt.CheckState.Unchecked)
        self.addItem(item)
        self._timer.start()
        return item

    @staticmethod
    def path_of(item: QListWidgetItem) -> Path:
        return Path(item.data(_PATH_ROLE))

    def on_screen(self) -> list[QListWidgetItem]:
        """The tiles that can be seen now, and those of half a screen below."""
        end = self.viewport().height() * 3 // 2
        rows = range(self.count())
        first = bisect_left(rows, 0, key=lambda r: self.visualItemRect(self.item(r)).bottom())
        seen = []
        for row in rows[first:]:
            item = self.item(row)
            if self.visualItemRect(item).top() > end:
                break
            seen.append(item)
        return seen

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._timer.start()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._timer.start()

    def _on_pressed(self, item: QListWidgetItem) -> None:
        self._before_click = item.checkState()

    def _on_clicked(self, item: QListWidgetItem) -> None:
        # On the box itself, Qt has turned the tick already.
        if item.checkState() == self._before_click:
            ticked = self._before_click == Qt.CheckState.Checked
            item.setCheckState(Qt.CheckState.Unchecked if ticked else Qt.CheckState.Checked)

    def _on_double_clicked(self, item: QListWidgetItem) -> None:
        if self._before_click is not None:  # the first of the two clicks has turned it
            item.setCheckState(self._before_click)
            self._before_click = None
