"""CLI smoke + behavior tests (prompt 07)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import piexif
import pytest
from PIL import Image
from typer.testing import CliRunner

from photorganizer.cli.main import app
from photorganizer.core import dates

runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


def _jpeg(path: Path, *, dt: datetime, blob: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = dt.strftime("%Y:%m:%d %H:%M:%S").encode()
    exif = {
        "0th": {},
        "Exif": {piexif.ExifIFD.DateTimeOriginal: stamp},
        "GPS": {},
        "1st": {},
        "thumbnail": None,
    }
    Image.new("RGB", (16, 16)).save(path, "JPEG", exif=piexif.dump(exif))
    return path


def test_help_lists_subcommands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("organize", "dedupe", "clean-blur", "clean-small", "clean-pairs", "convert"):
        assert cmd in result.output


def test_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert "photorganizer" in result.output


def test_organize_dry_run_writes_nothing(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9))

    result = runner.invoke(app, ["organize", str(src), str(dst), "--dry-run"])

    assert result.exit_code == 0
    assert not dst.exists() or not any(dst.rglob("*.jpg"))


def test_organize_copies(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _jpeg(src / "a.jpg", dt=datetime(2021, 7, 9))

    result = runner.invoke(app, ["organize", str(src), str(dst)])

    assert result.exit_code == 0
    assert (dst / "2021" / "07" / "a.jpg").exists()


def test_organize_missing_source_errors(tmp_path: Path) -> None:
    result = runner.invoke(app, ["organize", str(tmp_path / "nope"), str(tmp_path / "out")])
    assert result.exit_code != 0


def test_dedupe_dry_run_does_not_delete(tmp_path: Path) -> None:
    a = tmp_path / "a.jpg"
    b = tmp_path / "b.jpg"
    a.write_bytes(b"Z" * 4096)
    b.write_bytes(b"Z" * 4096)

    result = runner.invoke(app, ["dedupe", str(tmp_path)])

    assert result.exit_code == 0
    assert "DRY RUN" in result.output
    assert a.exists() and b.exists()  # nothing deleted without --delete


def test_dedupe_delete_removes(tmp_path: Path) -> None:
    a = tmp_path / "a.jpg"
    b = tmp_path / "b.jpg"
    a.write_bytes(b"Z" * 4096)
    b.write_bytes(b"Z" * 4096)

    result = runner.invoke(app, ["dedupe", str(tmp_path), "--delete"])

    assert result.exit_code == 0
    remaining = list(tmp_path.glob("*.jpg"))
    assert len(remaining) == 1  # one kept, one removed
