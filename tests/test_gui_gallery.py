"""Headless smoke tests for the Gallery browser (prompt 08).

Run under ``QT_QPA_PLATFORM=offscreen`` via ``pytest-qt``, following the pattern in
``test_gui_duplicates.py``: build the shell, mount the view, drive its worker-backed loads via
``qtbot.waitSignal``, and assert on model/state (grid pixel behavior is explicitly out of
scope per the prompt — only the custom list model's row data is checked).
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, QSize, Qt

from photorganizer.core import dates, thumbnails
from photorganizer.core.gallery import GalleryNode
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.gallery import GalleryView
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from photorganizer.models import MediaKind


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


def _shell(qtbot) -> MainWindow:
    handler = QtLogHandler()
    window = MainWindow(handler)
    qtbot.addWidget(window.window)
    return window


def _store(tmp_path: Path) -> SettingsStore:
    return SettingsStore(tmp_path / "settings.json")


def _make_view(qtbot, tmp_path: Path) -> GalleryView:
    window = _shell(qtbot)
    view = GalleryView(window, _store(tmp_path))
    qtbot.addWidget(view.widget)
    return view


def _jpeg(path: Path, *, color: tuple[int, int, int] = (10, 20, 30)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (48, 48), color=color).save(path, "JPEG", quality=90)
    return path


def _seed_library(root: Path) -> None:
    """Multiple years/months, mixed image/RAW/video, plus loose (unorganized) files."""
    _jpeg(root / "2022" / "05" / "alpha.jpg", color=(200, 0, 0))
    _jpeg(root / "2022" / "05" / "beta.jpg", color=(0, 200, 0))
    _jpeg(root / "2023" / "01" / "gamma.jpg", color=(0, 0, 200))
    raw = root / "2023" / "01" / "delta.cr2"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_bytes(b"stub-raw-bytes")
    video = root / "2023" / "07" / "epsilon.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"stub-video-bytes")
    _jpeg(root / "loose.jpg", color=(128, 128, 128))


def _load(qtbot, view: GalleryView, root: Path) -> None:
    view.root_edit.setText(str(root))
    with qtbot.waitSignal(view.signals.tree_loaded, timeout=8000):
        view._on_load()
    # A successful load auto-selects "All photos" (see _on_tree_selection_changed), which
    # kicks off its own entries + thumbnail-decode worker cascade. Drain it here so no worker
    # is still in flight when this function returns — otherwise its queued completion signal
    # would land during whatever runs next (e.g. the next test), touching widgets that have
    # already been torn down.
    qtbot.wait(300)


def _select_node(qtbot, view: GalleryView, node: GalleryNode) -> None:
    with qtbot.waitSignal(view.signals.entries_loaded, timeout=8000):
        view._load_node(node)
    # Let the debounced thumbnail-load timer fire and its worker finish (see _load's comment
    # on why this matters beyond just this function's own assertions).
    with qtbot.waitSignal(view.signals.thumbnails_loaded, timeout=8000):
        pass
    qtbot.wait(50)


# --- Tree / navigation -------------------------------------------------------------------


def test_tree_counts_match_seeded_library(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)

    _load(qtbot, view, root)

    assert view._tree is not None
    assert view._tree.total_count == 6
    assert view._tree.unorganized_count == 1

    by_year = {y.year: y for y in view._tree.years}
    assert by_year[2022].count == 2
    assert by_year[2023].count == 3
    months_2023 = {m.month: m.count for m in by_year[2023].months}
    assert months_2023 == {1: 2, 7: 1}


def test_tree_widget_has_all_photos_years_and_unorganized_items(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)

    top_level_texts = [
        view.tree.topLevelItem(i).text(0) for i in range(view.tree.topLevelItemCount())
    ]
    assert any(t.startswith("All photos") for t in top_level_texts)
    assert any(t.startswith("2022") for t in top_level_texts)
    assert any(t.startswith("2023") for t in top_level_texts)
    assert any(t.startswith("Other folders") for t in top_level_texts)


def test_selecting_month_loads_only_that_months_files(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)

    _select_node(qtbot, view, GalleryNode.for_month(2022, 5))

    names = {view.model.entry_at(i).entry.path.name for i in range(view.model.rowCount())}
    assert names == {"alpha.jpg", "beta.jpg"}


def test_unorganized_node_captures_loose_files(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)

    _select_node(qtbot, view, GalleryNode.unorganized())

    names = {view.model.entry_at(i).entry.path.name for i in range(view.model.rowCount())}
    assert names == {"loose.jpg"}


def test_all_photos_node_includes_organized_and_unorganized(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)

    _select_node(qtbot, view, GalleryNode.all())

    assert view.model.rowCount() == 6


# --- Thumbnails: decode + cache reuse ------------------------------------------------------


def test_visible_thumbnails_decode_into_the_model(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)

    _select_node(qtbot, view, GalleryNode.for_month(2022, 5))

    assert view.model.rowCount() == 2
    qtbot.waitUntil(lambda: all(g.icon is not None for g in view.model.rows()), timeout=8000)
    for i in range(view.model.rowCount()):
        grid_entry = view.model.entry_at(i)
        assert grid_entry is not None
        assert grid_entry.icon is not None
        assert not grid_entry.icon.isNull()


def test_second_visit_to_same_month_does_not_redecode(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The GUI analog of "second visit to a month does zero decoding": a fresh _load_node
    call for the same month re-requests thumbnails.get_thumbnail (a new in-memory grid), but
    every one of those calls must hit the on-disk cache rather than invoke the (slow) decode
    path again."""
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)

    calls = {"n": 0}
    original_decode = thumbnails._decode

    def counting_decode(path, size):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        return original_decode(path, size)

    node = GalleryNode.for_month(2022, 5)
    _select_node(qtbot, view, node)
    monkeypatch.setattr(thumbnails, "_decode", counting_decode)
    after_first_visit = calls["n"]
    assert after_first_visit == 0  # patched only *after* the first (real) decode pass

    _select_node(qtbot, view, node)
    assert calls["n"] == 0  # second visit: every lookup was a cache hit, zero decodes


