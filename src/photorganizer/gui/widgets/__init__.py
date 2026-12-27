"""Reusable Qt widgets and small styling helpers shared by the feature views.

Everything here is factory-style (Qt imported inside functions) so the module stays
importable headless, matching the rest of the GUI package.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QPushButton, QTableWidget, QWidget


def make_header(title: str, subtitle: str) -> QWidget:
    """Build a view header: a large title with a muted one-line description under it."""
    from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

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
