"""What a drive says about itself, asked through a stand-in for ``busctl``."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from photorganizer.core import disks, drive_health, udisks
from udisks_helpers import DRIVES, FakeUDisks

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


class _System(FakeUDisks):
    def drive(self, interface: str, **values: Any) -> None:
        self.change(DRIVES + "sdx", interface, **values)


@pytest.fixture
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _System:
    monkeypatch.setattr(disks, "physical_disk", lambda _path: "sdx")
    monkeypatch.setenv("PHOTORGANIZER_LOG_DIR", str(tmp_path / "state" / "logs"))
    system = _System(tmp_path / "udisks", monkeypatch)
    system.add_drive("sdx")
    return system


def test_a_fine_drive(system: _System, tmp_path: Path) -> None:
    system.drive("Drive.Ata", **_FINE)
    health = check(tmp_path)
    assert (health.condition, health.bad_sectors, health.hours_used) == ("good", 0, 2)


@pytest.mark.parametrize(
    ("change", "condition", "words"),
    [
        ({"SmartFailing": True}, "failing", "about to fail"),
        ({"SmartFailing": True, "SmartNumBadSectors": 9}, "failing", "about to fail"),
        ({"SmartNumBadSectors": 1234}, "warning", "1,234 damaged spots. That is a lot"),
        ({"SmartNumBadSectors": 2}, "watch", "2 damaged spot(s) with spare ones. That is fine"),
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
    system.drive("Drive.Ata", **{**_FINE, **change})
    health = check(tmp_path)
    assert health.condition == condition
    assert words in health.text


def test_an_ssd(system: _System, tmp_path: Path) -> None:
    system.drive("NVMe.Controller", SmartUpdated=1, SmartPowerOnHours=50, SmartCriticalWarning=[])
    assert (check(tmp_path).condition, check(tmp_path).hours_used) == ("good", 50)
    system.drive(
        "NVMe.Controller", SmartUpdated=1, SmartPowerOnHours=50, SmartCriticalWarning=["spare"]
    )
    assert check(tmp_path).condition == "failing"


def test_no_answer_is_never_taken_for_good_news(
    system: _System, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert check(tmp_path) == drive_health.UNKNOWN  # an adapter that passes nothing on
    system.drive("Drive.Ata", **{**_FINE, "SmartNumBadSectors": "many"})
    assert check(tmp_path) == drive_health.UNKNOWN
    system.drive("Drive.Ata", **_FINE)
    assert check(tmp_path).condition == "good"
    system.goes_wrong("GetAll", "The name is not activatable")
    assert check(tmp_path) == drive_health.UNKNOWN
    monkeypatch.setattr(udisks, "_PROGRAM", "/no/such/program")
    assert check(tmp_path) == drive_health.UNKNOWN
    monkeypatch.setattr(disks, "physical_disk", lambda _path: None)
    assert check(tmp_path) == drive_health.UNKNOWN


# --- Is it getting worse? --------------------------------------------------------------------

DAY = date(2026, 1, 1)


def _spots(system: _System, folder: Path, count: int, days: int) -> tuple[str, str]:
    system.drive("Drive.Ata", **{**_FINE, "SmartNumBadSectors": count})
    health = check(folder, today=DAY + timedelta(days=days))
    return health.condition, health.text


def test_a_steady_number_is_no_alarm(system: _System, tmp_path: Path) -> None:
    assert _spots(system, tmp_path, 1, 0)[0] == "watch"
    condition, text = _spots(system, tmp_path, 1, 400)
    assert condition == "watch"
    assert "the same as on 01 Jan 2026" in text


def test_a_growing_number_is_an_alarm(system: _System, tmp_path: Path) -> None:
    _spots(system, tmp_path, 1, 0)
    condition, text = _spots(system, tmp_path, 2, 30)
    assert condition == "warning"
    assert "had 1 damaged spot(s) on 01 Jan 2026, and has 2 now" in text
    # Slow steps add up, and one step back changes nothing.
    assert _spots(system, tmp_path, 5, 60)[0] == "failing"
    condition, text = _spots(system, tmp_path, 4, 90)
    assert condition == "failing"
    assert "getting worse" in text


def test_the_alarm_ends_when_the_number_stays_the_same_for_long(
    system: _System, tmp_path: Path
) -> None:
    _spots(system, tmp_path, 1, 0)
    assert _spots(system, tmp_path, 6, 10)[0] == "failing"
    assert _spots(system, tmp_path, 6, 180)[0] == "failing"
    assert _spots(system, tmp_path, 6, 200)[0] == "watch"


def test_every_disk_has_its_own_numbers(system: _System, tmp_path: Path) -> None:
    _spots(system, tmp_path, 0, 0)
    system.change(DRIVES + "sdx", "Drive", Id="ANOTHER")
    assert _spots(system, tmp_path, 5, 1)[0] == "watch"
    assert set(json.loads(drive_health.history_file().read_text())) == {"ID-sdx", "ANOTHER"}


def test_unreadable_spots_count_even_if_there_is_only_one(system: _System, tmp_path: Path) -> None:
    system.set(attributes=[[197, "current-pending-sector", 34, 100, 100, 0, 1, 1, {}]])
    condition, text = _spots(system, tmp_path, 1, 0)
    assert condition == "warning"
    assert "1 spot(s) that it can't read for certain" in text


@pytest.mark.parametrize("content", ["garbage", "[]", '{"ID-sdx": [["no date", 1]]}'])
def test_a_damaged_memory_is_replaced(system: _System, tmp_path: Path, content: str) -> None:
    drive_health.history_file().parent.mkdir(parents=True)
    drive_health.history_file().write_text(content)
    assert _spots(system, tmp_path, 1, 0)[0] == "watch"
    assert _spots(system, tmp_path, 9, 1)[0] == "failing"


def test_it_works_without_a_place_to_remember(
    system: _System, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("PHOTORGANIZER_LOG_DIR", str(tmp_path / "file" / "x" / "logs"))
    assert _spots(system, tmp_path, 1, 0)[0] == "watch"