# --- Filters / sort -------------------------------------------------------------------------


def test_kind_filter_narrows_the_grid(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)
    _select_node(qtbot, view, GalleryNode.for_year(2023))
    assert view.model.rowCount() == 3

    view.kind_combo.setCurrentIndex(2)  # "RAW"

    assert view.model.rowCount() == 1
    assert view.model.entry_at(0).entry.kind is MediaKind.RAW


def test_filename_filter_narrows_the_grid(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)
    _select_node(qtbot, view, GalleryNode.for_year(2022))
    assert view.model.rowCount() == 2

    view.name_edit.setText("alpha")

    assert view.model.rowCount() == 1
    assert view.model.entry_at(0).entry.path.name == "alpha.jpg"


def test_sort_by_filename(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)
    _select_node(qtbot, view, GalleryNode.for_year(2022))

    view.sort_combo.setCurrentIndex(1)  # "Filename"

    names = [view.model.entry_at(i).entry.path.name for i in range(view.model.rowCount())]
    assert names == sorted(names)


# --- Preview overlay ----------------------------------------------------------------------


def test_double_click_opens_preview_and_esc_closes_it(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)
    _select_node(qtbot, view, GalleryNode.for_month(2022, 5))

    view._open_preview(0)
    assert view.stack.currentIndex() == 1
    assert view._preview_row == 0

    qtbot.keyClick(view.preview_widget, Qt.Key.Key_Escape)
    assert view.stack.currentIndex() == 0


