"""What a drive says about itself, asked through a stand-in for ``busctl``."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from photorganizer.core import disks, drive_health

check = drive_health.check  # the real one; conftest replaces it for all other tests

_FINE: dict[str, Any] = {
    "SmartSupported": True,
    "SmartUpdated": 1_700_000_000,
    "SmartFailing": False,
    "SmartPowerOnSeconds": 7200,
    "SmartTemperature": 296.15,
    "SmartNumAttributesFailing": 0,
    "SmartNumBadSectors": 0,
    "SmartSelftestStatus": "success",
}


class _System:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def answer(self, name: str, data: object) -> None:
        (self.folder / name).write_text(json.dumps({"type": "x", "data": [data]}))

    def drive(self, interface: str, **values: Any) -> None:
        self.answer(interface, {k: {"type": "x", "data": v} for k, v in values.items()})


@pytest.fixture
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _System:
    """``busctl`` answers with the file named like the interface it is asked for."""
    program = tmp_path / "bin" / "busctl"
    program.parent.mkdir()
    (tmp_path / "answers").mkdir()
    program.write_text(
        "#!/bin/sh\n"
        f'cd "{tmp_path}/answers"\n'
        'case "$*" in\n'
        "  *block_devices/sdx*Drive) cat block;;\n"
        "  */drives/x*Drive.Ata) cat ata;;\n"
        "  */drives/x*NVMe.Controller) cat nvme;;\n"
        "  *) false;;\n"
        "esac 2>/dev/null || { echo 'Call failed: no such thing' >&2; exit 1; }\n"
    )
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(disks, "physical_disk", lambda _path: "sdx")
    found = _System(tmp_path / "answers")
    found.answer("block", {"type": "o", "data": "/org/freedesktop/UDisks2/drives/x"})
    return found


def test_a_fine_drive(system: _System, tmp_path: Path) -> None:
    system.drive("ata", **_FINE)
    health = check(tmp_path)
    assert (health.condition, health.bad_sectors, health.hours_used) == ("good", 0, 2)


@pytest.mark.parametrize(
    ("change", "condition", "words"),
    [
        ({"SmartFailing": True}, "failing", "about to fail"),
        ({"SmartFailing": True, "SmartNumBadSectors": 9}, "failing", "about to fail"),
        ({"SmartNumBadSectors": 1234}, "warning", "1,234 damaged"),
        ({"SmartSelftestStatus": "error_read"}, "warning", "self-test"),
        ({"SmartSelftestStatus": "fatal"}, "warning", "self-test"),
        ({"SmartNumAttributesFailing": 1}, "warning", "worn-out"),
        ({"SmartTemperature": 338.15}, "warning", "65 °C"),
        ({"SmartSelftestStatus": "inprogress"}, "good", "no problems"),
        ({"SmartNumBadSectors": -1}, "good", "no problems"),
        ({"SmartSupported": False}, "unknown", "doesn't tell"),
        ({"SmartUpdated": 0}, "unknown", "doesn't tell"),
    ],
)
def test_what_it_makes_of_the_answers(
    system: _System, tmp_path: Path, change: dict[str, Any], condition: str, words: str
) -> None:
    system.drive("ata", **{**_FINE, **change})
    health = check(tmp_path)
    assert health.condition == condition
    assert words in health.text


def test_an_ssd(system: _System, tmp_path: Path) -> None:
    system.drive("nvme", SmartUpdated=1, SmartPowerOnHours=50, SmartCriticalWarning=[])
    assert (check(tmp_path).condition, check(tmp_path).hours_used) == ("good", 50)
    system.drive("nvme", SmartUpdated=1, SmartPowerOnHours=50, SmartCriticalWarning=["spare"])
    assert check(tmp_path).condition == "failing"


def test_no_answer_is_never_taken_for_good_news(
    system: _System, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert check(tmp_path) == drive_health.UNKNOWN  # an adapter that passes nothing on
    (system.folder / "ata").write_text("not json")
    assert check(tmp_path) == drive_health.UNKNOWN
    (system.folder / "block").unlink()
    assert check(tmp_path) == drive_health.UNKNOWN
    monkeypatch.setenv("PATH", str(tmp_path))  # no busctl at all
    assert check(tmp_path) == drive_health.UNKNOWN
    monkeypatch.setattr(disks, "physical_disk", lambda _path: None)
    assert check(tmp_path) == drive_health.UNKNOWN
