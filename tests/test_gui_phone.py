"""The "Import from phone" button and its page."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import Qt

from phone_helpers import FakePhone
from photorganizer.core import dates, disks, phone, sync
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.import_ import ImportView
from photorganizer.gui.views.phone_import import PhoneImportPage
from photorganizer.gui.views.phone_space import PhoneSpacePage
from photorganizer.gui.views.settings import SettingsKey, SettingsStore
from test_sync import corrupt_in_place


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePhone:
    return FakePhone(tmp_path / "phone", monkeypatch)


@pytest.fixture
def view(qtbot, tmp_path: Path) -> ImportView:
    window = MainWindow(QtLogHandler())
    qtbot.addWidget(window.window)
    view = ImportView(window, SettingsStore(tmp_path / "settings.json"))
    qtbot.addWidget(view.widget)
    (tmp_path / "library").mkdir()
    view.library_edit.setText(str(tmp_path / "library"))
    view.phone_btn.click()
    return view


def _click(qtbot, page: PhoneImportPage, button: str) -> None:
    with qtbot.waitSignal(page.signals.job_finished, timeout=15000):
        getattr(page, button).click()


def test_the_button_opens_the_page_with_the_same_library(view: ImportView, tmp_path: Path) -> None:
    assert view.pages.currentWidget() is view.phone_page.widget
    assert view.phone_page.library_edit.text() == str(tmp_path / "library")
    view.phone_page.back_btn.click()
    assert view.pages.currentIndex() == 0


def test_find_tick_and_import(qtbot, view: ImportView, fake: FakePhone, tmp_path: Path) -> None:
    fake.put("DCIM/Camera/IMG_20260214_120000.jpg")
    fake.put("DCIM/Camera/IMG_20260215_120000.jpg")
    fake.put("Pictures/Viber/IMG-a-V.jpg")
    page = view.phone_page
    assert not page.import_btn.isEnabled()

    _click(qtbot, page, "find_btn")

    assert [page.table.item(r, 0).text() for r in range(2)] == ["Camera", "Viber"]
    assert page.table.item(1, 4).text() == "Chats/Viber/YEAR"
    assert page.chosen_groups() == ["camera"]  # chats are only imported when asked for
    assert page.import_btn.text().startswith("Import 2 file(s)")
    page.table.item(1, 0).setCheckState(Qt.CheckState.Checked)
    assert page.import_btn.text().startswith("Import 3 file(s)")
    page.table.item(1, 0).setCheckState(Qt.CheckState.Unchecked)

    _click(qtbot, page, "import_btn")

    assert page.status_label.text().startswith("Imported 2 file(s).")
    assert len(list((tmp_path / "library" / "2026" / "02").iterdir())) == 2
    assert not (tmp_path / "library" / "Chats").exists()
    assert not page.import_btn.isEnabled()

    _click(qtbot, page, "find_btn")
    assert page.table.item(0, 3).text() == "2"
    assert page.chosen_groups() == []


def test_problems_are_explained_on_the_page(qtbot, view: ImportView, fake: FakePhone) -> None:
    page = view.phone_page
    fake.set("unplugged")
    _click(qtbot, page, "find_btn")
    assert page.status_label.text().startswith("No phone found")

    fake.clear("unplugged")
    fake.set("locked")
    _click(qtbot, page, "find_btn")
    assert "Unlock it" in page.status_label.text()
    assert page.find_btn.isEnabled()

    page.library_edit.setText("/nowhere/photos")
    page.find_btn.click()
    assert "Is the drive connected?" in page.status_label.text()


def test_failed_files_are_listed(qtbot, view: ImportView, fake: FakePhone) -> None:
    fake.put("DCIM/Camera/cut.jpg", b"0123456789")
    fake.put("DCIM/Camera/fine.jpg")
    fake.set("cutting")
    page = view.phone_page
    _click(qtbot, page, "find_btn")
    _click(qtbot, page, "import_btn")

    assert "1 failed" in page.status_label.text()
    assert page.failed_table.rowCount() == 1
    assert page.failed_table.item(0, 0).text().endswith("cut.jpg")


def test_another_library_needs_a_new_look(qtbot, view: ImportView, fake: FakePhone) -> None:
    fake.put("DCIM/Camera/a.jpg")
    page = view.phone_page
    _click(qtbot, page, "find_btn")
    assert page.import_btn.isEnabled()
    page.library_edit.setText("/somewhere/else")
    assert not page.import_btn.isEnabled()
    assert page.table.rowCount() == 0


# --- Free up phone space --------------------------------------------------------------------


@pytest.fixture
def space(
    qtbot, view: ImportView, fake: FakePhone, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> PhoneSpacePage:
    """The page, with one photo that is on both drives and one that isn't imported."""
    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: False)
    library, other = tmp_path / "library", tmp_path / "other"
    other.mkdir()
    fake.put("DCIM/Camera/a.jpg")
    phone.import_from_phone(phone.scan_phone(phone.find_phones()[0], library), ["camera"])
    sync.execute(sync.plan(sync.compare(library, other)))
    fake.put("DCIM/Camera/new.jpg")
    store = view.phone_page._store
    store.set(SettingsKey.LAST_SYNC_ROOT_A, str(library))
    store.set(SettingsKey.LAST_SYNC_ROOT_B, str(other))
    view.phone_page.space_btn.click()
    page = view.space_page
    page.keep_combo.setCurrentIndex(page.keep_combo.findData(0))
    return page