def test_preview_arrow_keys_navigate_within_the_month(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)
    _select_node(qtbot, view, GalleryNode.for_year(2023))
    assert view.model.rowCount() == 3

    view._open_preview(0)
    assert view._preview_row == 0

    qtbot.keyClick(view.preview_widget, Qt.Key.Key_Right)
    assert view._preview_row == 1

    qtbot.keyClick(view.preview_widget, Qt.Key.Key_Right)
    assert view._preview_row == 2

    # Already at the last row: another Right must clamp, not overflow.
    qtbot.keyClick(view.preview_widget, Qt.Key.Key_Right)
    assert view._preview_row == 2

    qtbot.keyClick(view.preview_widget, Qt.Key.Key_Left)
    assert view._preview_row == 1


def test_preview_shows_video_player_button_only_for_video(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)
    _select_node(qtbot, view, GalleryNode.for_year(2023))

    # The window is never shown in this headless test, so `isVisible()` would always read
    # False regardless of state (it depends on the whole ancestor chain being shown);
    # `isHidden()` reflects this widget's own explicit visibility flag instead.
    for i in range(view.model.rowCount()):
        entry = view.model.entry_at(i).entry
        view._open_preview(i)
        if entry.kind is MediaKind.VIDEO:
            assert not view.preview_player_btn.isHidden()
        else:
            assert view.preview_player_btn.isHidden()


# --- Grid virtualization (model-level, no pixel assertions) --------------------------------


def test_visible_row_range_is_bounded_for_a_large_month(qtbot, tmp_path: Path) -> None:
    """A 2,000-photo month must never require one widget/decode per photo: the visible-range
    helper backing lazy decode must return a bounded window, not the whole list, once the
    grid is much larger than the viewport."""
    root = tmp_path / "library"
    for i in range(300):
        _jpeg(root / "2024" / "01" / f"img{i:04d}.jpg", color=(i % 255, 0, 0))
    view = _make_view(qtbot, tmp_path)
    # Force real layout/geometry (offscreen QPA still computes it for an exposed widget) so
    # indexAt()-based visible-range detection has something meaningful to measure.
    view.widget.resize(300, 300)
    view.widget.show()
    qtbot.waitExposed(view.widget)
    _load(qtbot, view, root)

    with qtbot.waitSignal(view.signals.entries_loaded, timeout=15000):
        view._load_node(GalleryNode.for_month(2024, 1))
    qtbot.wait(200)

    assert view.model.rowCount() == 300

    rng = view._visible_row_range()
    assert rng is not None
    first, last = rng
    # The window is small relative to the full grid — never "everything at once".
    assert (last - first + 1) < view.model.rowCount()


# --- Vanished library ------------------------------------------------------------------------


def test_load_missing_library_shows_friendly_message(qtbot, tmp_path: Path) -> None:
    view = _make_view(qtbot, tmp_path)
    missing = tmp_path / "does-not-exist"
    view.root_edit.setText(str(missing))

    with qtbot.waitSignal(view.signals.tree_loaded, timeout=8000):
        view._on_load()

    assert view._tree is None
    assert "not found" in view.status_label.text().lower()


def test_library_vanishing_after_load_is_handled_gracefully(qtbot, tmp_path: Path) -> None:
    import shutil

    root = tmp_path / "library"
    _seed_library(root)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)

    shutil.rmtree(root)

    with qtbot.waitSignal(view.signals.tree_loaded, timeout=8000):
        view._on_load()

    assert "not found" in view.status_label.text().lower()
    assert view.model.rowCount() == 0


# --- Selecting and deleting ---------------------------------------------------------------


def _two_drives(tmp_path: Path) -> tuple[Path, Path]:
    a, b = tmp_path / "a", tmp_path / "b"
    for i in range(4):
        _jpeg(a / "Chats" / "WhatsApp" / "2026" / f"wa{i}.jpg", color=(i * 40, 0, 0))
    _jpeg(a / "2026" / "01" / "family.jpg", color=(0, 90, 0))
    shutil.copytree(a, b)
    return a, b


