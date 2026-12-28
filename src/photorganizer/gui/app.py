"""PySide6 application shell: window, navigation, status bar, and the live log panel.

This is the structural home for everything the per-feature views (prompts 09-10) plug into:

* navigation via a :class:`~PySide6.QtWidgets.QStackedWidget` driven by a sidebar list,
* a status bar carrying a :class:`~PySide6.QtWidgets.QProgressBar`,
* a persistent, read-only **log panel** fed by :class:`QtLogHandler` over a Qt signal —
  the replacement for the legacy stdout-redirection hack that dropped logs.

Qt is imported lazily inside functions/``main`` so importing this module never requires a
display (mypy, the CLI, and tests can import the tree headless).
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import humanize

from photorganizer.events import NULL_REPORTER, log_and_report
from photorganizer.models import OperationResult

if TYPE_CHECKING:
    from photorganizer.core.sync import LibraryDiff

logger = logging.getLogger(__name__)

#: App name shown in the window title, taskbar, and OS app switcher.
APP_NAME = "Photo Organizer"

#: App icon shown in the window title bar, taskbar, and OS app switcher.
ICON_PATH = Path(__file__).parent / "resources" / "icon.png"

#: Navigation sections shown in the sidebar. Real views replace the placeholders in 09-10.
_SECTIONS = (
    "Backup",
    "Dashboard",
    "Import",
    "Organize",
    "Gallery",
    "Clean",
    "Convert",
    "Sync",
    "History",
    "Settings",
)

#: Sidebar glyph per section (rendered in the nav item text; no icon assets needed).
_SECTION_ICONS = {
    "Backup": "🛟",
    "Dashboard": "📊",
    "Import": "📥",
    "Organize": "🗂",
    "Gallery": "🖼",
    "Clean": "🧹",
    "Convert": "🔄",
    "Sync": "🔁",
    "History": "🕘",
    "Settings": "⚙",
}

#: Log levels offered by the panel's level filter.
_LEVELS: tuple[tuple[str, int], ...] = (
    ("Debug", logging.DEBUG),
    ("Info", logging.INFO),
    ("Warning", logging.WARNING),
    ("Error", logging.ERROR),
)


def _theme_qss(dark: bool) -> str:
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
    accent = "#3D7EFF"
    accent_hover = "#5B91FF"
    accent_pressed = "#2F6AE0"
    danger = "#E5484D"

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

    QTableWidget {{
        border: 1px solid {border};
        border-radius: 8px;
        background: {base};
        gridline-color: {border};
    }}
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
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QApplication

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
    app.setStyleSheet(_theme_qss(theme == "Dark"))


def build_log_panel() -> object:
    """Build the read-only log panel widget with a level filter and clear/copy actions.

    Returns a :class:`LogPanel`. Kept in a factory so Qt symbols stay function-local.
    """
    return LogPanel()


class LogPanel:
    """The persistent log view: a read-only text area plus level filter and actions.

    Records arrive via :meth:`append_record`, connected to :attr:`QtLogHandler.bridge`'s
    ``record`` signal. The level filter hides records below the chosen level *in the view*
    (the handler still receives everything, so changing the filter is non-destructive).
    """

    def __init__(self) -> None:
        from PySide6.QtWidgets import (
            QComboBox,
            QHBoxLayout,
            QLabel,
            QPlainTextEdit,
            QPushButton,
            QVBoxLayout,
            QWidget,
        )

        self.widget = QWidget()
        self._min_level = logging.INFO
        self._records: list[tuple[str, int]] = []

        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setObjectName("logPanel")
        self.text.setMaximumBlockCount(5000)

        self.level_combo = QComboBox()
        for name, value in _LEVELS:
            self.level_combo.addItem(name, value)
        self.level_combo.setCurrentText("Info")
        self.level_combo.currentIndexChanged.connect(self._on_level_changed)

        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(self.clear)
        copy_btn = QPushButton("Copy")
        copy_btn.clicked.connect(self.copy)

        controls = QHBoxLayout()
        controls.addWidget(QLabel("Log"))
        controls.addStretch(1)
        controls.addWidget(QLabel("Level:"))
        controls.addWidget(self.level_combo)
        controls.addWidget(clear_btn)
        controls.addWidget(copy_btn)

        layout = QVBoxLayout(self.widget)
        layout.setContentsMargins(12, 6, 12, 10)
        layout.addLayout(controls)
        layout.addWidget(self.text)

    def append_record(self, message: str, levelno: int) -> None:
        """Slot: store and (if it passes the filter) display one formatted log record."""
        self._records.append((message, levelno))
        if levelno >= self._min_level:
            self.text.appendPlainText(message)

    def clear(self) -> None:
        """Clear the stored records and the view."""
        self._records.clear()
        self.text.clear()

    def copy(self) -> None:
        """Copy the currently visible log text to the clipboard."""
        from PySide6.QtWidgets import QApplication

        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.text.toPlainText())

    def _on_level_changed(self) -> None:
        self._min_level = int(self.level_combo.currentData())
        self._rerender()

    def _rerender(self) -> None:
        self.text.clear()
        visible = [m for m, lvl in self._records if lvl >= self._min_level]
        if visible:
            self.text.appendPlainText("\n".join(visible))


def build_main_window(handler: object) -> object:
    """Build the :class:`MainWindow`, connecting ``handler`` (a :class:`QtLogHandler`).

    Kept as a factory so callers (and tests) get a wired window without importing Qt at
    module scope.
    """
    from .log_bus import QtLogHandler

    assert isinstance(handler, QtLogHandler)
    return MainWindow(handler)


class MainWindow:
    """The application's main window: sidebar navigation, stacked views, status bar, logs.

    Adding a real view (prompts 09-10) is a one-liner: build the view widget and call
    :meth:`add_view`. The shell owns the progress bar and log panel so views just emit
    signals/log records.
    """

    def __init__(self, handler: object) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import (
            QHBoxLayout,
            QLabel,
            QListWidget,
            QProgressBar,
            QSplitter,
            QStackedWidget,
            QVBoxLayout,
            QWidget,
        )

        from .log_bus import QtLogHandler

        assert isinstance(handler, QtLogHandler)

        from PySide6.QtGui import QIcon

        from .window import AppWindow

        self.window = AppWindow()
        self.window.setWindowTitle(APP_NAME)
        self.window.setWindowIcon(QIcon(str(ICON_PATH)))
        self.window.resize(1080, 720)
        self.window.setMinimumSize(820, 560)

        self.nav = QListWidget()
        self.nav.setObjectName("nav")
        self.nav.setFixedWidth(190)
        self.stack = QStackedWidget()

        for section in _SECTIONS:
            self.nav.addItem(f"{_SECTION_ICONS.get(section, '')}  {section}".strip())
            self.add_view(self._placeholder_view(section))
        self.nav.currentRowChanged.connect(self.stack.setCurrentIndex)
        self.nav.setCurrentRow(0)

        # Sidebar: app title above the navigation list, sharing its background.
        app_title = QLabel("📸 Photo Organizer")
        app_title.setObjectName("appTitle")
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(190)
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)
        sidebar_layout.setSpacing(0)
        sidebar_layout.addWidget(app_title)
        sidebar_layout.addWidget(self.nav, 1)

        nav_and_stack = QHBoxLayout()
        nav_and_stack.setContentsMargins(0, 0, 0, 0)
        nav_and_stack.setSpacing(0)
        nav_and_stack.addWidget(sidebar)
        nav_and_stack.addWidget(self.stack, 1)
        top = QWidget()
        top.setLayout(nav_and_stack)

        # Log panel below the views, in a resizable splitter.
        self.log_panel = build_log_panel()
        assert isinstance(self.log_panel, LogPanel)
        handler.bridge.record.connect(self.log_panel.append_record)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(top)
        splitter.addWidget(self.log_panel.widget)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)

        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(splitter)
        self.window.setCentralWidget(central)

        # Status bar with a progress bar (hidden while idle).
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(220)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        self.status_label = QLabel("Ready")
        status = self.window.statusBar()
        status.addWidget(self.status_label, 1)
        status.addPermanentWidget(self.progress)

    def add_view(self, widget: object) -> None:
        """Register a feature view widget into the navigation stack."""
        from PySide6.QtWidgets import QWidget

        assert isinstance(widget, QWidget)
        self.stack.addWidget(widget)

    def replace_view(self, section: str, widget: object) -> None:
        """Swap the placeholder for ``section`` (e.g. ``"Organize"``) with a real view.

        Used by prompts 09-10 to slot a built view into the navigation stack in place of its
        placeholder, preserving the section's sidebar position and the placeholders of the
        other sections.
        """
        from PySide6.QtWidgets import QWidget

        assert isinstance(widget, QWidget)
        index = _SECTIONS.index(section)
        old = self.stack.widget(index)
        self.stack.insertWidget(index, widget)
        if old is not None:
            self.stack.removeWidget(old)
            old.deleteLater()
        # Keep the current selection coherent after the swap.
        self.nav.setCurrentRow(self.stack.currentIndex())

    def goto(self, section: str) -> None:
        """Switch the sidebar/stack to ``section`` (e.g. ``"Organize"``).

        Used by the Dashboard's health-action buttons ("N misplaced files -> Open
        Organize") to jump straight to the view that can fix a given finding. A no-op if
        ``section`` isn't a known section name.
        """
        if section in _SECTIONS:
            self.nav.setCurrentRow(_SECTIONS.index(section))

    def set_progress(self, value: int, maximum: int = 100) -> None:
        """Update the status-bar progress bar (call from the main thread / a slot).

        The bar shows only while work is in flight: it appears on the first update and
        hides again once ``value`` reaches ``maximum``.
        """
        maximum = max(maximum, 1)
        self.progress.setRange(0, maximum)
        self.progress.setValue(value)
        self.progress.setVisible(value < maximum)

    def clear_progress(self) -> None:
        """Hide the progress bar. A cancelled or failed job never reaches its maximum."""
        self.progress.setVisible(False)

    def set_status(self, message: str) -> None:
        """Update the status-bar message text."""
        self.status_label.setText(message)

    def _placeholder_view(self, name: str) -> object:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

        view = QWidget()
        layout = QVBoxLayout(view)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title = QLabel(f"{name}")
        title.setStyleSheet("font-size: 20px; font-weight: 600;")
        subtitle = QLabel("This view is built in a later prompt.")
        subtitle.setStyleSheet("color: #6b7280;")
        layout.addWidget(title, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(subtitle, 0, Qt.AlignmentFlag.AlignHCenter)
        return view


def _tell_user(message: str) -> None:
    """Log a line that also shows in the log panel, which hides routine diagnostics."""
    log_and_report(logger, NULL_REPORTER, logging.INFO, message)


def _purge_trash_on_start(store: object) -> None:
    """Purge trash operations older than the configured retention (default 30 days).

    Scoped to the folder last inspected in Settings' Trash section — the GUI has no single
    global library root. Never silent: :func:`~photorganizer.core.trash.purge` logs each
    operation it removes, and this logs a summary line when it removes anything.
    """
    from datetime import timedelta

    from photorganizer.core import trash

    from .views.settings import SettingsKey, SettingsStore

    assert isinstance(store, SettingsStore)
    root_str = store.get_str(SettingsKey.LAST_TRASH_ROOT)
    if not root_str:
        return
    root = Path(root_str)
    if not root.is_dir():
        return
    retention_days = store.get_int(SettingsKey.TRASH_RETENTION_DAYS)
    report = trash.purge(root, older_than=timedelta(days=retention_days))
    if report.purged_operations:
        _tell_user(
            f"Emptied {report.purged_operations} trash operation(s) older than "
            f"{retention_days} day(s) under {root}, freeing "
            f"{humanize.naturalsize(report.freed_bytes)}."
        )


def _evict_thumbnail_cache_on_start(store: object) -> None:
    """Trim the gallery thumbnail cache to the configured bound (default ~1 GB) at startup.

    Scoped to the folder last inspected in Settings' thumbnail-cache section, mirroring
    :func:`_purge_trash_on_start`. Never silent when it removes anything.
    """
    from photorganizer.core import thumbnails

    from .views.settings import SettingsKey, SettingsStore

    assert isinstance(store, SettingsStore)
    root_str = store.get_str(SettingsKey.LAST_GALLERY_ROOT)
    if not root_str:
        return
    root = Path(root_str)
    if not root.is_dir():
        return
    max_bytes = store.get_int(SettingsKey.GALLERY_CACHE_MAX_MB) * 1024 * 1024
    report = thumbnails.evict_lru(root, max_bytes=max_bytes)
    if report.evicted_files:
        _tell_user(
            f"Trimmed the thumbnail cache under {root}: {report.evicted_files} file(s), "
            f"{humanize.naturalsize(report.evicted_bytes)}."
        )


def _start_housekeeping(window: MainWindow, store: object, on_done: Callable[[], None]) -> None:
    """Empty old trash and trim the thumbnail cache without holding up the window.

    An external drive that has to spin up first, or a large trash, takes a while.
    """
    from .workers import CancelToken, QtProgressReporter, Worker

    def job(_reporter: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
        _purge_trash_on_start(store)
        _evict_thumbnail_cache_on_start(store)
        return OperationResult()

    worker = Worker(job, QtProgressReporter(), background=True)
    worker.deliver_to(
        window.window,
        lambda _result: on_done(),
        lambda message: logger.warning("Start-up housekeeping failed: %s", message),
    )
    worker.start()


def main() -> int:
    """Launch the desktop application.

    Configures logging with a :class:`QtLogHandler` (the log bus), creates the Qt
    application and main window, shows it, and runs the event loop. Returns the process exit
    code. All Qt imports happen here, not at module import time.
    """
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from photorganizer.logging_setup import configure_logging, set_level

    from .log_bus import QtLogHandler

    handler = QtLogHandler()
    configure_logging(extra_handlers=[handler], file_logging=True)

    app = QApplication.instance() or QApplication(sys.argv)
    assert isinstance(app, QApplication)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName("photorganizer")
    app.setWindowIcon(QIcon(str(ICON_PATH)))

    from .views.backup import BackupView
    from .views.clean import CleanView
    from .views.convert import ConvertView
    from .views.dashboard import DashboardView
    from .views.gallery import GalleryView
    from .views.history import HistoryView
    from .views.import_ import ImportView
    from .views.organize import OrganizeView
    from .views.settings import LOG_LEVELS, SettingsKey, SettingsStore, SettingsView
    from .views.sync import SyncView
    from .workers import stop_all_workers

    store = SettingsStore()
    set_level(dict(LOG_LEVELS).get(store.get_str(SettingsKey.LOG_LEVEL), logging.INFO))
    apply_theme(app, store.get_str(SettingsKey.THEME))

    window = build_main_window(handler)
    assert isinstance(window, MainWindow)

    dashboard = DashboardView(window, store)
    window.replace_view("Dashboard", dashboard.widget)

    import_view = ImportView(window, store)
    window.replace_view("Import", import_view.widget)

    organize = OrganizeView(window, store)
    window.replace_view("Organize", organize.widget)

    gallery = GalleryView(window, store)
    window.replace_view("Gallery", gallery.widget)

    clean = CleanView(window, store)
    window.replace_view("Clean", clean.widget)

    # Point "Open Duplicate review" straight at the Duplicates tab inside Clean, not just
    # the Clean section — the default (set in DashboardView.__init__) only knows the section.
    def _open_duplicates() -> None:
        window.goto("Clean")
        clean.tabs.setCurrentWidget(clean.duplicates.widget)

    dashboard.open_duplicates = _open_duplicates

    convert = ConvertView(window, store)
    window.replace_view("Convert", convert.widget)

    sync_view = SyncView(window, store)
    window.replace_view("Sync", sync_view.widget)

    backup = BackupView(window, store)
    window.replace_view("Backup", backup.widget)

    def _open_sync(diff: LibraryDiff | None) -> None:
        window.goto("Sync")
        if diff is not None:
            sync_view.show_diff(diff)

    backup.open_sync = _open_sync

    history = HistoryView(window, store)
    window.replace_view("History", history.widget)

    settings = SettingsView(window, store)
    window.replace_view("Settings", settings.widget)

    window.goto("Backup")
    window.window.show()

    _tell_user("Photo Organizer started.")
    _start_housekeeping(window, store, on_done=settings.refresh)
    backup.start()
    exit_code = int(app.exec())
    stop_all_workers()  # the session can end without the window being closed first
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
