"""Taking drives out safely, and opening those that won't open."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from photorganizer.cli.main import app
from photorganizer.core import disks, plugged, udisks
from photorganizer.core.plugged import closed_drives, open_drive, repair, take_out
from udisks_helpers import DRIVES, FakeUDisks

BUSY = "Error unmounting /dev/sdx1: target is busy"


@pytest.fixture
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeUDisks:
    return FakeUDisks(tmp_path / "udisks", monkeypatch)


@pytest.fixture
def drive(system: FakeUDisks, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A connected, open drive ``PHOTOS`` with a library in ``photos``."""
    drive = tmp_path / "media" / "PHOTOS"
    (drive / "photos").mkdir(parents=True)
    monkeypatch.setattr(disks, "external_drives", lambda: [drive])
    system.add_drive("sdx", mounted=drive)
    return drive


def _no_wait(_seconds: float) -> None: ...


# --- Taking out ------------------------------------------------------------------------------


def test_closes_the_drive_and_then_stops_it(system: FakeUDisks, drive: Path) -> None:
    system.add_drive("sdy", mounted=drive.with_name("OTHER"))
    result = take_out(drive / "photos")
    assert (result.name, result.safe, result.problem) == ("PHOTOS", True, "")
    assert system.calls() == ["Unmount sdx1", "PowerOff sdx"]
    assert DRIVES + "sdy" in system.state()["objects"]


def test_closes_every_partition_first(system: FakeUDisks, drive: Path) -> None:
    second = {
        "Block": {"Drive": DRIVES + "sdx"},
        "Filesystem": {"MountPoints": [[*b"/media/me/SECOND", 0]]},
    }
    state = system.state()
    state["objects"][udisks.BLOCK_DEVICES + "sdx2"] = second
    system.set(**state)
    assert take_out(drive).safe
    assert system.calls() == ["Unmount sdx1", "Unmount sdx2", "PowerOff sdx"]


