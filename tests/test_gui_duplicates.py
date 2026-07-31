"""Headless smoke tests for the Duplicates review section (prompt 06).

Run under ``QT_QPA_PLATFORM=offscreen`` via ``pytest-qt``, following the pattern in
``test_gui_clean_convert.py`` and ``test_gui_organize.py``: build the shell, mount the view,
drive its worker-backed actions via ``qtbot.waitSignal``, and assert on both widget state and
the filesystem (never trusting the UI alone for a destructive action).
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from photorganizer.core import dates, trash
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.clean import CleanView
from photorganizer.gui.views.duplicates import (
    _COL_KEEP,
    _COL_NAME,
    _COL_THUMB,
    DuplicatesReviewSection,
)
from photorganizer.gui.views.settings import SettingsStore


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


def _make_section(qtbot, tmp_path: Path) -> DuplicatesReviewSection:
    window = _shell(qtbot)
    section = DuplicatesReviewSection(window, _store(tmp_path))
    qtbot.addWidget(section.widget)
    return section


def _dup_pair(
    directory: Path,
    name_a: str,
    name_b: str,
    *,
    newer: str = "b",
    color: tuple[int, int, int] = (40, 90, 160),
) -> tuple[Path, Path]:
    """Two byte-identical (real, decodable) JPEGs with distinguishable mtimes.

    ``color`` must differ between unrelated pairs in the same test directory, otherwise two
    "different" pairs would themselves be byte-identical and collapse into one duplicate
    group instead of two.
    """
    directory.mkdir(parents=True, exist_ok=True)
    a = directory / name_a
    b = directory / name_b
    Image.new("RGB", (48, 48), color=color).save(a, "JPEG", quality=90)
    b.write_bytes(a.read_bytes())
    now = time.time()
    if newer == "b":
        os.utime(a, (now - 1000, now - 1000))
        os.utime(b, (now, now))
    else:
        os.utime(b, (now - 1000, now - 1000))
        os.utime(a, (now, now))
    return a, b


def _scan(qtbot, section: DuplicatesReviewSection, directory: Path) -> None:
    section.dir_edit.setText(str(directory))
    section.min_size_spin.setValue(0)  # test JPEGs are tiny; don't filter them out
    with qtbot.waitSignal(section.signals.thumbnails_loaded, timeout=8000):
        section._on_scan()
    QApplication.processEvents()


# --- Mounting -------------------------------------------------------------------------


def test_duplicates_tab_mounts_inside_clean_view(qtbot, tmp_path: Path) -> None:
    window = _shell(qtbot)
    view = CleanView(window, _store(tmp_path))
    qtbot.addWidget(view.widget)
    assert view.tabs.count() == 4
    assert isinstance(view.duplicates, DuplicatesReviewSection)
    assert view.tabs.widget(0) is view.duplicates.widget


# --- Scan / rendering ------------------------------------------------------------------


def test_scan_renders_group_list_and_thumbnails(qtbot, tmp_path: Path) -> None:
    src = tmp_path / "photos"
    a, b = _dup_pair(src, "first.jpg", "copy.jpg")

    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)

    assert section.group_list.count() == 1
    summary = section.group_list.item(0).text()
    assert "Group 1 of 1" in summary
    assert "2 copies" in summary
    assert "1 will be deleted" in summary

    assert section.table.rowCount() == 2
    names = {section.table.item(r, _COL_NAME).text() for r in range(2)}
    assert any("first.jpg" in n for n in names)
    assert any("copy.jpg" in n for n in names)

    # Thumbnails were decoded (real icons, not left null) for the visible group.
    for row in range(2):
        icon = section.table.item(row, _COL_THUMB).icon()
        assert not icon.isNull()

    # Scan never deletes anything.
    assert a.exists() and b.exists()


def test_scan_does_not_delete_anything(qtbot, tmp_path: Path) -> None:
    src = tmp_path / "photos"
    a, b = _dup_pair(src, "first.jpg", "copy.jpg")
    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)
    assert a.exists() and b.exists()


# --- Overriding the keeper -------------------------------------------------------------


def test_clicking_a_row_repicks_the_keeper_and_changes_the_plan(
    qtbot, tmp_path: Path
) -> None:
    src = tmp_path / "photos"
    _dup_pair(src, "first.jpg", "copy.jpg")
    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)

    group = section._review_groups[0]
    original_keeper = section._keeper_index[0]
    other_row = 1 - original_keeper

    files_before, _ = section._totals()
    to_delete_before = {m.path for m in section._selections[0].to_delete(group)}

    # Click on a non-checkbox column of the other row: it becomes the new keeper.
    section._on_cell_clicked(other_row, _COL_NAME)

    assert section._keeper_index[0] == other_row
    to_delete_after = {m.path for m in section._selections[0].to_delete(group)}
    files_after, _ = section._totals()

    assert files_after == files_before  # still exactly one file slated for deletion
    assert to_delete_after != to_delete_before  # but a different one


def test_unchecking_every_member_means_keep_all(qtbot, tmp_path: Path) -> None:
    src = tmp_path / "photos"
    _dup_pair(src, "first.jpg", "copy.jpg")
    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)

    # Uncheck the currently-kept member's checkbox.
    keeper_row = section._keeper_index[0]
    section._selections[0].kept.discard(keeper_row)
    section._refresh_current_list_item()

    assert section._selections[0].kept == set()
    assert section._totals() == (0, 0)
    assert "keep all" in section.group_list.item(0).text()


def test_checkbox_toggle_allows_keeping_more_than_one(qtbot, tmp_path: Path) -> None:
    src = tmp_path / "photos"
    _dup_pair(src, "first.jpg", "copy.jpg")
    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)

    keeper_row = section._keeper_index[0]
    other_row = 1 - keeper_row
    assert section._selections[0].kept == {keeper_row}

    # Check the other member's "Keep" checkbox too, without touching the row-click keeper.
    item = section.table.item(other_row, _COL_KEEP)
    item.setCheckState(Qt.CheckState.Checked)
    section._on_item_changed(item)

    assert section._selections[0].kept == {keeper_row, other_row}
    assert section._totals() == (0, 0)  # both members kept -> nothing to delete


def test_bulk_keep_newest_everywhere(qtbot, tmp_path: Path) -> None:
    src = tmp_path / "photos"
    _dup_pair(src, "first.jpg", "copy.jpg", newer="b")  # b (copy.jpg) is newer
    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)

    section._apply_bulk("newest")

    group = section._review_groups[0]
    kept_path = group.members[section._keeper_index[0]].path
    assert kept_path.name == "copy.jpg"


def test_bulk_keep_oldest_everywhere(qtbot, tmp_path: Path) -> None:
    src = tmp_path / "photos"
    _dup_pair(src, "first.jpg", "copy.jpg", newer="b")  # first.jpg is older
    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)

    section._apply_bulk("oldest")

    group = section._review_groups[0]
    kept_path = group.members[section._keeper_index[0]].path
    assert kept_path.name == "first.jpg"


# --- Keyboard-only review ---------------------------------------------------------------


def test_keyboard_arrow_keys_navigate_between_groups(qtbot, tmp_path: Path) -> None:
    src = tmp_path / "photos"
    _dup_pair(src / "g1", "first.jpg", "copy.jpg", color=(40, 90, 160))
    _dup_pair(src / "g2", "alpha.jpg", "beta.jpg", color=(200, 20, 20))
    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)

    assert section.group_list.count() == 2
    section.group_list.setCurrentRow(0)
    QApplication.processEvents()
    first_group_names = {section.table.item(r, _COL_NAME).text() for r in range(2)}

    qtbot.keyClick(section.group_list, Qt.Key.Key_Down)
    QApplication.processEvents()

    assert section.group_list.currentRow() == 1
    second_group_names = {section.table.item(r, _COL_NAME).text() for r in range(2)}
    assert first_group_names != second_group_names


def test_space_key_picks_focused_row_as_keeper(qtbot, tmp_path: Path) -> None:
    src = tmp_path / "photos"
    _dup_pair(src, "first.jpg", "copy.jpg")
    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)

    original_keeper = section._keeper_index[0]
    other_row = 1 - original_keeper
    section.table.setCurrentCell(other_row, _COL_NAME)

    qtbot.keyClick(section.table, Qt.Key.Key_Space)
    QApplication.processEvents()

    assert section._keeper_index[0] == other_row


# --- Delete through trash + undo ---------------------------------------------------------


def test_delete_trashes_exactly_the_non_keepers_and_undo_restores(
    qtbot, tmp_path: Path
) -> None:
    src = tmp_path / "photos"
    a, b = _dup_pair(src, "first.jpg", "copy.jpg")
    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)

    group = section._review_groups[0]
    keeper_path = group.members[section._keeper_index[0]].path
    non_keeper_path = a if keeper_path == b else b

    section.confirm_delete = lambda _files, _bytes: True
    with qtbot.waitSignal(section.signals.delete_finished, timeout=5000):
        section._on_delete()
    QApplication.processEvents()

    assert keeper_path.exists()
    assert not non_keeper_path.exists()

    # End-to-end through the real trash manifest: exactly one operation, one trashed file.
    operations = trash.list_operations(src)
    assert len(operations) == 1
    assert operations[0].file_count == 1

    # The window is never shown in this headless test, so `isVisible()` would always read
    # False regardless of state (it depends on the whole ancestor chain being shown);
    # `isHidden()` reflects this widget's own explicit visibility flag instead.
    assert not section.undo_btn.isHidden()
    with qtbot.waitSignal(section.signals.delete_finished, timeout=5000):
        section._on_undo()
    QApplication.processEvents()

    assert keeper_path.exists()
    assert non_keeper_path.exists()
    assert section.undo_btn.isHidden()


def test_delete_aborts_when_not_confirmed(qtbot, tmp_path: Path) -> None:
    src = tmp_path / "photos"
    a, b = _dup_pair(src, "first.jpg", "copy.jpg")
    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)

    section.confirm_delete = lambda _files, _bytes: False
    section._on_delete()
    QApplication.processEvents()

    assert a.exists() and b.exists()


def test_keep_all_group_is_not_deleted(qtbot, tmp_path: Path) -> None:
    src = tmp_path / "photos"
    a, b = _dup_pair(src, "first.jpg", "copy.jpg")
    section = _make_section(qtbot, tmp_path)
    _scan(qtbot, section, src)

    keeper_row = section._keeper_index[0]
    section._selections[0].kept.discard(keeper_row)  # "keep all" edge case
    section._update_totals()

    assert not section.delete_btn.isEnabled()
    section._on_delete()  # nothing selected: must be a no-op, not an empty trash operation
    QApplication.processEvents()

    assert a.exists() and b.exists()
    assert trash.list_operations(src) == []
