"""Long jobs keep the computer awake, and only as long as they run."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from photorganizer.awake import keep_awake
from photorganizer.cli.progress import RichProgressReporter


@pytest.fixture
def log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stand in for systemd-inhibit: writes down when it begins and ends."""
    log = tmp_path / "log"
    log.touch()
    program = tmp_path / "bin" / "systemd-inhibit"
    program.parent.mkdir()
    program.write_text(f'#!/bin/sh\necho "begin $*" >> "{log}"\ncat\necho end >> "{log}"\n')
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    return log


def _wait_for(log: Path, word: str) -> None:
    until = time.monotonic() + 5
    while word not in log.read_text() and time.monotonic() < until:
        time.sleep(0.01)


def test_awake_while_the_block_runs(log: Path) -> None:
    with keep_awake("Testing"):
        _wait_for(log, "begin")
        assert "--what=sleep:idle" in log.read_text()
        assert "end" not in log.read_text()
    assert log.read_text().endswith("end\n")


def test_awake_ends_when_the_job_fails(log: Path) -> None:
    with pytest.raises(OSError, match="broken"), keep_awake("Testing"):
        _wait_for(log, "begin")
        raise OSError("broken")
    assert log.read_text().endswith("end\n")


def test_the_command_line_stays_awake_too(log: Path) -> None:
    with RichProgressReporter():
        _wait_for(log, "begin")
    assert log.read_text().endswith("end\n")


def test_nothing_happens_without_systemd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with keep_awake("Testing"):
        pass
