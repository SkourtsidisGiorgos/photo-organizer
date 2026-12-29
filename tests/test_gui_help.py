"""The Help page. The manual names buttons and pages, so they have to exist."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PySide6.QtWidgets import QAbstractButton, QGroupBox, QTabWidget

from photorganizer.gui.app import _SECTIONS, MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.help import MANUAL, HelpView
from photorganizer.gui.views.settings import SettingsStore, SettingsView
from test_gui_look import _VIEWS


@pytest.fixture
def shell(qtbot) -> MainWindow:
    shell = MainWindow(QtLogHandler())
    qtbot.addWidget(shell.window)
    return shell


def _names_in(shell: MainWindow) -> set[str]:
    names = set(_SECTIONS)
    for button in shell.window.findChildren(QAbstractButton):
        names.add(button.text())
    for box in shell.window.findChildren(QGroupBox):
        names.add(box.title())
    for tabs in shell.window.findChildren(QTabWidget):
        names.update(tabs.tabText(i).split(" (")[0] for i in range(tabs.count()))
    return names


def test_every_button_in_the_manual_exists(shell: MainWindow, tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "settings.json")
    views = {name: build(shell, store) for name, build in _VIEWS.items()}
    for name, view in views.items():
        shell.replace_view(name, view.widget)
    named = set(re.findall(r"\*\*(.+?)\*\*", MANUAL.read_text(encoding="utf-8")))
    assert len(named) > 30
    # "both" is stressed, not named. Restore is in each row of the trash, and there is none here.
    missing = named - _names_in(shell) - {"both", "Restore"}
    assert missing == set()
    assert isinstance(views["Settings"], SettingsView)
    # The manual quotes these.
    source = "".join(p.read_text(encoding="utf-8") for p in (MANUAL.parents[2]).rglob("*.py"))
    for quote in (
        "Backup finished. Both drives have all your photos.",
        "Do NOT format the source",
        "Everything on the source is in the library",
        "You can unplug",
        "No phone found",
        "is connected, but not open",
        "are not on the other drive",
        "is in use by",
        "Left alone, because only you can decide",
        "Not a photo or video",
    ):
        assert quote in source, quote


def test_every_page_is_explained() -> None:
    last = MANUAL.read_text(encoding="utf-8").rpartition("\n## ")[2]
    assert re.findall(r"^- \*\*(\w+)\*\*:", last, re.MULTILINE) == list(_SECTIONS)


def test_a_topic_is_shown_at_the_top(qtbot, shell: MainWindow, tmp_path: Path) -> None:
    view = HelpView(shell, SettingsStore(tmp_path / "settings.json"))
    shell.replace_view("Help", view.widget)
    shell.window.show()
    shell.goto("Help")
    headings = re.findall(r"^## (.+)$", MANUAL.read_text(encoding="utf-8"), re.MULTILINE)
    assert [view.topics.item(i).text() for i in range(view.topics.count())] == headings

    row = headings.index("My phone is full")
    view.topics.setCurrentRow(row)
    first = view.text.cursorForPosition(view.text.viewport().rect().topLeft())
    assert abs(view.text.cursorRect().top()) < 40
    assert "My phone is full" in {first.block().text(), first.block().next().text()}
    view.topics.setCurrentRow(1)  # and back up
    assert abs(view.text.cursorRect().top()) < 40
