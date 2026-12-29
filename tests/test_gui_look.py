"""The window around the pages, and what all pages have in common."""

from __future__ import annotations

import logging
import re
import shutil
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication, QLabel, QScrollArea, QSpinBox, QTableWidget, QWidget

from photorganizer.core import index, library
from photorganizer.gui import app as app_module
from photorganizer.gui import theme
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.backup import BackupView
from photorganizer.gui.views.clean import CleanView
from photorganizer.gui.views.convert import ConvertView
from photorganizer.gui.views.dashboard import _SHARE_ROLE, DashboardView
from photorganizer.gui.views.gallery import GalleryView
from photorganizer.gui.views.help import HelpView
from photorganizer.gui.views.history import HistoryView
from photorganizer.gui.views.import_ import ImportView
from photorganizer.gui.views.organize import OrganizeView
from photorganizer.gui.views.settings import (
    SettingsKey,
    SettingsStore,
    SettingsView,
    follow_library,
)
from photorganizer.gui.views.sync import SyncView
from photorganizer.gui.widgets import say_when_empty, scrollable
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.models import OperationResult

_VIEWS = {
    "Backup": BackupView,
    "Gallery": GalleryView,
    "Import": ImportView,
    "Clean": CleanView,
    "History": HistoryView,
    "Dashboard": DashboardView,
    "Organize": OrganizeView,
    "Convert": ConvertView,
    "Sync": SyncView,
    "Settings": SettingsView,
    "Help": HelpView,
}


@pytest.fixture
def store(tmp_path: Path) -> SettingsStore:
    return SettingsStore(tmp_path / "settings.json")


@pytest.fixture
def shell(qtbot) -> Iterator[MainWindow]:
    """The window, getting log lines as in the app."""
    handler = QtLogHandler()
    handler.setLevel(logging.INFO)
    logger = logging.getLogger("photorganizer")
    logger.addHandler(handler)
    level = logger.level
    logger.setLevel(logging.INFO)
    window = MainWindow(handler)
    qtbot.addWidget(window.window)
    window.window.show()
    yield window
    logger.removeHandler(handler)
    logger.setLevel(level)


@pytest.fixture
def drives(tmp_path: Path) -> tuple[Path, Path]:
    a, b = tmp_path / "a", tmp_path / "b"
    for i, year in enumerate(("2021", "2022", "2022", "2024")):
        path = a / year / "05" / f"{year}0501_12000{i}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (60, 40), (i * 60, 80, 90)).save(path)
    shutil.copytree(a, b)
    for drive in (a, b):
        library.identify(drive)
    return a, b


log = logging.getLogger("photorganizer.test_gui_look")


# --- Log and notice -------------------------------------------------------------------------


def test_the_log_is_hidden_until_asked_for(shell: MainWindow) -> None:
    assert not shell.log_panel.widget.isVisible()
    shell.log_btn.click()
    assert shell.log_panel.widget.isVisible()
    assert shell.log_btn.text() == "Hide log"
    shell.log_btn.click()
    assert not shell.log_panel.widget.isVisible()
    assert shell.log_btn.text() == "Show log"


def test_a_warning_is_shown_without_the_log(shell: MainWindow) -> None:
    log.info("just so you know")
    assert "just so you know" in shell.log_panel.text.toPlainText()
    assert not shell.notice.isVisible()
    log.warning("Folder does not exist: %s", "/x")
    assert shell.notice.isVisible()
    assert shell.notice_label.text() == "⚠  Folder does not exist: /x"
    log.error("Second")
    log.error("Third")
    assert shell.notice_label.text() == "⚠  Third  (2 more in the log)"


def test_the_notice_goes_with_the_page_or_when_the_log_opens(shell: MainWindow) -> None:
    log.warning("one")
    shell.goto("Sync")
    assert not shell.notice.isVisible()
    log.warning("two")
    assert shell.notice_label.text() == "⚠  two"
    shell.log_btn.click()
    assert not shell.notice.isVisible()
    log.warning("three")
    assert not shell.notice.isVisible()
    assert "three" in shell.log_panel.text.toPlainText()