def _open_chats(qtbot, tmp_path: Path) -> tuple[GalleryView, Path, Path]:
    a, b = _two_drives(tmp_path)
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, a)
    _select_node(qtbot, view, GalleryNode.for_folder("Chats/WhatsApp/2026"))
    view.other_edit.setText(str(b))
    return view, a, b


def _select_rows(view: GalleryView, *rows: int) -> None:
    for row in rows:
        view.list_view.selectionModel().select(
            view.model.index(row), QItemSelectionModel.SelectionFlag.Select
        )


def _delete(qtbot, view: GalleryView) -> None:
    with (
        qtbot.waitSignal(view.signals.tree_loaded, timeout=8000),
        qtbot.waitSignal(view.signals.delete_finished, timeout=8000),
    ):
        view.delete_btn.click()
    qtbot.wait(150)


def _chat_names(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "Chats").rglob("*.jpg"))


def test_selected_photos_are_deleted_from_both_drives_and_can_be_restored(
    qtbot, tmp_path: Path
) -> None:
    view, a, b = _open_chats(qtbot, tmp_path)
    asked: list[tuple[int, Path | None, str]] = []
    view.confirm_delete = lambda *args: asked.append(args) or True
    assert not view.delete_btn.isEnabled()
    _select_rows(view, 0, 2)
    assert view.selection_label.text().startswith("2 selected")

    _delete(qtbot, view)

    assert asked == [(2, b, "")]
    assert _chat_names(a) == _chat_names(b) == ["wa1.jpg", "wa3.jpg"]
    assert [g.entry.path.name for g in view.model.rows()] == ["wa1.jpg", "wa3.jpg"]
    assert view.selection_label.text() == "Deleted 2 file(s) here and 2 on the other drive."
    assert view._tree is not None
    assert view._tree.total_count == 3
    assert view.tree.currentItem().text(0) == "Chats/WhatsApp/2026 (2)"

    with qtbot.waitSignal(view.signals.delete_finished, timeout=8000):
        view.undo_btn.click()
    qtbot.wait(300)

    assert _chat_names(a) == _chat_names(b) == ["wa0.jpg", "wa1.jpg", "wa2.jpg", "wa3.jpg"]
    assert view.model.rowCount() == 4
    assert view.undo_btn.isHidden()


def test_answering_no_deletes_nothing(qtbot, tmp_path: Path) -> None:
    view, a, b = _open_chats(qtbot, tmp_path)
    view.confirm_delete = lambda *_args: False
    view.list_view.selectAll()

    view.delete_btn.click()
    qtbot.wait(100)

    assert view._delete_worker is None
    assert len(_chat_names(a)) == len(_chat_names(b)) == 4


def test_unplugged_other_drive_is_explained_and_only_this_one_changes(
    qtbot, tmp_path: Path
) -> None:
    view, a, b = _open_chats(qtbot, tmp_path)
    b.rename(tmp_path / "unplugged")
    asked: list[tuple[int, Path | None, str]] = []
    view.confirm_delete = lambda *args: asked.append(args) or True
    _select_rows(view, 1)

    _delete(qtbot, view)

    count, other, note = asked[0]
    assert (count, other) == (1, None)
    assert "isn't connected" in note
    assert "next Sync" in note
    assert _chat_names(a) == ["wa0.jpg", "wa2.jpg", "wa3.jpg"]
    assert len(_chat_names(tmp_path / "unplugged")) == 4


def test_turning_the_other_drive_off_leaves_it_alone(qtbot, tmp_path: Path) -> None:
    view, a, b = _open_chats(qtbot, tmp_path)
    view.confirm_delete = lambda *_args: True
    view.both_check.setChecked(False)
    _select_rows(view, 0)

    _delete(qtbot, view)

    assert len(_chat_names(a)) == 3
    assert len(_chat_names(b)) == 4