def test_free_space_page_fills_in_the_other_drive(
    view: ImportView, space: PhoneSpacePage, tmp_path: Path
) -> None:
    assert view.pages.currentWidget() is space.widget
    assert space.library_edit.text() == str(tmp_path / "library")
    assert space.other_edit.text() == str(tmp_path / "other")
    space.back_btn.click()
    assert view.pages.currentWidget() is view.phone_page.widget


def test_nothing_is_deleted_without_a_tick_and_a_yes(
    qtbot, space: PhoneSpacePage, fake: FakePhone
) -> None:
    asked: list[tuple[int, str, str]] = []

    def no(*question: object) -> bool:
        asked.append(question)
        return False

    space.confirm_delete = no
    _click(qtbot, space, "find_btn")
    assert space.chosen_groups() == []
    assert not space.delete_btn.isEnabled()
    assert "1 file(s) stay: not imported yet" in space.status_label.text()

    space.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
    assert space.delete_btn.text().startswith("Delete 1 file(s)")
    space.delete_btn.click()

    assert [question[0] for question in asked] == [1]
    assert fake.calls("remove") == []
    space.confirm_delete = lambda *_question: True
    _click(qtbot, space, "delete_btn")
    assert space.status_label.text().startswith("Deleted 1 file(s) from the phone")
    assert [p.rpartition("/")[2] for p in fake.snapshot()] == ["new.jpg"]
    assert not space.delete_btn.isEnabled()


def test_changing_a_choice_starts_over(qtbot, space: PhoneSpacePage, tmp_path: Path) -> None:
    changes = (
        lambda: space.other_edit.setText(str(tmp_path)),
        lambda: space.keep_combo.setCurrentIndex(0),
        lambda: space.library_edit.setText(str(tmp_path)),
    )
    for change in changes:
        space.library_edit.setText(str(tmp_path / "library"))
        space.other_edit.setText(str(tmp_path / "other"))
        space.keep_combo.setCurrentIndex(space.keep_combo.findData(0))
        _click(qtbot, space, "find_btn")
        space.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
        assert space.delete_btn.isEnabled()
        change()
        assert not space.delete_btn.isEnabled()
        assert space.table.rowCount() == 0


def test_kept_files_and_problems_are_shown(
    qtbot, space: PhoneSpacePage, fake: FakePhone, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    space.confirm_delete = lambda *_question: True
    _click(qtbot, space, "find_btn")
    corrupt_in_place(next((tmp_path / "other").rglob("a.jpg")))
    space.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
    _click(qtbot, space, "delete_btn")
    assert "1 file(s) were kept" in space.status_label.text()
    assert "damaged" in space.kept_table.item(0, 1).text()

    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: True)
    _click(qtbot, space, "find_btn")
    assert "same disk" in space.status_label.text()
    space.other_edit.setText("/nowhere/photos")
    space.find_btn.click()
    assert "Is the drive connected?" in space.status_label.text()
