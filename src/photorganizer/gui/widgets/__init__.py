"""Reusable Qt widgets and small styling helpers shared by the feature views."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QAbstractSlider,
    QAbstractSpinBox,
    QComboBox,
    QFrame,
    QHeaderView,
    QLabel,
    QScrollArea,
    QScrollBar,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from pathlib import Path

    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QPushButton, QTableWidget


def make_header(title: str, subtitle: str) -> QWidget:
    """Build a view header: a large title with a muted one-line description under it."""
    widget = QWidget()
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(0, 0, 0, 4)
    layout.setSpacing(2)

    title_label = QLabel(title)
    title_label.setObjectName("viewTitle")
    subtitle_label = QLabel(subtitle)
    subtitle_label.setObjectName("viewSubtitle")
    subtitle_label.setWordWrap(True)

    layout.addWidget(title_label)
    layout.addWidget(subtitle_label)
    return widget


def picture_icon(path: Path) -> QIcon:
    """An icon showing the picture at ``path`` in its own proportions.

    Not ``QIcon(str(path))``: Qt 6.11 stretches a picture loaded that way to a square.
    """
    from PySide6.QtGui import QIcon, QPixmap

    return QIcon(QPixmap(str(path)))


def mark_variant(button: QPushButton, variant: str) -> None:
    """Tag a button for QSS styling: ``"primary"`` (accent) or ``"danger"`` (red)."""
    button.setProperty("variant", variant)


def polish_table(table: QTableWidget) -> None:
    """Apply the shared table look: alternating rows, no grid, flat left edge."""
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    vertical = table.verticalHeader()
    if vertical is not None:
        vertical.setVisible(False)
    table.setWordWrap(False)
    table.horizontalHeader().setDefaultAlignment(
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
    )
    table.horizontalHeader().setHighlightSections(False)


#: Where the date of a photo was found, in words. The last two are only a guess.
_DATE_SOURCES: Final = {
    "exif": "in the photo",
    "exiftool": "in the file",
    "xmp": "in its XMP file",
    "filename": "in the file name",
    "filesystem": "date of the file",
    "now": "no date found",
}


def is_uncertain(date_source: str) -> bool:
    """Whether a date is a guess, because the photo carries none of its own."""
    return date_source in ("filesystem", "now")


def date_note(date_source: str | None) -> str:
    """What to write behind a date: nothing, or that it is a guess."""
    return " (uncertain)" if date_source is not None and is_uncertain(date_source) else ""


def describe_source(date_source: str) -> str:
    """Where a date was found, for a table cell."""
    return _DATE_SOURCES.get(date_source, date_source) + date_note(date_source)


def fit_columns(table: QTableWidget, *wide: int) -> None:
    """Give each column the room its texts need, and the rest to the ``wide`` ones."""
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    for column in wide:
        header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)


class _EmptyHint(QLabel):
    """A text in the middle of a table, there only while the table has no rows."""

    def __init__(self, table: QTableWidget, text: str) -> None:
        super().__init__(text)
        self.setObjectName("empty")
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        QVBoxLayout(table.viewport()).addWidget(self)
        self._model = table.model()
        # Methods of this label, not free functions: Qt stops calling them once it is gone.
        self._model.rowsInserted.connect(self._update)
        self._model.rowsRemoved.connect(self._update)
        self._model.modelReset.connect(self._update)

    def _update(self) -> None:
        self.setVisible(self._model.rowCount() == 0)


def say_when_empty(table: QTableWidget, text: str) -> QLabel:
    """Show ``text`` in the middle of ``table`` as long as it has no rows."""
    return _EmptyHint(table, text)


class _WheelGuard(QObject):
    """Lets the wheel scroll the page and not change the field that is under the mouse."""

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type() == QEvent.Type.Wheel
            and isinstance(watched, QWidget)
            and not watched.hasFocus()
        ):
            event.ignore()
            return True
        return False


def scrollable(page: QWidget) -> QScrollArea:
    """Put ``page`` in a frame that scrolls if the window is too small for it."""
    area = QScrollArea()
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidgetResizable(True)
    area.setWidget(page)
    guard = _WheelGuard(area)
    for kind in (QComboBox, QAbstractSpinBox, QAbstractSlider):
        for field in page.findChildren(kind):
            if not isinstance(field, QScrollBar):
                field.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                field.installEventFilter(guard)
    return area
