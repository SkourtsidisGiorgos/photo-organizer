"""The Help page: the manual, with a list of its topics to jump to."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Final

from PySide6.QtCore import Qt
from PySide6.QtGui import QTextBlockFormat, QTextCursor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from photorganizer.gui.views.settings import SettingsStore
from photorganizer.gui.widgets import make_header

if TYPE_CHECKING:
    from photorganizer.gui.app import MainWindow

MANUAL: Final = Path(__file__).parent.parent / "resources" / "manual.md"


class HelpView:
    """The Help screen. Read :attr:`widget` to mount it."""

    def __init__(self, _shell: MainWindow, _store: SettingsStore) -> None:
        self.widget = QWidget()
        root = QVBoxLayout(self.widget)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)
        root.addWidget(make_header("Help", "How do I…? Choose what you want to do."))

        self.topics = QListWidget()
        self.topics.setWordWrap(True)
        self.topics.setSpacing(4)
        self.topics.setFixedWidth(230)
        self.text = QTextBrowser()
        self.text.document().setDocumentMargin(14)
        title, _, manual = MANUAL.read_text(encoding="utf-8").partition("\n")
        assert title.startswith("# ")  # the page has a title already
        self.text.setMarkdown(manual)
        self._add_topics()
        self.topics.currentItemChanged.connect(self._show_topic)

        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(self.topics)
        row.addWidget(self.text, 1)
        root.addLayout(row, 1)

    def _add_topics(self) -> None:
        """List the headings, and give the lines some air: Markdown sets them very close."""
        block = self.text.document().begin()
        while block.isValid():
            look = QTextBlockFormat()
            look.setLineHeight(125, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            QTextCursor(block).mergeBlockFormat(look)
            if block.blockFormat().headingLevel():
                item = QListWidgetItem(block.text())
                item.setData(Qt.ItemDataRole.UserRole, block.position())
                self.topics.addItem(item)
            block = block.next()

    def _show_topic(self, item: QListWidgetItem | None) -> None:
        if item is None:
            return
        cursor = QTextCursor(self.text.document())
        # From the end, so that the heading is at the top of the window and not at the bottom.
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self.text.setTextCursor(cursor)
        cursor.setPosition(item.data(Qt.ItemDataRole.UserRole))
        self.text.setTextCursor(cursor)
