"""The "Import from phone" button and its page."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import Qt

from phone_helpers import FakePhone
from photorganizer.core import dates
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.import_ import ImportView
from photorganizer.gui.views.phone_import import PhoneImportPage
from photorganizer.gui.views.settings import SettingsStore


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