def test_a_page_without_a_folder_says_so(shell: MainWindow, store: SettingsStore) -> None:
    view = CleanView(shell, store)
    shell.replace_view("Clean", view.widget)
    shell.goto("Clean")
    view.blurry.scan_btn.click()
    assert shell.notice.isVisible()
    assert "Select a folder" in shell.notice_label.text()


def test_markup_in_a_file_name_is_not_run(shell: MainWindow) -> None:
    log.warning("<b>bold</b>.jpg")
    assert shell.notice_label.textFormat() == Qt.TextFormat.PlainText


# --- Pages ----------------------------------------------------------------------------------


def test_the_everyday_pages_come_first(shell: MainWindow) -> None:
    names = [shell.nav.item(row).text().strip() for row in range(shell.nav.count())]
    assert names == list(_VIEWS)
    assert shell.stack.currentIndex() == 0
    for row in range(shell.nav.count()):
        assert not shell.nav.item(row).icon().isNull()


@pytest.mark.parametrize("dark", [False, True])
def test_no_page_is_squashed(qtbot, shell: MainWindow, store: SettingsStore, dark: bool) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    before = app.styleSheet()
    try:
        views = {name: build(shell, store) for name, build in _VIEWS.items()}
        for name, view in views.items():
            shell.replace_view(name, view.widget)
        app.setStyleSheet(theme._stylesheet(dark))
        shell.window.resize(1080, 720)
        for name, view in views.items():
            shell.goto(name)
            QApplication.processEvents()
            page = view.widget
            needs = page.minimumSizeHint()
            assert page.height() >= needs.height(), name
            assert page.width() >= needs.width(), name
            area = shell.stack.currentWidget()
            assert isinstance(area, QScrollArea)
            assert not area.horizontalScrollBar().isVisible(), (name, needs)
            # Only the long pages scroll.
            if name not in ("Settings", "Dashboard"):
                assert not area.verticalScrollBar().isVisible(), (name, needs)
    finally:
        app.setStyleSheet(before)


def test_an_old_message_does_not_follow_to_the_next_page(shell: MainWindow) -> None:
    shell.goto("Organize")
    shell.set_status("Preview: 7 planned move(s)")
    shell.goto("Sync")
    assert shell.status_label.text() == "Ready"


def test_the_message_of_a_running_job_stays(qtbot, shell: MainWindow) -> None:
    go_on = threading.Event()

    def job(_rep: QtProgressReporter, _cancel: CancelToken) -> OperationResult:
        go_on.wait(10)
        return OperationResult()

    worker = Worker(job, QtProgressReporter())
    with qtbot.waitSignal(worker.finished, timeout=10000):
        worker.start()
        shell.set_status("Copying…")
        shell.goto("Sync")
        try:
            assert shell.status_label.text() == "Copying…"
        finally:
            go_on.set()
    worker.wait()


def test_the_window_comes_back_as_it_was(qtbot, store: SettingsStore) -> None:
    first = MainWindow(QtLogHandler())
    first.remember_layout(store)
    assert not first.log_btn.isChecked()
    first.window.resize(930, 610)
    first.window.show()
    first.log_btn.click()
    first.window.close()

    again = MainWindow(QtLogHandler())
    qtbot.addWidget(again.window)
    again.remember_layout(SettingsStore(store.path))
    assert again.log_btn.isChecked()
    assert again.window.height() == 610  # the width depends on the screen of the test


def test_a_broken_saved_window_size_is_ignored(qtbot, store: SettingsStore) -> None:
    store.set(SettingsKey.WINDOW_GEOMETRY, "nonsense")
    window = MainWindow(QtLogHandler())
    qtbot.addWidget(window.window)
    window.remember_layout(store)
    assert window.window.width() >= 820


# --- Folders fill in by themselves ----------------------------------------------------------


