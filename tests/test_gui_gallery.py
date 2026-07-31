"""Headless smoke tests for the Gallery browser (prompt 08).

Run under ``QT_QPA_PLATFORM=offscreen`` via ``pytest-qt``, following the pattern in
``test_gui_duplicates.py``: build the shell, mount the view, drive its worker-backed loads via
``qtbot.waitSignal``, and assert on model/state (grid pixel behavior is explicitly out of
scope per the prompt — only the custom list model's row data is checked).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import Qt

from photorganizer.core import dates, thumbnails
from photorganizer.core.gallery import GalleryNode
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.gallery import GalleryView
from photorganizer.gui.views.settings import SettingsStore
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


def test_tree_widget_has_all_photos_years_and_unorganized_items(
    qtbot, tmp_path: Path
) -> None:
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
    assert any(t.startswith("Unorganized") for t in top_level_texts)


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
