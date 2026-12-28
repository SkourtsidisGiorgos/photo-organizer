"""The Similar photos tab."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import Qt

from photorganizer.core import dates, index, library
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.clean import CleanView
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.views.similar import SimilarReviewSection
from test_similar import NOON, save, scene


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


@pytest.fixture
def drives(tmp_path: Path) -> tuple[Path, Path]:
    found = tmp_path / "a", tmp_path / "b"
    for drive in found:
        for i in (1, 2):
            save(scene(i), drive / "2026" / f"photo{i}.jpg")
            save(scene(i, size=(400, 300)), drive / "Chats" / f"small{i}.jpg")
        for i in range(2):
            save(scene(9, shift=i * 8), drive / "2026" / f"series{i}.jpg", taken=NOON)
        library.identify(drive)
        index.update(drive)
    return found


@pytest.fixture
def tab(qtbot, tmp_path: Path, drives: tuple[Path, Path]) -> Iterator[SimilarReviewSection]:
    store = SettingsStore(tmp_path / "settings.json")
    store.set(SettingsKey.LAST_CLEAN_DIR, str(drives[0]))
    store.set(SettingsKey.LAST_SYNC_ROOT_A, str(drives[0]))
    store.set(SettingsKey.LAST_SYNC_ROOT_B, str(drives[1]))
    window = MainWindow(QtLogHandler())
    qtbot.addWidget(window.window)
    view = CleanView(window, store)
    qtbot.addWidget(view.widget)
    tab = view.similar
    with qtbot.waitSignal(tab.signals.scan_finished, timeout=20000):
        tab.scan_btn.click()
    yield tab  # and keep the view that holds it
    assert view.similar is tab


def _names(drive: Path) -> list[str]:
    return sorted(p.name for p in drive.rglob("*.jpg") if ".photorganizer" not in p.parts)


def _group_with(tab: SimilarReviewSection, name: str) -> int:
    return next(
        i for i, g in enumerate(tab._review_groups) if any(m.path.name == name for m in g.members)
    )


def test_nothing_is_marked_at_first(tab: SimilarReviewSection) -> None:
    assert tab.group_list.count() == 3
    assert tab._totals()[0] == 0
    assert not tab.delete_btn.isEnabled()
    tab.group_list.setCurrentRow(0)
    states = [tab.tiles.item(i).checkState() for i in range(tab.tiles.count())]
    assert states == [Qt.CheckState.Checked] * 2
    assert tab.tiles.item(0).text().startswith("★ photo")
    assert "800x600" in tab.tiles.item(0).text()
    assert "Chats" in tab.tiles.item(1).text()


def test_pictures_are_shown(qtbot, tab: SimilarReviewSection) -> None:
    tab.group_list.setCurrentRow(0)
    qtbot.waitUntil(
        lambda: all(not tab.tiles.item(i).icon().isNull() for i in range(2)), timeout=10000
    )


def test_ticks_and_buttons(tab: SimilarReviewSection) -> None:
    series = _group_with(tab, "series0.jpg")
    tab.group_list.setCurrentRow(series)
    tab.tiles.item(1).setCheckState(Qt.CheckState.Unchecked)
    assert tab._selections[series].kept == {0}
    assert tab._totals()[0] == 1
    tab._keep_all()
    assert tab._totals()[0] == 0
    tab._keep_best()
    assert tab._selections[series].kept == {0}
    tab._keep_all()

    tab._untick_smaller_copies()
    assert tab._totals()[0] == 2  # the small copies, and nothing of the series
    assert tab._selections[series].kept == {0, 1}


def test_unticking_everything_deletes_nothing(tab: SimilarReviewSection) -> None:
    tab.group_list.setCurrentRow(0)
    for i in range(2):
        tab.tiles.item(i).setCheckState(Qt.CheckState.Unchecked)
    assert tab._totals()[0] == 0
    assert "all stay" in tab.group_list.item(0).text()


def test_delete_on_both_drives_and_undo(
    qtbot, tab: SimilarReviewSection, drives: tuple[Path, Path]
) -> None:
    before = _names(drives[0])
    tab._untick_smaller_copies()
    tab.confirm_delete = lambda files, _size: files == 2
    with qtbot.waitSignal(tab.signals.delete_finished, timeout=15000):
        tab.delete_btn.click()
    left = ["photo1.jpg", "photo2.jpg", "series0.jpg", "series1.jpg"]
    assert _names(drives[0]) == _names(drives[1]) == left
    assert "2 file(s) here and 2 on the other drive" in tab.summary_label.text()
    assert tab.tiles.count() == 0

    with qtbot.waitSignal(tab.signals.delete_finished, timeout=15000):
        tab.undo_btn.click()
    assert _names(drives[0]) == _names(drives[1]) == before


def test_only_this_drive_when_the_box_is_off(
    qtbot, tab: SimilarReviewSection, drives: tuple[Path, Path]
) -> None:
    tab.other.check.click()
    tab._untick_smaller_copies()
    tab.confirm_delete = lambda _files, _size: True
    with qtbot.waitSignal(tab.signals.delete_finished, timeout=15000):
        tab.delete_btn.click()
    assert len(_names(drives[0])) == 4
    assert len(_names(drives[1])) == 6


def test_the_question_says_where(
    tab: SimilarReviewSection, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QMessageBox

    asked: list[str] = []

    def answer(_parent: object, _title: str, text: str, *_rest: object) -> object:
        asked.append(text)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", answer)
    assert not tab.confirm_delete(3, 1000)
    tab.other.edit.setText("/not/connected")
    tab.confirm_delete(3, 1000)
    tab.other.check.click()
    tab.confirm_delete(3, 1000)
    assert "on both drives?" in asked[0]
    assert "isn't connected" in asked[1]
    assert "this folder only" in asked[2]
