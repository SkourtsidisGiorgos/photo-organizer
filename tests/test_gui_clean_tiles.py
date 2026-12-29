"""The Blurry, Small images and JPG + RAW tabs: photos to look at, tick by tick."""

from __future__ import annotations

import shutil
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QListWidgetItem, QMessageBox

from photorganizer.core import busy, index, library, thumbnails, trash
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views import clean as clean_view
from photorganizer.gui.views.clean import CleanView
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.gui.widgets.photo_tiles import PhotoTiles


def _picture(path: Path, colour: int, size: tuple[int, int] = (300, 200)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (colour, 90, 160)).save(path, "JPEG")
    return path


@pytest.fixture
def drives(tmp_path: Path) -> tuple[Path, Path]:
    a, b = tmp_path / "a", tmp_path / "b"
    for i in range(4):
        _picture(a / "2026" / f"plain{i}.jpg", i * 50)
    (a / "2026" / "plain0.dng").write_bytes(b"raw 0")
    (a / "2026" / "plain1.dng").write_bytes(b"raw 1")
    shutil.copytree(a, b)
    for drive in (a, b):
        library.identify(drive)
        index.update(drive)
    return a, b


@pytest.fixture
def store(tmp_path: Path, drives: tuple[Path, Path]) -> SettingsStore:
    store = SettingsStore(tmp_path / "settings.json")
    store.set(SettingsKey.LAST_SYNC_ROOT_A, str(drives[0]))
    store.set(SettingsKey.LAST_SYNC_ROOT_B, str(drives[1]))
    return store


@pytest.fixture
def view(qtbot, store: SettingsStore) -> Iterator[CleanView]:
    window = MainWindow(QtLogHandler())
    qtbot.addWidget(window.window)
    view = CleanView(window, store)
    window.replace_view("Clean", view.widget)
    window.goto("Clean")
    window.window.show()
    yield view
    assert view._shell is window  # keeps both alive until here


def _photos(drive: Path) -> list[str]:
    return sorted(
        p.name
        for p in drive.rglob("*")
        if p.is_file() and ".photorganizer" not in p.relative_to(drive).parts
    )


def _find(qtbot, section: clean_view._CleanSection) -> None:
    with qtbot.waitSignal(section.signals.scan_finished, timeout=10000):
        section.scan_btn.click()


def _press(qtbot, section: clean_view._CleanSection, button: object) -> None:
    with qtbot.waitSignal(section.signals.delete_finished, timeout=10000):
        button.click()  # type: ignore[attr-defined]


def _item(tiles: PhotoTiles, name: str) -> QListWidgetItem:
    items = [tiles.item(row) for row in range(tiles.count())]
    return next(item for item in items if tiles.path_of(item).name == name)


def _untick(tiles: PhotoTiles, *names: str) -> None:
    for name in names:
        _item(tiles, name).setCheckState(Qt.CheckState.Unchecked)


def test_a_search_marks_nothing(qtbot, view: CleanView, drives: tuple[Path, Path]) -> None:
    before = _photos(drives[0])
    for section, count in ((view.blurry, 4), (view.small, 4), (view.pairs, 2)):
        assert not section.delete_btn.isEnabled()
        _find(qtbot, section)
        assert section.tiles.count() == count
        assert section._chosen() == []
        assert not section.delete_btn.isEnabled()
    assert _photos(drives[0]) == before


def test_the_photos_are_shown(qtbot, view: CleanView) -> None:
    view.tabs.setCurrentWidget(view.blurry.widget)
    section = view.blurry
    _find(qtbot, section)
    tiles = section.tiles
    qtbot.waitUntil(
        lambda: all(not tiles.item(row).icon().isNull() for row in range(tiles.count())),
        timeout=10000,
    )
    for i in range(4):  # each photo at its own name
        picture = _item(tiles, f"plain{i}.jpg").icon().pixmap(256, 256).toImage()
        assert abs(picture.pixelColor(20, 20).red() - i * 50) < 12
    assert "Sharpness 0" in tiles.item(0).text()
    assert "2026" in tiles.item(0).text()