def test_space_in_the_preview_selects_and_the_choice_survives(qtbot, tmp_path: Path) -> None:
    view, _a, _b = _open_chats(qtbot, tmp_path)
    view._open_preview(0)
    qtbot.keyClick(view.preview_widget, Qt.Key.Key_Space)
    qtbot.keyClick(view.preview_widget, Qt.Key.Key_Right)
    assert not view.preview_select_btn.isChecked()
    qtbot.keyClick(view.preview_widget, Qt.Key.Key_Right)
    qtbot.keyClick(view.preview_widget, Qt.Key.Key_Space)
    assert view.preview_select_btn.isChecked()
    assert "2 selected" in view.preview_select_btn.text()
    qtbot.keyClick(view.preview_widget, Qt.Key.Key_Escape)

    assert [e.path.name for e in view.selected_entries()] == ["wa0.jpg", "wa2.jpg"]
    qtbot.wait(200)


def test_double_click_keeps_the_selection(qtbot, tmp_path: Path) -> None:
    view, _a, _b = _open_chats(qtbot, tmp_path)
    view.widget.resize(1000, 700)
    view.widget.show()
    qtbot.wait(100)
    _select_rows(view, 0, 1)
    where = view.list_view.visualRect(view.model.index(3)).center()
    port = view.list_view.viewport()

    qtbot.mouseClick(port, Qt.MouseButton.LeftButton, pos=where)
    assert [e.path.name for e in view.selected_entries()] == ["wa3.jpg"]
    view.list_view.clearSelection()
    _select_rows(view, 0, 1)
    qtbot.mousePress(port, Qt.MouseButton.LeftButton, pos=where)
    qtbot.mouseRelease(port, Qt.MouseButton.LeftButton, pos=where)
    qtbot.mouseDClick(port, Qt.MouseButton.LeftButton, pos=where)
    qtbot.wait(200)

    assert [e.path.name for e in view.selected_entries()] == ["wa0.jpg", "wa1.jpg"]


def test_the_other_drive_is_taken_from_sync(qtbot, tmp_path: Path) -> None:
    a, b = _two_drives(tmp_path)
    view = _make_view(qtbot, tmp_path)
    view._store.set(SettingsKey.LAST_SYNC_ROOT_A, str(a))
    view._store.set(SettingsKey.LAST_SYNC_ROOT_B, str(b))

    assert view._stored_other_root(str(a)) == str(b)
    assert view._stored_other_root(str(b)) == str(a)
    view._store.set(SettingsKey.GALLERY_OTHER_ROOT, str(tmp_path / "c"))
    assert view._stored_other_root(str(tmp_path / "c")) == ""


def test_emptied_folder_leaves_no_tree_entry_selected(qtbot, tmp_path: Path) -> None:
    view, a, _b = _open_chats(qtbot, tmp_path)
    view.confirm_delete = lambda *_args: True
    view.list_view.selectAll()

    _delete(qtbot, view)

    assert _chat_names(a) == []
    assert view.model.rowCount() == 0
    assert view.tree.currentItem() is None


def test_thumbnails_keep_their_proportions(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    (root / "2023" / "01").mkdir(parents=True)
    Image.new("RGB", (400, 200)).save(root / "2023" / "01" / "wide.jpg")
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)
    qtbot.waitUntil(lambda: view.model.rows()[0].icon is not None, timeout=8000)

    icon = view.model.rows()[0].icon
    size = icon.actualSize(QSize(160, 160))

    assert (size.width(), size.height()) == (160, 80)


def test_preview_never_shows_one_photo_under_the_name_of_another(qtbot, tmp_path: Path) -> None:
    view, a, _b = _open_chats(qtbot, tmp_path)
    (a / "Chats" / "WhatsApp" / "2026" / "wa9.mp4").write_bytes(b"stub-video")
    _select_node(qtbot, view, GalleryNode.for_folder("Chats/WhatsApp/2026"))
    view.sort_combo.setCurrentIndex(1)  # by name, so the video comes last
    view._open_preview(0)
    qtbot.waitUntil(lambda: not view.preview_image.pixmap().isNull(), timeout=8000)

    view._preview_next()

    assert view.preview_image.pixmap().isNull()
    assert view.preview_image.text() == "Loading…"
    qtbot.waitUntil(lambda: not view.preview_image.pixmap().isNull(), timeout=8000)
    view._open_preview(4)
    qtbot.waitUntil(lambda: view.preview_image.text().startswith("Video"), timeout=8000)


