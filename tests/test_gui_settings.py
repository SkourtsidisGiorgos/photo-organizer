"""Tests for the Settings view's organize-template controls (prompt 09).

Covers the "Done when" bullet that a template round-trips through Settings, and that the
Settings view shows a live-rendered example and rejects an invalid template without saving.
"""

from __future__ import annotations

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
