"""Headless smoke tests for the Dashboard view (prompt 07).

Run under ``QT_QPA_PLATFORM=offscreen`` via ``pytest-qt``, following the pattern in
``test_gui_organize.py``/``test_gui_duplicates.py``: build the shell, mount the view, drive
Refresh/Update-index/Verify via ``qtbot.waitSignal``, and assert on both widget state and the
underlying :class:`~photorganizer.core.stats.LibraryReport`.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from photorganizer.core import dates
from photorganizer.core import index as index_module
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.dashboard import DashboardView, _bar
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


def _make_view(qtbot, tmp_path: Path) -> DashboardView:
    window = _shell(qtbot)
    view = DashboardView(window, _store(tmp_path))
    qtbot.addWidget(view.widget)
    return view


def _jpeg(make_jpeg: callable, path: Path, *, dt: datetime | None) -> Path:
    return make_jpeg(path, dt=dt, color=(11, 22, 33))


def test_backup_is_the_first_section_and_dashboard_the_second(qtbot, tmp_path: Path) -> None:
    window = _shell(qtbot)
    assert window.nav.item(0).text().endswith("Backup")
    assert window.nav.item(1).text().endswith("Dashboard")
    assert window.stack.currentIndex() == 0


def test_bar_helper_scales_proportionally() -> None:
    assert _bar(0, 10) == ""
    assert _bar(5, 10) == _bar(5, 10)  # deterministic
    assert len(_bar(10, 10)) > len(_bar(1, 10))
    assert _bar(1, 10) != ""  # even a small nonzero count draws at least one block


def test_refresh_with_no_index_uses_live_scan(qtbot, make_jpeg: callable, tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    _jpeg(make_jpeg, lib / "2021" / "07" / "a.jpg", dt=datetime(2021, 7, 9))

    view = _make_view(qtbot, tmp_path)
    view.root_edit.setText(str(lib))

    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_refresh()
    QApplication.processEvents()

    assert view._report is not None
    assert view._report.source == "scan"
    assert "live scan" in view.source_label.text()
    assert view._tile_values["files"].text() == "1"
    assert view.year_table.rowCount() == 1
    assert view.year_table.item(0, 0).text() == "2021"
    assert view.export_btn.isEnabled()


def test_refresh_with_index_reports_index_source_and_health_flags(
    qtbot, make_jpeg: callable, tmp_path: Path
) -> None:
    lib = tmp_path / "lib"
    _jpeg(make_jpeg, lib / "2020" / "05" / "correct.jpg", dt=datetime(2020, 5, 1))
    _jpeg(make_jpeg, lib / "2020" / "05" / "misplaced.jpg", dt=datetime(2019, 3, 1))
    index_module.update(lib)

    view = _make_view(qtbot, tmp_path)
    view.root_edit.setText(str(lib))

    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_refresh()
    QApplication.processEvents()

    assert view._report is not None
    assert view._report.source == "index"
    assert "content index" in view.source_label.text()

    # Health section should list the misplaced-file finding with an "Open Organize" action.
    assert view.health_layout.count() >= 1
    texts = []
    for i in range(view.health_layout.count()):
        item = view.health_layout.itemAt(i)
        w = item.widget()
        if w is None:
            continue
        labels = w.findChildren(type(view.source_label))
        texts.extend(lbl.text() for lbl in labels)
    assert any("not in their YEAR/MM folder" in t for t in texts)


def test_health_action_button_navigates_to_organize(
    qtbot, make_jpeg: callable, tmp_path: Path
) -> None:
    lib = tmp_path / "lib"
    _jpeg(make_jpeg, lib / "2020" / "05" / "misplaced.jpg", dt=datetime(2019, 3, 1))
    index_module.update(lib)

    view = _make_view(qtbot, tmp_path)
    view.root_edit.setText(str(lib))

    navigated: list[bool] = []
    view.open_organize = lambda: navigated.append(True)

    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_refresh()
    QApplication.processEvents()

    # Find and click the "Open Organize" button.
    clicked = False
    for i in range(view.health_layout.count()):
        item = view.health_layout.itemAt(i)
        w = item.widget()
        if w is None:
            continue
        for btn in w.findChildren(type(view.export_btn)):
            if btn.text() == "Open Organize":
                btn.click()
                clicked = True
    assert clicked
    assert navigated == [True]


def test_update_index_then_refresh_reports_index_backed(
    qtbot, make_jpeg: callable, tmp_path: Path
) -> None:
    lib = tmp_path / "lib"
    _jpeg(make_jpeg, lib / "2022" / "01" / "a.jpg", dt=datetime(2022, 1, 1))

    view = _make_view(qtbot, tmp_path)
    view.root_edit.setText(str(lib))

    # Before: no index -> live scan.
    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_refresh()
    QApplication.processEvents()
    assert view._report is not None
    assert view._report.source == "scan"

    # Build the index; the Dashboard's own follow-up refresh should now report "index".
    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_update_index()
    QApplication.processEvents()

    assert view._report is not None
    assert view._report.source == "index"
    assert index_module.index_exists(lib)


def test_export_writes_markdown_and_json(
    qtbot, make_jpeg: callable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "lib"
    _jpeg(make_jpeg, lib / "2022" / "01" / "a.jpg", dt=datetime(2022, 1, 1))

    view = _make_view(qtbot, tmp_path)
    view.root_edit.setText(str(lib))

    with qtbot.waitSignal(view.signals.job_finished, timeout=5000):
        view._on_refresh()
    QApplication.processEvents()

    out_base = tmp_path / "exported" / "my-report.md"
    monkeypatch.setattr(
        "PySide6.QtWidgets.QFileDialog.getSaveFileName",
        lambda *a, **k: (str(out_base), "Markdown (*.md)"),
    )
    view._on_export()

    assert out_base.exists()
    assert out_base.with_suffix(".json").exists()
