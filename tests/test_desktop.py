"""The icon in the applications menu."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from photorganizer import desktop
from photorganizer.cli.main import app

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux menus only")


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    program = tmp_path / "my $apps 100%" / "photorganizer-gui"
    program.parent.mkdir()
    program.write_text("#!/bin/sh\n")
    monkeypatch.setattr(desktop, "program", lambda: program)
    return program


def test_add_and_remove(program: Path, tmp_path: Path) -> None:
    entry = desktop.add_to_menu()
    assert entry == tmp_path / "data" / "applications" / "photorganizer.desktop"
    lines = entry.read_text().splitlines()
    assert f'Exec="{tmp_path}/my \\\\$apps 100%%/photorganizer-gui"' in lines
    icon = Path(next(line for line in lines if line.startswith("Icon=")).removeprefix("Icon="))
    assert icon.read_bytes().startswith(b"\x89PNG")
    if tool := shutil.which("desktop-file-validate"):
        subprocess.run([tool, str(entry)], check=True)

    assert desktop.add_to_menu() == entry  # again, to update it
    assert desktop.remove_from_menu()
    assert not entry.exists()
    assert not icon.exists()
    assert not desktop.remove_from_menu()


def test_no_icon_for_a_program_that_is_not_there(program: Path) -> None:
    program.unlink()
    with pytest.raises(OSError, match="isn't installed here"):
        desktop.add_to_menu()
    assert not desktop.entry_path().exists()


def test_the_command(program: Path) -> None:
    runner = CliRunner()
    assert "Added" in runner.invoke(app, ["menu-icon"]).output
    assert desktop.entry_path().exists()
    assert "Removed" in runner.invoke(app, ["menu-icon", "--remove"]).output
    program.unlink()
    result = runner.invoke(app, ["menu-icon"])
    assert result.exit_code == 1
    assert "Error" in result.output
