"""GUI tests for prompt 09's Organize-view additions: low-confidence flag/filter and the
companion-count column. ``tests/test_gui_organize.py`` is left untouched.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import piexif
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from photorganizer.core import dates
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.organize import OrganizeView
from photorganizer.gui.views.settings import SettingsStore


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


def _jpeg(path: Path, *, dt: datetime | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (16, 16), color=(10, 20, 30))
    if dt is not None:
        stamp = dt.strftime("%Y:%m:%d %H:%M:%S").encode()
        exif = {
            "0th": {},
            "Exif": {piexif.ExifIFD.DateTimeOriginal: stamp},
            "GPS": {},
            "1st": {},
            "thumbnail": None,
        }
        img.save(path, "JPEG", exif=piexif.dump(exif))
    else:
        img.save(path, "JPEG")
    return path


def _make_view(qtbot, tmp_path: Path) -> OrganizeView:
    handler = QtLogHandler()
    window = MainWindow(handler)
    qtbot.addWidget(window.window)
    store = SettingsStore(tmp_path / "settings.json")
    view = OrganizeView(window, store)
    qtbot.addWidget(view.widget)
    return view


def _column_index(view: OrganizeView, header: str) -> int:
    for col in range(view.table.columnCount()):
        item = view.table.horizontalHeaderItem(col)
        if item is not None and item.text() == header:
            return col
    raise AssertionError(f"no {header!r} column")


def test_low_confidence_row_flagged_and_filterable(qtbot, tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "dated.jpg", dt=datetime(2021, 7, 9, 10, 0, 0))
    no_exif = _jpeg(src / "no_exif.jpg")
    os.utime(no_exif, (datetime(2019, 1, 1).timestamp(),) * 2)

    view = _make_view(qtbot, tmp_path)
    view.source_edit.setText(str(src))
    view.dest_edit.setText(str(dst))

    with qtbot.waitSignal(view.signals.job_finished, timeout=4000):
        view._on_preview()
    QApplication.processEvents()

    assert view.table.rowCount() == 2
    date_source_col = _column_index(view, "Date source")
    texts = {
        view.table.item(r, 0).text(): view.table.item(r, date_source_col).text()
        for r in range(2)
    }
    assert "low confidence" in texts["no_exif.jpg"]
    assert "low confidence" not in texts["dated.jpg"]

    view.low_confidence_only_check.setChecked(True)
    QApplication.processEvents()

    rows_by_name = {view.table.item(r, 0).text(): r for r in range(view.table.rowCount())}
    assert view.table.isRowHidden(rows_by_name["dated.jpg"])
    assert not view.table.isRowHidden(rows_by_name["no_exif.jpg"])


def test_companion_group_shows_count_in_preview(qtbot, tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    dng = src / "IMG_1.dng"
    dng.parent.mkdir(parents=True, exist_ok=True)
    dng.write_bytes(b"stub-raw-bytes")
    os.utime(dng, (datetime(2022, 3, 10).timestamp(),) * 2)
    _jpeg(src / "IMG_1.jpg")

    view = _make_view(qtbot, tmp_path)
    view.source_edit.setText(str(src))
    view.dest_edit.setText(str(dst))

    with qtbot.waitSignal(view.signals.job_finished, timeout=4000):
        view._on_preview()
    QApplication.processEvents()

    companions_col = _column_index(view, "Companions")
    values = {
        view.table.item(r, 0).text(): view.table.item(r, companions_col).text()
        for r in range(2)
    }
    assert values["IMG_1.dng"] == "+ 1 companion(s)"
    assert values["IMG_1.jpg"] == ""
