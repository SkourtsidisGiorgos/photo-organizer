"""The look of the app: colours, the stylesheet, and the icons of the sidebar."""

from __future__ import annotations

from pathlib import Path
from typing import Final

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication

_RESOURCES: Final = Path(__file__).parent / "resources"

ACCENT: Final = "#3D7EFF"
#: Readable on the sidebar of both themes.
_ICON_GREY: Final = "#7A828E"

#: What is inside the ``<svg>`` of each sidebar icon, on a square of 24.
_ICONS: Final = {
    "Backup": '<path d="M12 3l7 3v6c0 4.5-3 7.5-7 9-4-1.5-7-4.5-7-9V6z"/><path d="M9 12l2 2 4-4"/>',
    "Gallery": '<rect x="3" y="4" width="18" height="16" rx="2"/>'
    '<circle cx="8.5" cy="9.5" r="1.5"/><path d="M21 16l-5-5-10 9"/>',
    "Import": '<path d="M12 3v12M7 10l5 5 5-5M4 17v3h16v-3"/>',
    "Clean": '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5"/>',
    "History": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "Dashboard": '<path d="M5 20v-8M12 20V4M19 20v-5"/>',
    "Organize": '<path d="M3 6h6l2 3h10v10H3z"/>',
    "Convert": '<path d="M4 8h15M15 4l4 4-4 4M20 16H5M9 12l-4 4 4 4"/>',
    "Sync": '<path d="M20 11a8 8 0 0 0-14-5L3 9M3 4v5h5M4 13a8 8 0 0 0 14 5l3-3M21 20v-5h-5"/>',
    "Settings": '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/>'
    '<circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
    "Help": '<circle cx="12" cy="12" r="9"/>'
    '<path d="M9.5 9.5a2.5 2.5 0 1 1 3.6 2.2c-.7.4-1.1.9-1.1 1.8M12 16.8v.1"/>',
}


def _draw(name: str, colour: str) -> QPixmap:
    size = 72  # sharp on screens that show everything three times as large
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        f'stroke="{colour}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        f"{_ICONS[name]}</svg>"
    )
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(QByteArray(svg.encode())).render(painter)
    painter.end()
    return pixmap


def section_icon(name: str) -> QIcon:
    """The sidebar icon of a page, in the accent colour while that page is open."""
    icon = QIcon()
    icon.addPixmap(_draw(name, _ICON_GREY), QIcon.Mode.Normal)
    icon.addPixmap(_draw(name, ACCENT), QIcon.Mode.Selected)
    return icon


