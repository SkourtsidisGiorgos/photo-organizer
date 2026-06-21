"""Headless smoke tests for the Organize view (prompt 09).

Runs under ``QT_QPA_PLATFORM=offscreen`` via ``pytest-qt``. Proves the view wires the
core ``Organizer`` to widgets correctly: Preview fills the table with YEAR/MM destinations
without writing, and a dry-run Organize completes without touching disk. Date resolution is
pinned to EXIF/filesystem only (no exiftool) for determinism, mirroring ``test_organizer``.
"""

from __future__ import annotations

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


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


def _jpeg(path: Path, *, dt: datetime) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (16, 16), color=(10, 20, 30))
    stamp = dt.strftime("%Y:%m:%d %H:%M:%S").encode()
    exif = {
        "0th": {},
        "Exif": {piexif.ExifIFD.DateTimeOriginal: stamp},
        "GPS": {},
        "1st": {},
        "thumbnail": None,
    }
    img.save(path, "JPEG", exif=piexif.dump(exif))
    return path


def _make_view(qtbot) -> OrganizeView:
    handler = QtLogHandler()
    window = MainWindow(handler)
    qtbot.addWidget(window.window)
    view = OrganizeView(window)
    qtbot.addWidget(view.widget)
    return view


def test_preview_populates_table(qtbot, tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9, 10, 0, 0))
    _jpeg(src / "b.jpg", dt=datetime(2023, 12, 1, 8, 0, 0))

    view = _make_view(qtbot)
    view.source_edit.setText(str(src))
    view.dest_edit.setText(str(dst))

    with qtbot.waitSignal(view.signals.job_finished, timeout=4000):
        view._on_preview()

    QApplication.processEvents()

    assert view.table.rowCount() == 2
    destinations = {view.table.item(r, 1).text() for r in range(view.table.rowCount())}
    assert "2021/07/a.jpg" in destinations
    assert "2023/12/b.jpg" in destinations
    # Preview must not write anything.
    assert not dst.exists() or not any(dst.rglob("*.jpg"))


def test_dry_run_organize_writes_nothing(qtbot, tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9, 10, 0, 0))

    view = _make_view(qtbot)
    view.source_edit.setText(str(src))
    view.dest_edit.setText(str(dst))
    view.dry_run_check.setChecked(True)

    with qtbot.waitSignal(view.signals.job_finished, timeout=4000):
        view._on_organize()

    QApplication.processEvents()

    assert "Processed 1" in view.summary_label.text()
    assert (src / "a.jpg").exists()
    assert not dst.exists() or not any(dst.rglob("*.jpg"))