def test_a_folder_that_is_gone_is_replaced_by_the_library(
    shell: MainWindow, store: SettingsStore, drives: tuple[Path, Path], tmp_path: Path
) -> None:
    from PySide6.QtWidgets import QLineEdit

    edit = QLineEdit("/media/old name/photos")
    follow_library(shell, "Clean", edit, lambda: store.library(SettingsKey.LAST_CLEAN_DIR))
    assert edit.text() == "/media/old name/photos"  # nothing better is known
    store.set(SettingsKey.LAST_SYNC_ROOT_A, str(drives[0]))
    shell.goto("Clean")
    assert edit.text() == str(drives[0])
    edit.setText(str(tmp_path))  # the user's own choice, and it exists
    shell.goto("Backup")
    shell.goto("Clean")
    assert edit.text() == str(tmp_path)


def test_a_saved_folder_that_exists_wins(
    store: SettingsStore, drives: tuple[Path, Path], tmp_path: Path
) -> None:
    store.set(SettingsKey.LAST_SYNC_ROOT_A, str(drives[0]))
    store.set(SettingsKey.LAST_CLEAN_DIR, str(tmp_path))
    assert store.library(SettingsKey.LAST_CLEAN_DIR) == str(tmp_path)
    store.set(SettingsKey.LAST_CLEAN_DIR, "/gone")
    assert store.library(SettingsKey.LAST_CLEAN_DIR) == str(drives[0])
    store.set(SettingsKey.LAST_SYNC_ROOT_A, "/unplugged")
    assert store.library(SettingsKey.LAST_CLEAN_DIR) == "/gone"


def test_the_trash_is_never_emptied_because_a_folder_was_filled_in(
    shell: MainWindow, store: SettingsStore, drives: tuple[Path, Path]
) -> None:
    """The folder in the Trash box is what the app empties at start: only the user sets it."""
    store.set(SettingsKey.LAST_SYNC_ROOT_A, str(drives[0]))
    view = SettingsView(shell, store)
    shell.replace_view("Settings", view.widget)
    shell.goto("Settings")
    assert view.cache_root_edit.text() == str(drives[0])
    assert view.trash_root_edit.text() == ""
    view._on_save()
    assert store.get_str(SettingsKey.LAST_TRASH_ROOT) == ""


def test_the_gallery_opens_the_library_by_itself_once(
    qtbot, shell: MainWindow, store: SettingsStore, drives: tuple[Path, Path]
) -> None:
    store.set(SettingsKey.LAST_SYNC_ROOT_A, str(drives[0]))
    view = GalleryView(shell, store)
    shell.replace_view("Gallery", view.widget)
    loaded: list[int] = []
    view.signals.tree_loaded.connect(lambda: loaded.append(1))
    with qtbot.waitSignal(view.signals.tree_loaded, timeout=10000):
        shell.goto("Gallery")
    assert view.tree.topLevelItem(0).text(0) == "All photos (4)"
    shell.goto("Backup")
    shell.goto("Gallery")
    qtbot.wait(100)
    assert loaded == [1]


def test_the_dashboard_fills_itself_only_from_an_index(
    qtbot, shell: MainWindow, store: SettingsStore, drives: tuple[Path, Path]
) -> None:
    """Without one, every photo would have to be opened."""
    store.set(SettingsKey.LAST_SYNC_ROOT_A, str(drives[0]))
    view = DashboardView(shell, store)
    shell.replace_view("Dashboard", view.widget)
    shell.goto("Dashboard")
    assert view._worker is None

    index.update(drives[0])
    shell.goto("Backup")
    shell.set_progress(3, 10)  # of a job on another page
    with qtbot.waitSignal(view.signals.job_finished, timeout=10000):
        shell.goto("Dashboard")
        shell.set_status("Copying…")
    assert view._report is not None
    assert view._report.source == "index"
    assert shell.status_label.text() == "Copying…"
    assert shell.progress.value() == 3
    assert shell.progress.isVisible()

    table = view.year_table
    assert [table.item(row, 0).text() for row in range(3)] == ["2021", "2022", "2024"]
    assert [table.item(row, 3).data(_SHARE_ROLE) for row in range(3)] == [0.5, 1.0, 0.5]
    last = table.visualRect(table.model().index(2, 0))
    assert last.bottom() <= table.viewport().height()  # all years can be seen
    shell.goto("Backup")
    shell.goto("Dashboard")
    assert view._worker is None