def _stylesheet(dark: bool) -> str:
    """Build the application stylesheet for the light or dark palette.

    One accent color drives selection, primary buttons, and the progress bar; buttons
    tagged ``variant="primary"``/``"danger"`` (see :func:`~photorganizer.gui.widgets.
    mark_variant`) pick up their accent/red styling from here.
    """
    if dark:
        surface = "#2B2E33"
        base = "#1B1D21"
        border = "#3C4048"
        text = "#E6E8EB"
        muted = "#9AA0A8"
        hover = "#34383F"
        nav_bg = "#1F2125"
        selected_bg = "#2C3A55"
        danger_hover = "#F2555A"
        log_bg = "#16181B"
        box = "#5A606A"
        notice_bg = "#3A3120"
        notice_border = "#6B5520"
    else:
        surface = "#FFFFFF"
        base = "#FFFFFF"
        border = "#D9DDE3"
        text = "#1E2127"
        muted = "#6B7280"
        hover = "#E8EBF0"
        nav_bg = "#EDEFF3"
        selected_bg = "#DCE7FF"
        danger_hover = "#F2555A"
        log_bg = "#F8F9FB"
        box = "#B4BAC4"
        notice_bg = "#FFF6DF"
        notice_border = "#EBCF8A"
    accent = ACCENT
    accent_hover = "#5B91FF"
    accent_pressed = "#2F6AE0"
    danger = "#E5484D"
    resources = _RESOURCES.as_posix()

    return f"""
    QGroupBox {{
        border: 1px solid {border};
        border-radius: 8px;
        margin-top: 12px;
        padding-top: 6px;
        background: {surface};
        font-weight: 600;
    }}
    QGroupBox::title {{
        subcontrol-origin: margin;
        left: 10px;
        padding: 0 4px;
        color: {muted};
    }}

    QLabel#viewTitle {{
        font-size: 20px;
        font-weight: 700;
    }}
    QLabel#viewSubtitle {{
        color: {muted};
    }}

    QPushButton {{
        border: 1px solid {border};
        border-radius: 6px;
        padding: 6px 16px;
        background: {surface};
    }}
    QPushButton:hover {{ background: {hover}; }}
    QPushButton:disabled {{ color: {muted}; background: transparent; }}
    QPushButton[variant="primary"] {{
        background: {accent};
        border-color: {accent};
        color: white;
        font-weight: 600;
    }}
    QPushButton[variant="primary"]:hover {{ background: {accent_hover}; }}
    QPushButton[variant="primary"]:pressed {{ background: {accent_pressed}; }}
    QPushButton[variant="primary"]:disabled {{
        background: {border};
        border-color: {border};
        color: {muted};
    }}
    QPushButton[variant="danger"] {{
        background: {danger};
        border-color: {danger};
        color: white;
        font-weight: 600;
    }}
    QPushButton[variant="danger"]:hover {{ background: {danger_hover}; }}
    QPushButton[variant="danger"]:disabled {{
        background: {border};
        border-color: {border};
        color: {muted};
    }}

    QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
        border: 1px solid {border};
        border-radius: 6px;
        padding: 4px 8px;
        background: {base};
        selection-background-color: {accent};
    }}
    QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
        border-color: {accent};
    }}
    QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{
        color: {muted};
        background: transparent;
    }}
    QComboBox::drop-down {{ border: none; width: 24px; }}
    QComboBox::down-arrow {{ image: url("{resources}/down.svg"); width: 12px; height: 12px; }}
    QComboBox QAbstractItemView {{
        border: 1px solid {border};
        background: {base};
        selection-background-color: {accent};
        selection-color: white;
    }}
    QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {{
        subcontrol-origin: border;
        border: none;
        width: 22px;
    }}
    QAbstractSpinBox::up-button {{ subcontrol-position: top right; }}
    QAbstractSpinBox::down-button {{ subcontrol-position: bottom right; }}
    QAbstractSpinBox::up-arrow, QAbstractSpinBox::down-arrow {{ width: 10px; height: 10px; }}
    QAbstractSpinBox::up-arrow {{ image: url("{resources}/up.svg"); }}
    QAbstractSpinBox::down-arrow {{ image: url("{resources}/down.svg"); }}

    QCheckBox {{ spacing: 7px; }}
    QCheckBox::indicator, QAbstractItemView::indicator {{
        width: 15px;
        height: 15px;
        border: 1px solid {box};
        border-radius: 4px;
        background: {base};
    }}
    QCheckBox::indicator:hover {{ border-color: {accent}; }}
    QCheckBox::indicator:checked, QAbstractItemView::indicator:checked {{
        background: {accent};
        border-color: {accent};
        image: url("{resources}/check.svg");
    }}
    QCheckBox::indicator:disabled {{ background: {hover}; border-color: {border}; }}

    QScrollArea {{ border: none; }}
    QScrollBar:vertical {{ background: transparent; width: 12px; margin: 0; }}
    QScrollBar:horizontal {{ background: transparent; height: 12px; margin: 0; }}
    QScrollBar::handle {{ background: {box}; border-radius: 4px; margin: 2px; }}
    QScrollBar::handle:vertical {{ min-height: 32px; }}
    QScrollBar::handle:horizontal {{ min-width: 32px; }}
    QScrollBar::handle:hover {{ background: {muted}; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

    QFrame#notice {{
        background: {notice_bg};
        border: 1px solid {notice_border};
        border-radius: 8px;
    }}
    QFrame#notice QLabel {{ color: {text}; }}
    QLabel#empty {{ color: {muted}; }}

    QListWidget#nav {{
        background: {nav_bg};
        border: none;
        border-right: 1px solid {border};
        padding: 6px 4px;
        outline: none;
        font-size: 14px;
    }}
    QListWidget#nav::item {{
        padding: 10px 12px;
        margin: 2px 4px;
        border-radius: 6px;
        color: {text};
    }}
    QListWidget#nav::item:hover {{ background: {hover}; }}
    QListWidget#nav::item:selected {{
        background: {selected_bg};
        color: {text};
        font-weight: 600;
    }}
    QLabel#appTitle {{
        font-size: 15px;
        font-weight: 700;
        padding: 12px 14px 6px 14px;
    }}
    QWidget#sidebar {{
        background: {nav_bg};
        border-right: 1px solid {border};
    }}

    QTableWidget, QListWidget, QTreeWidget, QListView {{
        border: 1px solid {border};
        border-radius: 8px;
        background: {base};
        gridline-color: {border};
    }}
    QTreeWidget::item {{ padding: 3px 0; }}
    QTableWidget::item {{ padding: 2px 6px; }}
    QHeaderView::section {{
        background: {surface};
        border: none;
        border-bottom: 1px solid {border};
        padding: 6px 8px;
        font-weight: 600;
        color: {muted};
    }}

    QTabWidget::pane {{
        border: 1px solid {border};
        border-radius: 8px;
        top: -1px;
    }}
    QTabBar::tab {{
        padding: 7px 16px;
        border: 1px solid transparent;
        border-bottom: none;
        border-top-left-radius: 6px;
        border-top-right-radius: 6px;
        color: {muted};
    }}
    QTabBar::tab:hover {{ color: {text}; }}
    QTabBar::tab:selected {{
        background: {surface};
        border-color: {border};
        color: {text};
        font-weight: 600;
    }}

    QProgressBar {{
        border: 1px solid {border};
        border-radius: 6px;
        background: {base};
        text-align: center;
        min-height: 14px;
    }}
    QProgressBar::chunk {{
        background: {accent};
        border-radius: 5px;
    }}

    QPlainTextEdit#logPanel {{
        background: {log_bg};
        border: 1px solid {border};
        border-radius: 8px;
        font-family: "JetBrains Mono", "Fira Code", "DejaVu Sans Mono", monospace;
        font-size: 12px;
    }}

    QStatusBar {{ border-top: 1px solid {border}; }}
    QSplitter::handle:vertical {{ height: 6px; }}
    QToolTip {{
        border: 1px solid {border};
        border-radius: 4px;
        padding: 4px 6px;
    }}
    """