def test_a_busy_drive_stays_open_and_the_program_is_named(system: FakeUDisks, drive: Path) -> None:
    system.goes_wrong("Unmount", BUSY)
    waiting = "import sys; print('ready', flush=True); sys.stdin.read()"
    with subprocess.Popen(
        [sys.executable, "-c", waiting],
        cwd=drive / "photos",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as other:
        assert other.stdout is not None
        other.stdout.readline()
        name = Path(f"/proc/{other.pid}/comm").read_text().strip()
        result = take_out(drive, wait=_no_wait)
        assert other.stdin is not None
        other.stdin.close()
    assert not result.safe
    assert result.users == [f"{name}, in photos"]
    assert set(system.calls()) == {"Unmount sdx1"}  # never stopped while it is in use


def test_this_app_and_open_files_are_named_too(drive: Path) -> None:
    with (drive / "photos" / "a.jpg").open("wb"):
        assert plugged.users_of(drive) == ["this app, in photos/a.jpg"]
    assert plugged.users_of(drive) == []
    assert plugged.users_of(drive.with_name("PHOTO")) == []  # only the start of the name


def test_a_short_moment_of_use_is_waited_for(system: FakeUDisks, drive: Path) -> None:
    system.goes_wrong("Unmount", BUSY, times=2)
    waits: list[float] = []
    assert take_out(drive, wait=waits.append).safe
    assert len(waits) == 2


def test_other_problems_are_passed_on(system: FakeUDisks, drive: Path) -> None:
    system.goes_wrong("Unmount", "Not authorized to perform operation")
    result = take_out(drive, wait=_no_wait)
    assert not result.safe
    assert result.problem == "Not authorized to perform operation"
    assert system.calls() == ["Unmount sdx1"]


def test_a_closed_drive_is_safe_even_if_it_does_not_stop(system: FakeUDisks, drive: Path) -> None:
    system.goes_wrong("PowerOff", "Not supported")
    assert take_out(drive).safe
    system.add_drive("sdx", mounted=drive, CanPowerOff=False)
    assert take_out(drive).safe
    assert system.calls().count("PowerOff sdx") == 1


def test_only_plugged_in_drives(system: FakeUDisks, drive: Path, tmp_path: Path) -> None:
    system.add_drive("nvme0", mounted=Path("/"))
    for folder in (tmp_path, Path.home(), Path("/")):
        assert not take_out(folder).safe
    system.set(objects={})
    assert "doesn't know" in take_out(drive).problem
    system.goes_wrong("GetManagedObjects", "no answer")
    assert take_out(drive).problem == "no answer"
    assert system.calls() == []


# --- Opening ---------------------------------------------------------------------------------


def test_finds_drives_that_are_not_open(system: FakeUDisks, drive: Path) -> None:
    system.add_drive("sdy")
    system.add_drive("sdz", ConnectionBus="")  # a disk inside the computer
    system.add_drive("sdq")
    system.change(udisks.BLOCK_DEVICES + "sdq1", "Block", HintIgnore=True)
    assert [(d.name, d.uuid) for d in closed_drives()] == [("LABEL sdy", "UUID-sdy")]
    system.goes_wrong("GetManagedObjects", "no answer")
    assert closed_drives() == []


def test_open(system: FakeUDisks) -> None:
    system.add_drive("sdx")
    system.set(opens_at="/media/me/PHOTOS")
    assert open_drive(closed_drives()[0]) == Path("/media/me/PHOTOS")
    assert closed_drives() == []


def test_repair_and_open(system: FakeUDisks) -> None:
    system.add_drive("sdx")
    system.set(opens_at="/media/me/PHOTOS", dirty=True)
    closed = closed_drives()[0]
    with pytest.raises(OSError, match="wrong fs type"):
        open_drive(closed)
    assert plugged.needs_repair(closed)
    assert "Repair" not in " ".join(system.calls())  # looking doesn't repair
    assert repair(closed)
    open_drive(closed)


def test_what_can_not_be_repaired(system: FakeUDisks) -> None:
    system.add_drive("sdx")
    system.set(dirty=True, beyond_repair=True)
    closed = closed_drives()[0]
    assert not repair(closed)
    system.set(can_repair=False)
    assert not plugged.needs_repair(closed)


# --- Commands --------------------------------------------------------------------------------


def test_the_eject_command(system: FakeUDisks, drive: Path) -> None:
    runner = CliRunner()
    assert runner.invoke(app, ["eject"]).exit_code == 1  # no library there
    system.goes_wrong("Unmount", "Not authorized")
    result = runner.invoke(app, ["eject", str(drive / "photos")])
    assert result.exit_code == 1
    assert "Don't unplug PHOTOS yet" in result.output
    system.set(wrong={})
    result = runner.invoke(app, ["eject", str(drive / "photos")])
    assert result.exit_code == 0
    assert "You can unplug PHOTOS now" in result.output


def test_drives_mentions_a_closed_drive(system: FakeUDisks) -> None:
    system.add_drive("sdy")
    result = CliRunner().invoke(app, ["drives"], env={"COLUMNS": "200"})
    assert "LABEL sdy is connected, but not open" in result.output


def test_without_the_service(monkeypatch: pytest.MonkeyPatch, drive: Path) -> None:
    monkeypatch.setattr(udisks, "_PROGRAM", "/no/such/program")
    assert not plugged.available()
    assert closed_drives() == []
    assert CliRunner().invoke(app, ["eject"]).exit_code == 1
    assert not take_out(drive).safe


def test_filesystem_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(disks, "_BY_UUID", tmp_path / "none")
    assert disks.filesystem_id(tmp_path) == ""
    links = tmp_path / "by-uuid"
    links.mkdir()
    (links / "WRONG").symlink_to("/dev/null")
    (links / "GONE").symlink_to("/dev/no such device")
    monkeypatch.setattr(disks, "_BY_UUID", links)
    assert disks.filesystem_id(tmp_path) == ""
    device = Path("/dev/null").stat().st_rdev

    class Stat:
        st_dev = device

    class Folder:
        def stat(self) -> Stat:
            return Stat()

    assert disks.filesystem_id(Folder()) == "WRONG"  # type: ignore[arg-type]