def test_selected_photos_are_marked(qtbot, tmp_path: Path) -> None:
    view, _a, _b = _open_chats(qtbot, tmp_path)
    view.widget.resize(1000, 700)
    view.widget.show()
    qtbot.wait(100)

    def corner(row: int) -> str:
        rect = view.list_view.visualRect(view.model.index(row))
        image = view.list_view.viewport().grab().toImage()
        return image.pixelColor(rect.left() + 2, rect.top() + 2).name()

    before = corner(0)
    _select_rows(view, 0)

    assert corner(0) == view.list_view.palette().highlight().color().name()
    assert corner(1) == before != corner(0)


def test_pictures_appear_one_by_one_and_those_in_the_middle_first(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "library"
    (root / "2023" / "01").mkdir(parents=True)
    for i in range(5):
        Image.new("RGB", (40, 40)).save(root / "2023" / "01" / f"{i}.jpg")
    view = _make_view(qtbot, tmp_path)
    go_on = threading.Event()
    order: list[str] = []
    real = thumbnails.get_thumbnail

    def slow(root: Path, path: Path, **options: object) -> object:
        order.append(path.name)
        if len(order) == 3:
            go_on.wait(8)
        return real(root, path, **options)

    monkeypatch.setattr(thumbnails, "get_thumbnail", slow)
    try:
        _load(qtbot, view, root)
        qtbot.waitUntil(
            lambda: sum(g.icon is not None for g in view.model.rows()) == 2, timeout=8000
        )
    finally:
        go_on.set()
    qtbot.waitUntil(lambda: all(g.icon is not None for g in view.model.rows()), timeout=8000)
    assert order[0] == view.model.rows()[2].entry.path.name


def test_scrolling_on_stops_loading_pictures_nobody_sees(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "library"
    (root / "2023" / "01").mkdir(parents=True)
    for i in range(40):
        (root / "2023" / "01" / f"{i:02d}.jpg").write_bytes(b"x")
    view = _make_view(qtbot, tmp_path)
    picture = tmp_path / "picture.jpg"
    Image.new("RGB", (9, 9)).save(picture)
    asked: list[str] = []

    def slow(_root: Path, path: Path, **_options: object) -> object:
        asked.append(path.name)
        time.sleep(0.02)
        return thumbnails.Thumbnail(picture, False)

    monkeypatch.setattr(thumbnails, "get_thumbnail", slow)
    monkeypatch.setattr(view, "_visible_row_range", lambda: (0, 29))
    _load(qtbot, view, root)
    qtbot.waitUntil(lambda: len(asked) >= 2, timeout=8000)
    monkeypatch.setattr(view, "_visible_row_range", lambda: (35, 39))

    view._load_visible_thumbnails()

    qtbot.waitUntil(lambda: view.model.rows()[35].icon is not None, timeout=8000)
    qtbot.waitUntil(lambda: not view._thumb_workers, timeout=8000)
    assert len(asked) < 25


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_full_size_view_shows_a_picture_of_a_video(qtbot, tmp_path: Path) -> None:
    root = tmp_path / "library"
    (root / "2023" / "01").mkdir(parents=True)
    video = root / "2023" / "01" / "clip.mp4"
    make = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:d=0.4", str(video)]
    if subprocess.run(make, check=False).returncode != 0:
        pytest.skip("this ffmpeg can't write videos")
    view = _make_view(qtbot, tmp_path)
    _load(qtbot, view, root)
    view._open_preview(0)
    qtbot.waitUntil(lambda: not view.preview_image.pixmap().isNull(), timeout=8000)
    assert not view.preview_player_btn.isHidden()