def test_the_bars_are_drawn(
    qtbot, shell: MainWindow, store: SettingsStore, drives: tuple[Path, Path]
) -> None:
    index.update(drives[0])
    store.set(SettingsKey.LAST_SYNC_ROOT_A, str(drives[0]))
    view = DashboardView(shell, store)
    shell.replace_view("Dashboard", view.widget)
    with qtbot.waitSignal(view.signals.job_finished, timeout=10000):
        shell.goto("Dashboard")
    QApplication.processEvents()
    table = view.year_table
    picture = table.viewport().grab().toImage()

    def blue(row: int) -> int:
        cell = table.visualRect(table.model().index(row, 3))
        y = cell.center().y()
        return sum(
            picture.pixelColor(x, y).name().upper() == theme.ACCENT
            for x in range(cell.left(), cell.right())
        )

    assert blue(1) > 100
    assert abs(blue(0) * 2 - blue(1)) < 12


def test_sync_opens_the_first_tab_with_something_in_it(
    qtbot, shell: MainWindow, store: SettingsStore, drives: tuple[Path, Path]
) -> None:
    a, b = drives
    (a / "2024" / "05" / "new.jpg").write_bytes(b"new")
    store.set(SettingsKey.LAST_SYNC_ROOT_A, str(a))
    store.set(SettingsKey.LAST_SYNC_ROOT_B, str(b))
    view = SyncView(shell, store)
    qtbot.addWidget(view.widget)
    assert view.tabs.currentIndex() == 0
    with qtbot.waitSignal(view.signals.job_finished, timeout=20000):
        view._on_compare()
    assert view.tabs.tabText(view.tabs.currentIndex()) == "Only on A (1)"


# --- Small things ---------------------------------------------------------------------------


def test_the_hint_is_there_only_while_a_table_is_empty(qtbot) -> None:
    table = QTableWidget(0, 1)
    qtbot.addWidget(table)
    hint = say_when_empty(table, "Nothing yet")
    table.show()
    assert hint.isVisible()
    table.setRowCount(2)
    assert not hint.isVisible()
    table.setRowCount(0)
    assert hint.isVisible()


def _wheel(widget: QWidget) -> None:
    middle = QPointF(widget.rect().center())
    event = QWheelEvent(
        middle,
        QPointF(widget.mapToGlobal(widget.rect().center())),
        QPoint(0, -120),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(widget, event)


def test_scrolling_the_page_does_not_change_the_numbers_on_it(qtbot) -> None:
    from PySide6.QtWidgets import QVBoxLayout

    page = QWidget()
    layout = QVBoxLayout(page)
    spin = QSpinBox()
    spin.setValue(50)
    other = QSpinBox()
    layout.addWidget(spin)
    layout.addWidget(other)
    layout.addWidget(QLabel("\n" * 80))
    area = scrollable(page)
    qtbot.addWidget(area)
    area.resize(200, 200)
    area.show()
    qtbot.waitExposed(area)
    other.setFocus()
    _wheel(spin)
    assert spin.value() == 50
    spin.setFocus()
    qtbot.waitUntil(spin.hasFocus)
    _wheel(spin)
    assert spin.value() == 49  # clicked into, so it is meant


@pytest.mark.parametrize("dark", [False, True])
def test_every_picture_of_the_stylesheet_exists(dark: bool) -> None:
    pictures = re.findall(r'url\("([^"]+)"\)', theme._stylesheet(dark))
    assert len(pictures) >= 4
    assert all(Path(p).is_file() for p in pictures)


def test_every_page_has_its_own_icon(qtbot) -> None:
    assert set(theme._ICONS) == set(app_module._SECTIONS)
    drawn = [
        theme.section_icon(name).pixmap(40, 40).toImage().constBits().tobytes()
        for name in app_module._SECTIONS
    ]
    assert len(set(drawn)) == len(drawn)
