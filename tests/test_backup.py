"""The whole routine: phone to drive A, both drives the same, then ask about the phone."""

from __future__ import annotations

from pathlib import Path

import pytest

from phone_helpers import FakePhone
from photorganizer.core import backup, dates, disks, phone_space, sync
from photorganizer.core.backup import BackupResult, back_up
from test_sync import make_lib, tree_digests


@pytest.fixture(autouse=True)
def _two_disks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: False)


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePhone:
    fake = FakePhone(tmp_path / "phone", monkeypatch)
    fake.put("DCIM/Camera/new.jpg")
    fake.put("Pictures/Viber/chat.jpg")
    return fake


@pytest.fixture
def drives(tmp_path: Path) -> tuple[Path, Path]:
    for name in "ab":
        (tmp_path / name).mkdir()
    return make_lib(tmp_path / "a", {"1.jpg": b"1"}), make_lib(tmp_path / "b", {"2.jpg": b"2"})


def _run(drives: tuple[Path, Path], **options: object) -> tuple[BackupResult, dict[str, str]]:
    steps: dict[str, str] = {}

    def on_step(step: str, state: str, _text: str) -> None:
        steps[step] = state

    options.setdefault("groups", ["camera"])
    options.setdefault("keep_days", 0)
    return back_up(*drives, on_step=on_step, **options), steps  # type: ignore[arg-type]


def test_everything_ends_up_on_both_drives(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    on_phone = fake.snapshot()

    result, steps = _run(drives)

    assert result.problems == result.attention == []
    assert sorted(Path(p).name for p in tree_digests(drives[0])) == ["1.jpg", "2.jpg", "new.jpg"]
    assert tree_digests(drives[0]) == tree_digests(drives[1])
    assert steps == {"phone": "done", "drives": "done", "space": "running"}
    assert fake.snapshot() == on_phone  # it only asks
    assert result.space is not None
    assert [(g.group.key, len(g.files)) for g in result.space.groups] == [("camera", 1)]
    assert phone_space.free_space(result.space, ["camera"]).deleted == 1


def test_a_second_run_finds_nothing_to_do(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    _run(drives, keep_days=None)
    result, steps = _run(drives, keep_days=None)
    assert result.imported is not None
    assert result.synced is not None
    assert (result.imported.imported, result.synced.copied) == (0, 0)
    assert result.space is None
    assert steps == {"phone": "done", "drives": "done", "space": "skipped"}


@pytest.mark.parametrize(("mode", "state"), [("unplugged", "skipped"), ("locked", "problem")])
def test_the_drives_are_synced_without_the_phone_too(
    fake: FakePhone, drives: tuple[Path, Path], mode: str, state: str
) -> None:
    fake.set(mode)
    result, steps = _run(drives)
    assert tree_digests(drives[0]) == tree_digests(drives[1])
    assert steps == {"phone": state, "drives": "done", "space": "skipped"}
    assert bool(result.problems) == (state == "problem")
    assert result.space is None


def test_only_ticked_groups_are_offered_for_deletion(
    fake: FakePhone, drives: tuple[Path, Path]
) -> None:
    _run(drives, groups=["camera", "viber"])
    result, _steps = _run(drives, groups=["viber"])
    assert result.space is not None
    assert [g.group.key for g in result.space.groups] == ["viber"]


def test_recent_photos_are_not_offered(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    result, steps = _run(drives, keep_days=36500)
    assert result.space is None
    assert steps["space"] == "done"


def test_nothing_is_offered_after_a_sync_with_failures(
    fake: FakePhone, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = sync.copy_verified

    def fail(source: Path, *args: object, **options: object) -> object:
        if source.name == "1.jpg":
            raise OSError("disk full")
        return real(source, *args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(sync, "copy_verified", fail)
    result, steps = _run(drives)
    assert steps == {"phone": "done", "drives": "problem", "space": "skipped"}
    assert "disk full" in result.problems[0]
    assert result.space is None


def test_it_decides_nothing_by_itself(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    a, b = drives
    (a / "same name.jpg").write_bytes(b"one")
    (b / "same name.jpg").write_bytes(b"two!")
    result, _steps = _run(drives)
    assert result.attention == ["1 file(s) have the same name but different content."]
    assert (a / "same name.jpg").read_bytes() == b"one"
    assert (b / "same name.jpg").read_bytes() == b"two!"


def test_cancel_stops_the_rest(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    class AfterTheImport:
        def is_cancelled(self) -> bool:
            return bool(fake.calls("copy")) and (drives[0] / "2026").exists()

    result, steps = _run(drives, is_cancelled=AfterTheImport())
    assert result.cancelled
    assert result.space is None
    assert "space" not in steps
    assert not (drives[1] / "1.jpg").exists()


def test_two_folders_on_one_disk_are_no_backup(
    drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: True)
    with pytest.raises(ValueError, match="same disk"):
        _run(drives)
    with pytest.raises(ValueError, match="Is the drive connected"):
        back_up(drives[0], drives[1] / "gone", groups=[])
    assert not (drives[1] / "1.jpg").exists()


def test_every_step_is_known() -> None:
    assert set(backup.Step.__args__) == {"phone", "drives", "space"}  # type: ignore[attr-defined]
