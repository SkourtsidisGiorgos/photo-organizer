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

logger = logging.getLogger(__name__)

#: Navigation sections shown in the sidebar. Real views replace the placeholders in 09-10.
_SECTIONS = ("Organize", "Clean", "Convert", "Settings")

#: Log levels offered by the panel's level filter.
_LEVELS: tuple[tuple[str, int], ...] = (
    ("Debug", logging.DEBUG),
    ("Info", logging.INFO),
    ("Warning", logging.WARNING),
    ("Error", logging.ERROR),
)


def _apply_fusion_style(app: object) -> None:
    """Apply a clean, modern Fusion style with a tuned light palette."""
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QApplication

    assert isinstance(app, QApplication)
    app.setStyle("Fusion")

    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(0xF5, 0xF6, 0xF8))
    palette.setColor(QPalette.ColorRole.Base, QColor(0xFF, 0xFF, 0xFF))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(0xEC, 0xEE, 0xF2))
    palette.setColor(QPalette.ColorRole.Text, QColor(0x1E, 0x21, 0x27))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(0x1E, 0x21, 0x27))
    palette.setColor(QPalette.ColorRole.Button, QColor(0xEC, 0xEE, 0xF2))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(0x1E, 0x21, 0x27))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(0x3D, 0x7E, 0xFF))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(0xFF, 0xFF, 0xFF))
    app.setPalette(palette)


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
        layout.setContentsMargins(0, 0, 0, 0)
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
            QMainWindow,
            QProgressBar,
            QSplitter,
            QStackedWidget,
            QVBoxLayout,
            QWidget,
        )

        from .log_bus import QtLogHandler

        assert isinstance(handler, QtLogHandler)

        self.window = QMainWindow()
        self.window.setWindowTitle("Photo Organizer")
        self.window.resize(960, 680)

        self.nav = QListWidget()
        self.nav.setObjectName("nav")
        self.nav.setMaximumWidth(180)
        self.stack = QStackedWidget()

        for section in _SECTIONS:
            self.nav.addItem(section)
            self.add_view(self._placeholder_view(section))
        self.nav.currentRowChanged.connect(self.stack.setCurrentIndex)
        self.nav.setCurrentRow(0)

        nav_and_stack = QHBoxLayout()
        nav_and_stack.addWidget(self.nav)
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
        outer.setContentsMargins(8, 8, 8, 8)
        outer.addWidget(splitter)
        self.window.setCentralWidget(central)

        # Status bar with a progress bar.
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(220)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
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

    def set_progress(self, value: int, maximum: int = 100) -> None:
        """Update the status-bar progress bar (call from the main thread / a slot)."""
        self.progress.setRange(0, max(maximum, 1))
        self.progress.setValue(value)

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


def main() -> int:
    """Launch the desktop application.

    Configures logging with a :class:`QtLogHandler` (the log bus), creates the Qt
    application and main window, shows it, and runs the event loop. Returns the process exit
    code. All Qt imports happen here, not at module import time.
    """
    from PySide6.QtWidgets import QApplication

    from photorganizer.logging_setup import configure_logging

    from .log_bus import QtLogHandler

    handler = QtLogHandler()
    configure_logging(extra_handlers=[handler])

    app = QApplication.instance() or QApplication(sys.argv)
    _apply_fusion_style(app)

    window = build_main_window(handler)
    assert isinstance(window, MainWindow)

    from .views.clean import CleanView
    from .views.convert import ConvertView
    from .views.organize import OrganizeView
    from .views.settings import SettingsStore, SettingsView

    store = SettingsStore()

    organize = OrganizeView(window)
    window.replace_view("Organize", organize.widget)

    clean = CleanView(window, store)
    window.replace_view("Clean", clean.widget)

    convert = ConvertView(window, store)
    window.replace_view("Convert", convert.widget)

    settings = SettingsView(window, store)
    window.replace_view("Settings", settings.widget)

    window.window.show()

    logger.info("Photo Organizer started.")
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
