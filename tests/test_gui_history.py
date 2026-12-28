"""The History page."""

from __future__ import annotations

from pathlib import Path

import pytest

from photorganizer.core import disks, history, library
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.history import NOT_CONNECTED, NOTHING_YET, HistoryView
from photorganizer.gui.views.settings import SettingsKey, SettingsStore


@pytest.fixture
def drives(tmp_path: Path) -> tuple[Path, Path]:
    found = tmp_path / "ONE", tmp_path / "TWO"
    for drive in found:
        drive.mkdir()
        library.identify(drive)
    return found


@pytest.fixture
def view(qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HistoryView:
    monkeypatch.setattr(disks, "drive_name", lambda folder: folder.name)
    window = MainWindow(QtLogHandler())
    qtbot.addWidget(window.window)
    view = HistoryView(window, SettingsStore(tmp_path / "settings.json"))
    window.replace_view("History", view.widget)
    window.goto("Backup")
    return view


def _rows(view: HistoryView) -> list[str]:
    table = view.table
    return [table.item(row, 1).text() for row in range(table.rowCount())]


def _open(qtbot, view: HistoryView) -> None:
    view._shell.goto("Backup")
    view._shell.goto("History")
    texts = view.empty_label, view.status_label
    qtbot.waitUntil(
        lambda: view._worker is None and any(label.text() for label in texts), timeout=5000
    )


def test_opening_the_page_shows_both_drives(
    qtbot, view: HistoryView, drives: tuple[Path, Path]
) -> None:
    one, two = drives
    view._store.set(SettingsKey.LAST_SYNC_ROOT_A, str(one))
    view._store.set(SettingsKey.LAST_SYNC_ROOT_B, str(two))
    _open(qtbot, view)
    assert view.empty_label.text() == NOTHING_YET

    history.note("On one.", one)
    history.note("On both.", one, two)
    history.note("Trouble on two.", two, problem=True)
    _open(qtbot, view)

    assert _rows(view) == ["⚠ Trouble on two.", "On both.", "On one."]
    assert view.table.item(0, 0).text()[:2] == "20"
    assert view.status_label.text() == "Read from ONE and TWO."

    two.rename(two.with_name("away"))
    view.refresh()
    qtbot.waitUntil(lambda: view.status_label.text() == "Read from ONE.", timeout=5000)
    assert _rows(view) == ["On both.", "On one."]


def test_a_refresh_during_a_refresh_is_not_lost(
    qtbot, view: HistoryView, monkeypatch: pytest.MonkeyPatch
) -> None:
    times: list[int] = []
    monkeypatch.setattr(history, "read", lambda *_roots: times.append(1) or [])
    view.refresh()
    view.refresh()
    view.refresh()
    qtbot.waitUntil(lambda: len(times) == 2 and view._worker is None, timeout=5000)


def test_drives_are_found_without_being_chosen(
    qtbot, view: HistoryView, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _open(qtbot, view)
    assert view.empty_label.text() == NOT_CONNECTED
    history.note("Found me.", drives[0])
    monkeypatch.setattr(disks, "external_drives", lambda: [drives[0]])
    view.refresh_btn.click()
    qtbot.waitUntil(lambda: _rows(view) == ["Found me."], timeout=5000)


def test_an_unreadable_history_is_told(qtbot, view: HistoryView, drives: tuple[Path, Path]) -> None:
    (drives[0] / ".photorganizer" / "history.jsonl").mkdir()
    view._store.set(SettingsKey.LAST_SYNC_ROOT_A, str(drives[0]))
    _open(qtbot, view)
    assert view.status_label.text().startswith("⚠ ")
