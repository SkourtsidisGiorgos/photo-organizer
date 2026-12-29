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
    from PySide6.QtWidgets import QFrame

    from photorganizer.core.sync import LibraryDiff

    from .views.settings import SettingsStore

logger = logging.getLogger(__name__)

#: App name shown in the window title, taskbar, and OS app switcher.
APP_NAME = "Photo Organizer"

#: App icon shown in the window title bar, taskbar, and OS app switcher.
ICON_PATH = Path(__file__).parent / "resources" / "icon.png"

#: The pages in the sidebar: the everyday ones first, then the tools.
_SECTIONS = (
    "Backup",
    "Gallery",
    "Import",
    "Clean",
    "History",
    "Dashboard",
    "Organize",
    "Convert",
    "Sync",
    "Settings",
    "Help",
)

#: Log levels offered by the panel's level filter.
_LEVELS: tuple[tuple[str, int], ...] = (
    ("Debug", logging.DEBUG),
    ("Info", logging.INFO),
    ("Warning", logging.WARNING),
    ("Error", logging.ERROR),
)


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
        from PySide6.QtCore import QSize, Qt
        from PySide6.QtWidgets import (
            QHBoxLayout,
            QLabel,
            QListWidget,
            QListWidgetItem,
            QProgressBar,
            QPushButton,
            QSplitter,
            QStackedWidget,
            QVBoxLayout,
            QWidget,
        )

        from .log_bus import QtLogHandler

        assert isinstance(handler, QtLogHandler)

        from PySide6.QtGui import QIcon

        from .theme import section_icon
        from .window import AppWindow

        self.window = AppWindow()
        self.window.setWindowTitle(APP_NAME)
        self.window.setWindowIcon(QIcon(str(ICON_PATH)))
        self.window.resize(1080, 720)
        self.window.setMinimumSize(820, 560)

        self.nav = QListWidget()
        self.nav.setObjectName("nav")
        self.nav.setFixedWidth(190)
        self.nav.setIconSize(QSize(20, 20))
        self.stack = QStackedWidget()
        self._when_shown: dict[str, list[Callable[[], None]]] = {}

        for section in _SECTIONS:
            self.nav.addItem(QListWidgetItem(section_icon(section), f" {section}"))
            self.add_view(self._placeholder_view(section))
        self.nav.currentRowChanged.connect(self._on_page_changed)

        # Sidebar: app title above the navigation list, sharing its background.
        app_title = QLabel(APP_NAME)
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
        self.log_panel = LogPanel()
        handler.bridge.record.connect(self.log_panel.append_record)
        handler.bridge.warning.connect(self._show_notice)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(top)
        splitter.addWidget(self.log_panel.widget)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)

        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(splitter, 1)
        outer.addWidget(self._build_notice())
        self.window.setCentralWidget(central)

        # Status bar with a progress bar (hidden while idle).
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(220)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        self.status_label = QLabel("Ready")
        status = self.window.statusBar()
        status.setContentsMargins(8, 2, 8, 2)
        status.addWidget(self.status_label, 1)
        status.addPermanentWidget(self.progress)
        self.log_btn = QPushButton()
        self.log_btn.setObjectName("logToggle")
        self.log_btn.setCheckable(True)
        self.log_btn.toggled.connect(self._show_log)
        status.addPermanentWidget(self.log_btn)
        self._show_log(False)
        self.nav.setCurrentRow(0)

    def _build_notice(self) -> QFrame:
        """The bar for the latest warning, which otherwise only the hidden log would show."""
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton

        self.notice = QFrame()
        self.notice.setObjectName("notice")
        self.notice_label = QLabel()
        self.notice_label.setWordWrap(True)
        self.notice_label.setTextFormat(Qt.TextFormat.PlainText)
        details = QPushButton("Show log")
        details.clicked.connect(lambda: self.log_btn.setChecked(True))
        close = QPushButton("Close")
        close.clicked.connect(self._clear_notice)
        row = QHBoxLayout(self.notice)
        row.setContentsMargins(12, 6, 8, 6)
        row.addWidget(self.notice_label, 1)
        row.addWidget(details)
        row.addWidget(close)
        self._clear_notice()
        return self.notice

    def _show_notice(self, text: str) -> None:
        self._notices += 1
        if self.log_btn.isChecked():
            return
        more = f"  ({self._notices - 1:,} more in the log)" if self._notices > 1 else ""
        self.notice_label.setText(f"⚠  {text}{more}")
        self.notice.setVisible(True)

    def _clear_notice(self) -> None:
        self._notices = 0
        self.notice.setVisible(False)

    def _show_log(self, visible: bool) -> None:
        self.log_panel.widget.setVisible(visible)
        self.log_btn.setText("Hide log" if visible else "Show log")
        if visible:
            self._clear_notice()

    def _on_page_changed(self, row: int) -> None:
        from .workers import running_workers

        self.stack.setCurrentIndex(row)
        self._clear_notice()
        if not any(not job.background for job in running_workers()):
            self.set_status("Ready")  # what the last page reported says nothing about this one
        for tell in self._when_shown.get(_SECTIONS[row], ()):
            tell()

    def when_shown(self, section: str, tell: Callable[[], None]) -> None:
        """Call ``tell`` every time the user opens ``section``."""
        self._when_shown.setdefault(section, []).append(tell)

    def add_view(self, widget: object) -> None:
        """Register a feature view widget into the navigation stack."""
        from PySide6.QtWidgets import QWidget

        from .widgets import scrollable

        assert isinstance(widget, QWidget)
        self.stack.addWidget(scrollable(widget))

    def replace_view(self, section: str, widget: object) -> None:
        """Swap the placeholder for ``section`` (e.g. ``"Organize"``) with a real view.

        Used by prompts 09-10 to slot a built view into the navigation stack in place of its
        placeholder, preserving the section's sidebar position and the placeholders of the
        other sections.
        """
        from PySide6.QtWidgets import QWidget

        from .widgets import scrollable

        assert isinstance(widget, QWidget)
        index = _SECTIONS.index(section)
        old = self.stack.widget(index)
        self.stack.insertWidget(index, scrollable(widget))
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

    def remember_layout(self, store: SettingsStore) -> None:
        """Put the window where it was last time, and save that again when it closes."""
        from PySide6.QtCore import QByteArray

        from .views.settings import SettingsKey

        saved = QByteArray.fromHex(store.get_str(SettingsKey.WINDOW_GEOMETRY).encode())
        if not saved.isEmpty():
            self.window.restoreGeometry(saved)
        self.log_btn.setChecked(store.get_bool(SettingsKey.SHOW_LOG))

        def save() -> None:
            geometry = bytes(self.window.saveGeometry().data()).hex()
            store.update(
                {
                    SettingsKey.WINDOW_GEOMETRY: geometry,
                    SettingsKey.SHOW_LOG: self.log_btn.isChecked(),
                }
            )

        self.window.about_to_close = save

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
    from photorganizer.core.busy import LibraryBusyError

    from .views.settings import SettingsKey, SettingsStore

    assert isinstance(store, SettingsStore)
    root_str = store.get_str(SettingsKey.LAST_TRASH_ROOT)
    if not root_str:
        return
    root = Path(root_str)
    if not root.is_dir():
        return
    retention_days = store.get_int(SettingsKey.TRASH_RETENTION_DAYS)
    try:
        report = trash.purge(root, older_than=timedelta(days=retention_days))
    except LibraryBusyError as exc:  # there is time until the next start
        logger.info("Not emptying the trash now: %s", exc)
        return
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
    from .theme import apply_theme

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
    from .views.help import HelpView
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

    window.replace_view("Help", HelpView(window, store).widget)

    window.goto("Backup")
    window.remember_layout(store)
    window.window.show()

    _tell_user("Photo Organizer started.")
    _start_housekeeping(window, store, on_done=settings.refresh)
    backup.start()
    exit_code = int(app.exec())
    stop_all_workers()  # the session can end without the window being closed first
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