def test_each_photo_appears_as_soon_as_it_is_ready(
    qtbot, view: CleanView, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_on = threading.Event()
    real, asked = thumbnails.get_thumbnail, []

    def slow_after_the_first(root: Path, path: Path) -> thumbnails.Thumbnail:
        asked.append(path)
        if len(asked) > 1:
            go_on.wait(10)
        return real(root, path)

    monkeypatch.setattr(thumbnails, "get_thumbnail", slow_after_the_first)
    view.tabs.setCurrentWidget(view.blurry.widget)
    tiles = view.blurry.tiles
    try:
        _find(qtbot, view.blurry)
        qtbot.waitUntil(lambda: bool(asked) and not tiles.item(0).icon().isNull(), timeout=5000)
        assert tiles.item(1).icon().isNull()
    finally:
        go_on.set()
    qtbot.waitUntil(lambda: not tiles.item(3).icon().isNull(), timeout=5000)


def test_only_photos_on_screen_get_a_picture_and_not_too_many_are_kept(
    qtbot, view: CleanView, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clean_view, "_MAX_PICTURES", 5)
    for i in range(60):
        _picture(drives[0] / "2025" / f"more{i:02}.jpg", i * 4, (64, 48))
    view._shell.window.resize(900, 640)
    view.tabs.setCurrentWidget(view.small.widget)
    section = view.small
    with qtbot.waitSignal(section.signals.pictures_shown, timeout=10000):
        _find(qtbot, section)
    tiles = section.tiles
    assert tiles.count() == 64
    on_screen = tiles.on_screen()
    assert 0 < len(on_screen) < 30
    assert tiles.item(0) in on_screen
    assert tiles.item(63).icon().isNull()

    with qtbot.waitSignal(section.signals.pictures_shown, timeout=10000):
        tiles.scrollToBottom()
    assert tiles.item(63) in tiles.on_screen()
    assert not tiles.item(63).icon().isNull()
    assert tiles.item(0) not in tiles.on_screen()
    assert tiles.item(0).icon().isNull()
    with qtbot.waitSignal(section.signals.pictures_shown, timeout=10000):
        tiles.scrollToTop()
    assert not tiles.item(0).icon().isNull()


def test_unticked_photos_go_from_both_drives_and_come_back(
    qtbot, view: CleanView, drives: tuple[Path, Path]
) -> None:
    before = _photos(drives[0])
    section = view.blurry
    _find(qtbot, section)
    _untick(section.tiles, "plain1.jpg", "plain3.jpg")
    assert section.delete_btn.text().startswith("Delete 2 photo(s)")
    assert "Will be deleted" in _item(section.tiles, "plain1.jpg").text()
    assert "Will be deleted" not in _item(section.tiles, "plain0.jpg").text()
    asked: list[int] = []
    section.confirm_delete = lambda files, _size: bool(asked.append(files)) or True
    _press(qtbot, section, section.delete_btn)

    assert asked == [2]
    for drive in drives:
        assert set(before) - set(_photos(drive)) == {"plain1.jpg", "plain3.jpg"}
    assert "2 file(s) here and 2 on the other drive" in section.summary_label.text()
    # The rest stays in the list, still ticked, to go on with.
    assert [section.tiles.path_of(section.tiles.item(r)).name for r in range(2)] == [
        section.path_of(c).name for c in section._candidates
    ]
    assert section._chosen() == []

    _press(qtbot, section, section.undo_btn)
    assert _photos(drives[0]) == _photos(drives[1]) == before
    assert section.tiles.count() == 4
    assert section._chosen() == []


def test_nothing_goes_without_a_yes(qtbot, view: CleanView, drives: tuple[Path, Path]) -> None:
    section = view.blurry
    _find(qtbot, section)
    section.keep_none_btn.click()
    assert len(section._chosen()) == 4
    section.confirm_delete = lambda _files, _size: False
    section.delete_btn.click()
    assert section._worker is None
    assert len(_photos(drives[0])) == 6
    section.keep_all_btn.click()
    assert section._chosen() == []


def test_a_jpg_goes_only_where_its_raw_is(
    qtbot, view: CleanView, drives: tuple[Path, Path]
) -> None:
    (drives[1] / "2026" / "plain1.dng").unlink()
    section = view.pairs
    _find(qtbot, section)
    assert "plain0.dng stays" in _item(section.tiles, "plain0.jpg").text()
    section.keep_none_btn.click()
    section.confirm_delete = lambda _files, _size: True
    (drives[0] / "2026" / "plain0.dng").unlink()  # gone since the search
    _press(qtbot, section, section.delete_btn)
    assert "plain0.jpg" in _photos(drives[0])
    assert "plain0.jpg" in _photos(drives[1])
    assert "plain1.jpg" not in _photos(drives[0])
    assert "plain1.jpg" in _photos(drives[1])
    assert "1 kept on the other drive" in section.summary_label.text()
    # What could not go is still in the list.
    assert [section.path_of(c).name for c in section._candidates] == ["plain0.jpg"]


def test_a_folder_inside_the_library_uses_the_trash_of_the_library(
    qtbot, view: CleanView, drives: tuple[Path, Path]
) -> None:
    section = view.small
    section.dir_edit.setText(str(drives[0] / "2026"))
    assert section.other.edit.text() == str(drives[1])
    _find(qtbot, section)
    _untick(section.tiles, "plain2.jpg")
    section.confirm_delete = lambda _files, _size: True
    _press(qtbot, section, section.delete_btn)
    assert "plain2.jpg" not in _photos(drives[0]) + _photos(drives[1])
    assert len(trash.list_operations(drives[0])) == 1
    assert not (drives[0] / "2026" / ".photorganizer").exists()


def test_duplicates_go_from_both_drives_too(
    qtbot, view: CleanView, drives: tuple[Path, Path]
) -> None:
    for drive in drives:
        shutil.copy2(drive / "2026" / "plain2.jpg", drive / "2026" / "again.jpg")
        shutil.copy2(drive / "2026" / "plain3.jpg", drive / "2026" / "again3.jpg")
        index.update(drive)
    section = view.duplicates
    section.min_size_spin.setValue(1)
    with qtbot.waitSignal(section.signals.scan_finished, timeout=10000):
        section.scan_btn.click()
    assert len(section._review_groups) == 2
    kept = {
        g.members[k].path.name
        for g, s in zip(section._review_groups, section._selections, strict=True)
        for k in s.kept
    }
    # On the other drive, the copy to keep of one of the two is missing.
    missing = next(name for name in kept if name in ("plain2.jpg", "again.jpg"))
    (drives[1] / "2026" / missing).unlink()
    section.confirm_delete = lambda _files, _size: True
    with qtbot.waitSignal(section.signals.delete_finished, timeout=10000):
        section.delete_btn.click()
    names = {"plain2.jpg", "again.jpg", "plain3.jpg", "again3.jpg"}
    assert names & set(_photos(drives[0])) == kept
    left = names & set(_photos(drives[1]))
    assert left == (kept - {missing}) | ({"plain2.jpg", "again.jpg"} - {missing})
    with qtbot.waitSignal(section.signals.delete_finished, timeout=10000):
        section.undo_btn.click()
    assert names <= set(_photos(drives[0]))


# --- The other drive ------------------------------------------------------------------------


def test_the_choice_of_drives_is_one_for_all_tabs(view: CleanView, store: SettingsStore) -> None:
    assert view.blurry.other.check.isChecked()
    view.blurry.other.check.click()
    view.tabs.setCurrentWidget(view.small.widget)
    assert not view.small.other.check.isChecked()
    assert not view.duplicates.other.check.isChecked()
    assert view.small.other.path_for(Path(view.small.dir_edit.text())) is None
    assert not store.get_bool(SettingsKey.GALLERY_DELETE_ON_BOTH)


def test_the_other_drive_belongs_to_the_folder_that_was_searched(
    view: CleanView, drives: tuple[Path, Path], tmp_path: Path
) -> None:
    a, b = drives
    other = view.blurry.other
    assert other.path_for(a) == b
    view.blurry.dir_edit.setText(str(b))
    assert other.edit.text() == str(a)
    assert other.path_for(a) == b  # what was found in A still goes from B, not from A twice
    view.blurry.dir_edit.setText(str(tmp_path))  # not one of the two libraries
    assert other.edit.text() == ""
    assert other.path_for(tmp_path) is None


def test_the_question_names_the_drives(
    qtbot, view: CleanView, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def answer(_parent: object, _title: str, text: str, *_rest: object) -> object:
        asked.append(text)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", answer)
    section = view.blurry
    _find(qtbot, section)
    section.keep_none_btn.click()
    section.delete_btn.click()
    shutil.rmtree(drives[1])
    section.delete_btn.click()
    section.other.check.click()
    section.delete_btn.click()
    assert "4 file(s)" in asked[0]
    assert "on both drives?" in asked[0]
    assert "isn't connected" in asked[1]
    assert "this folder only" in asked[2]
    assert len(_photos(drives[0])) == 6


# --- Tiles ----------------------------------------------------------------------------------


@pytest.fixture
def tiles(qtbot, tmp_path: Path) -> PhotoTiles:
    tiles = PhotoTiles()
    qtbot.addWidget(tiles)
    tiles.resize(600, 320)
    for name in ("one.jpg", "two.jpg"):
        tiles.add_photo(tmp_path / name, name, ticked=True)
    tiles.show()
    qtbot.waitExposed(tiles)
    return tiles


def _is_ticked(tiles: PhotoTiles, row: int = 0) -> bool:
    return tiles.item(row).checkState() == Qt.CheckState.Checked


def test_a_click_anywhere_turns_the_tick(qtbot, tiles: PhotoTiles) -> None:
    middle = tiles.visualItemRect(tiles.item(0)).center()
    left = Qt.MouseButton.LeftButton
    qtbot.mouseClick(tiles.viewport(), left, pos=middle)
    assert not _is_ticked(tiles)
    assert _is_ticked(tiles, 1)
    qtbot.wait(5)
    qtbot.mouseClick(tiles.viewport(), left, pos=middle)
    assert _is_ticked(tiles)


def test_a_click_on_the_box_turns_the_tick_once(qtbot, tiles: PhotoTiles) -> None:
    from PySide6.QtWidgets import QStyle, QStyleOptionViewItem

    option = QStyleOptionViewItem()
    tiles.initViewItemOption(option)
    index = tiles.indexFromItem(tiles.item(0))
    tiles.itemDelegate().initStyleOption(option, index)
    option.rect = tiles.visualItemRect(tiles.item(0))
    box = tiles.style().subElementRect(
        QStyle.SubElement.SE_ItemViewItemCheckIndicator, option, tiles
    )
    assert box.width() > 5
    qtbot.mouseClick(tiles.viewport(), Qt.MouseButton.LeftButton, pos=box.center())
    assert not _is_ticked(tiles)


def test_a_double_click_opens_the_photo_and_leaves_the_tick(
    qtbot, view: CleanView, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.fileName()))
    view.tabs.setCurrentWidget(view.blurry.widget)
    section = view.blurry
    _find(qtbot, section)
    tiles, left = section.tiles, Qt.MouseButton.LeftButton
    qtbot.waitUntil(lambda: tiles.visualItemRect(tiles.item(0)).height() > 50)
    where: QPoint = tiles.visualItemRect(tiles.item(0)).center()
    # What the mouse sends for a double click: a whole click first.
    qtbot.mouseClick(tiles.viewport(), left, pos=where)
    qtbot.mouseDClick(tiles.viewport(), left, pos=where)
    assert opened == [tiles.path_of(tiles.item(0)).name]
    assert section._chosen() == []


def test_photos_stay_listed_while_another_job_has_the_library(
    qtbot,
    view: CleanView,
    drives: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(busy, "_PATIENCE", 0.0)
    section, before = view.pairs, _photos(drives[0])
    _find(qtbot, section)
    listed = section.tiles.count()
    section.confirm_delete = lambda _count, _size: True
    section.tiles.item(0).setCheckState(Qt.CheckState.Unchecked)
    with (
        busy.working_on("a backup", drives[0]),
        qtbot.waitSignal(section.signals.scan_finished, timeout=10000),
    ):
        section.delete_btn.click()
    assert _photos(drives[0]) == before
    assert section.tiles.count() == listed > 0
    assert "in use by a backup. Nothing was changed" in caplog.text  # the notice bar shows it
    assert section.delete_btn.isEnabled()  # try again