def apply_theme(app: object, theme: str = "Light") -> None:
    """Apply the Fusion style with a light or dark palette and the app stylesheet.

    ``theme`` is ``"Light"`` or ``"Dark"`` (as persisted by Settings); any other value is
    treated as Light. Callable at startup and live from the Settings view.
    """
    assert isinstance(app, QApplication)
    app.setStyle("Fusion")

    palette = QPalette()
    if theme == "Dark":
        palette.setColor(QPalette.ColorRole.Window, QColor(0x23, 0x25, 0x29))
        palette.setColor(QPalette.ColorRole.Base, QColor(0x1B, 0x1D, 0x21))
        palette.setColor(QPalette.ColorRole.AlternateBase, QColor(0x2B, 0x2E, 0x33))
        palette.setColor(QPalette.ColorRole.Text, QColor(0xE6, 0xE8, 0xEB))
        palette.setColor(QPalette.ColorRole.WindowText, QColor(0xE6, 0xE8, 0xEB))
        palette.setColor(QPalette.ColorRole.Button, QColor(0x33, 0x36, 0x3B))
        palette.setColor(QPalette.ColorRole.ButtonText, QColor(0xE6, 0xE8, 0xEB))
        palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(0x2B, 0x2E, 0x33))
        palette.setColor(QPalette.ColorRole.ToolTipText, QColor(0xE6, 0xE8, 0xEB))
        palette.setColor(QPalette.ColorRole.Highlight, QColor(0x3D, 0x7E, 0xFF))
        palette.setColor(QPalette.ColorRole.HighlightedText, QColor(0xFF, 0xFF, 0xFF))
    else:
        palette.setColor(QPalette.ColorRole.Window, QColor(0xF5, 0xF6, 0xF8))
        palette.setColor(QPalette.ColorRole.Base, QColor(0xFF, 0xFF, 0xFF))
        palette.setColor(QPalette.ColorRole.AlternateBase, QColor(0xEC, 0xEE, 0xF2))
        palette.setColor(QPalette.ColorRole.Text, QColor(0x1E, 0x21, 0x27))
        palette.setColor(QPalette.ColorRole.WindowText, QColor(0x1E, 0x21, 0x27))
        palette.setColor(QPalette.ColorRole.Button, QColor(0xEC, 0xEE, 0xF2))
        palette.setColor(QPalette.ColorRole.ButtonText, QColor(0x1E, 0x21, 0x27))
        palette.setColor(QPalette.ColorRole.Highlight, QColor(0x3D, 0x7E, 0xFF))
        palette.setColor(QPalette.ColorRole.HighlightedText, QColor(0xFF, 0xFF, 0xFF))
    if theme == "Dark":
        palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(0x7A, 0x80, 0x88))
    else:
        palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(0x9A, 0xA0, 0xA8))
    app.setPalette(palette)
    app.setStyleSheet(_stylesheet(theme == "Dark"))
