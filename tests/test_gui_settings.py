"""Tests for the Settings view's organize-template controls (prompt 09).

Covers the "Done when" bullet that a template round-trips through Settings, and that the
Settings view shows a live-rendered example and rejects an invalid template without saving.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from photorganizer.core import templates
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.settings import SettingsKey, SettingsStore, SettingsView


def test_template_and_pair_companions_round_trip_through_store(tmp_path) -> None:
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    assert store.get_str(SettingsKey.ORGANIZE_TEMPLATE) == templates.DEFAULT_TEMPLATE
    assert store.get_bool(SettingsKey.PAIR_COMPANIONS) is True

    store.set(SettingsKey.ORGANIZE_TEMPLATE, "{year}/{month_name}")
    store.set(SettingsKey.PAIR_COMPANIONS, False)

    reloaded = SettingsStore(path)
    assert reloaded.get_str(SettingsKey.ORGANIZE_TEMPLATE) == "{year}/{month_name}"
    assert reloaded.get_bool(SettingsKey.PAIR_COMPANIONS) is False


def _make_view(qtbot, tmp_path) -> tuple[SettingsView, SettingsStore]:
    handler = QtLogHandler()
    window = MainWindow(handler)
    qtbot.addWidget(window.window)
    store = SettingsStore(tmp_path / "settings.json")
    view = SettingsView(window, store)
    qtbot.addWidget(view.widget)
    return view, store


def test_settings_view_shows_live_template_example(qtbot, tmp_path) -> None:
    view, _store = _make_view(qtbot, tmp_path)

    view.template_edit.setText("{year}/{month_name}")
    QApplication.processEvents()

    assert "July" in view.template_example_label.text()


def test_settings_view_saves_template_and_pair_companions(qtbot, tmp_path) -> None:
    view, _store = _make_view(qtbot, tmp_path)

    view.template_edit.setText("{year}/{month_name}")
    view.pair_companions_check.setChecked(False)
    view._on_save()

    reloaded = SettingsStore(tmp_path / "settings.json")
    assert reloaded.get_str(SettingsKey.ORGANIZE_TEMPLATE) == "{year}/{month_name}"
    assert reloaded.get_bool(SettingsKey.PAIR_COMPANIONS) is False


def test_settings_view_rejects_invalid_template_without_saving(qtbot, tmp_path) -> None:
    view, _store = _make_view(qtbot, tmp_path)

    view.template_edit.setText("{bogus}")
    view._on_save()

    assert "invalid" in view.status_label.text().lower()
    reloaded = SettingsStore(tmp_path / "settings.json")
    assert reloaded.get_str(SettingsKey.ORGANIZE_TEMPLATE) == templates.DEFAULT_TEMPLATE


def test_two_windows_keep_each_others_settings(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    one, two = SettingsStore(path), SettingsStore(path)
    one.set(SettingsKey.LAST_SYNC_ROOT_A, "/a")
    two.set(SettingsKey.LAST_SYNC_ROOT_B, "/b")
    assert two.get_str(SettingsKey.LAST_SYNC_ROOT_A) == "/a"
    now = SettingsStore(path)
    assert now.get_str(SettingsKey.LAST_SYNC_ROOT_A) == "/a"
    assert now.get_str(SettingsKey.LAST_SYNC_ROOT_B) == "/b"


def test_settings_survive_a_crash_while_saving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    store.set(SettingsKey.LAST_SYNC_ROOT_A, "/a")

    def full(_fd: int) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    store.set(SettingsKey.LAST_SYNC_ROOT_B, "/b")
    assert json.loads(path.read_text())[SettingsKey.LAST_SYNC_ROOT_A] == "/a"
    assert store.get_str(SettingsKey.LAST_SYNC_ROOT_B) == "/b"
    assert [p.name for p in tmp_path.iterdir()] == ["settings.json"]

    monkeypatch.undo()  # there is space again: what couldn't be saved is saved now
    store.set(SettingsKey.THEME, "Dark")
    assert SettingsStore(path).get_str(SettingsKey.LAST_SYNC_ROOT_B) == "/b"


def test_settings_that_are_a_link_stay_one(tmp_path: Path) -> None:
    real, link = tmp_path / "dotfiles.json", tmp_path / "settings.json"
    real.write_text("{}")
    link.symlink_to(real)
    SettingsStore(link).set(SettingsKey.THEME, "Dark")
    assert link.is_symlink()
    assert json.loads(real.read_text())[SettingsKey.THEME] == "Dark"
