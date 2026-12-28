"""Freeing phone space: nothing may go that isn't, right now, readable on two disks."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from phone_helpers import STORAGE, FakePhone
from photorganizer.cli.main import app
from photorganizer.core import dates, disks, index, phone, phone_space, sync
from photorganizer.core.phone_space import SpacePlan, SpaceResult, find_backed_up, free_space
from test_sync import corrupt_in_place

CAMERA = "DCIM/Camera"


@pytest.fixture(autouse=True)
def _two_disks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)
    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: False)


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePhone:
    return FakePhone(tmp_path / "phone", monkeypatch)


@pytest.fixture
def drives(tmp_path: Path) -> tuple[Path, Path]:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    return a, b


def _import(library: Path, groups: tuple[str, ...] = ("camera", "whatsapp")) -> None:
    scan = phone.scan_phone(phone.find_phones()[0], library)
    assert not phone.import_from_phone(scan, groups).failed


def _sync(a: Path, b: Path) -> None:
    sync.execute(sync.plan(sync.compare(a, b)))


def _backed_up(fake: FakePhone, drives: tuple[Path, Path], count: int = 3) -> list[str]:
    names = [f"IMG_{i}.jpg" for i in range(count)]
    for name in names:
        fake.put(f"{CAMERA}/{name}")
    _import(drives[0])
    _sync(*drives)
    return names


def _find(drives: tuple[Path, Path], **options: int) -> SpacePlan:
    return find_backed_up(phone.find_phones()[0], *drives, **options)


def _on_phone(fake: FakePhone) -> list[str]:
    return sorted(path.rpartition("/")[2] for path in fake.snapshot())


def _free(drives: tuple[Path, Path], **options: object) -> SpaceResult:
    return free_space(_find(drives), ["camera"], **options)  # type: ignore[arg-type]


def _copy_of(root: Path, name: str) -> Path:
    return next(p for p in root.rglob(name) if ".photorganizer" not in p.parts)


# --- What it does ---------------------------------------------------------------------------


def test_backed_up_files_are_deleted_and_nothing_else(
    fake: FakePhone, drives: tuple[Path, Path]
) -> None:
    _backed_up(fake, drives)
    fake.put(f"{CAMERA}/new.jpg")
    fake.put("Download/ticket.jpg")
    fake.put("Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images/w.jpg")
    before = {d: sorted(d.rglob("*.jpg")) for d in drives}

    plan = _find(drives)
    assert [(g.group.key, len(g.files)) for g in plan.groups] == [("camera", 3)]
    assert plan.kept == {phone_space.NOT_IMPORTED: 2}
    assert len(_on_phone(fake)) == 6  # looking deletes nothing
    result = free_space(plan, ["camera"])

    assert (result.deleted, result.kept, result.stopped) == (3, {}, None)
    assert result.freed_bytes == sum(g.total_bytes for g in plan.groups)
    assert _on_phone(fake) == ["new.jpg", "ticket.jpg", "w.jpg"]
    assert {d: sorted(d.rglob("*.jpg")) for d in drives} == before


def test_only_the_chosen_groups_go(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    fake.put("Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images/w.jpg")
    _backed_up(fake, drives, 1)
    plan = _find(drives)
    assert [g.group.key for g in plan.groups] == ["camera", "whatsapp"]
    assert free_space(plan, ["whatsapp"]).deleted == 1
    assert _on_phone(fake) == ["IMG_0.jpg"]


def test_recent_photos_stay(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    now = int(time.time())
    fake.put(f"{CAMERA}/old.jpg", modified=now - 40 * 86400)
    fake.put(f"{CAMERA}/recent.jpg", modified=now - 20 * 86400)
    _import(drives[0])
    _sync(*drives)
    plan = _find(drives, keep_days=30)
    assert [f.file.path for f in plan.groups[0].files] == [f"{CAMERA}/old.jpg"]
    assert plan.kept == {phone_space.TOO_NEW: 1}


def test_a_moved_photo_still_counts_as_backed_up(
    fake: FakePhone, drives: tuple[Path, Path]
) -> None:
    _backed_up(fake, drives, 1)
    album = drives[0] / "Album"
    album.mkdir()
    _copy_of(drives[0], "IMG_0.jpg").rename(album / "best.jpg")
    assert _free(drives).deleted == 1


# --- What must stay on the phone ------------------------------------------------------------


def test_files_missing_on_a_drive_stay(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    _backed_up(fake, drives)
    fake.put(f"{CAMERA}/not synced.jpg")
    _import(drives[0])
    _copy_of(drives[0], "IMG_0.jpg").unlink()
    _copy_of(drives[1], "IMG_1.jpg").unlink()

    plan = _find(drives)

    assert [f.file.path for f in plan.groups[0].files] == [f"{CAMERA}/IMG_2.jpg"]
    assert plan.kept == {phone_space.NOT_IN_LIBRARY: 1, phone_space.NOT_ON_OTHER: 2}


def test_a_changed_photo_stays(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    _backed_up(fake, drives, 2)
    fake.put(f"{CAMERA}/IMG_0.jpg", b"edited on the phone", modified=1_770_000_777)
    assert _free(drives).deleted == 1
    assert _on_phone(fake) == ["IMG_0.jpg"]


def test_a_photo_changed_after_looking_stays(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    _backed_up(fake, drives, 2)
    plan = _find(drives)
    fake.put(f"{CAMERA}/IMG_0.jpg", b"edited on the phone", modified=1_770_000_777)
    result = free_space(plan, ["camera"])
    assert result.deleted == 1
    assert "changed" in result.kept[f"{STORAGE}/{CAMERA}/IMG_0.jpg"]
    assert _on_phone(fake) == ["IMG_0.jpg"]


@pytest.mark.parametrize("drive", [0, 1])
def test_a_damaged_copy_keeps_the_photo(
    fake: FakePhone, drives: tuple[Path, Path], drive: int
) -> None:
    """Same size and time, so only reading the copy shows the damage."""
    _backed_up(fake, drives)
    corrupt_in_place(_copy_of(drives[drive], "IMG_1.jpg"))

    result = _free(drives)

    assert result.deleted == 2
    assert str(drives[drive]) in result.kept[f"{STORAGE}/{CAMERA}/IMG_1.jpg"]
    assert _on_phone(fake) == ["IMG_1.jpg"]


def test_copies_are_read_from_the_disk_not_from_memory(
    fake: FakePhone, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _backed_up(fake, drives, 2)
    plan = _find(drives)
    dropped: list[Path] = []
    monkeypatch.setattr(index, "drop_page_cache", dropped.append)
    free_space(plan, ["camera"])
    assert sorted(dropped) == sorted(_copy_of(d, f"IMG_{i}.jpg") for d in drives for i in range(2))


def test_files_without_a_checksum_stay(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    _backed_up(fake, drives, 1)
    history = next((drives[0] / ".photorganizer" / "phones").iterdir())
    line = history.read_text()
    start = line.index(', "checksum"')
    history.write_text(line[:start] + "}\n")  # as written by the version before
    plan = _find(drives)
    assert plan.groups == []
    assert plan.kept == {phone_space.NO_CHECKSUM: 1}


def test_the_same_name_on_a_memory_card_is_another_file(
    fake: FakePhone, drives: tuple[Path, Path]
) -> None:
    _backed_up(fake, drives, 1)
    phone_storage = fake.files / STORAGE
    phone_storage.rename(phone_storage.with_name("SD card"))
    phone_storage.mkdir()
    plan = _find(drives)
    assert plan.groups == []
    assert plan.kept == {phone_space.NOT_IMPORTED: 1}


@pytest.mark.parametrize(("same", "words"), [(True, "same disk"), (None, "can't tell")])
def test_one_disk_is_not_enough(
    fake: FakePhone,
    drives: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    same: bool | None,
    words: str,
) -> None:
    _backed_up(fake, drives, 1)
    plan = _find(drives)
    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: same)
    with pytest.raises(ValueError, match=words):
        _find(drives)
    with pytest.raises(ValueError, match=words):
        free_space(plan, ["camera"])
    assert _on_phone(fake) == ["IMG_0.jpg"]


def test_a_drive_unplugged_midway_ends_the_job(
    fake: FakePhone, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _backed_up(fake, drives)
    monkeypatch.setattr(phone_space, "_BATCH_FILES", 1)
    plan = _find(drives)
    real = phone_space._Remover.remove

    def unplug_after(self: phone_space._Remover, *args: object) -> object:
        left = real(self, *args)  # type: ignore[arg-type]
        drives[1].rename(drives[1].with_name("gone"))
        return left

    monkeypatch.setattr(phone_space._Remover, "remove", unplug_after)
    result = free_space(plan, ["camera"])
    assert result.deleted == 1
    assert result.stopped is not None
    assert "A drive is gone" in result.stopped
    assert len(_on_phone(fake)) == 2


# --- A phone that doesn't do as it is told --------------------------------------------------


def test_files_the_phone_refuses_to_delete_are_reported(
    fake: FakePhone, drives: tuple[Path, Path]
) -> None:
    fake.put(f"{CAMERA}/stuck.jpg")
    _backed_up(fake, drives, 2)
    result = _free(drives)
    assert result.deleted == 2
    assert "Permission denied" in result.kept[f"{STORAGE}/{CAMERA}/stuck.jpg"]
    assert result.stopped is None


def test_it_gives_up_when_deleting_keeps_failing(
    fake: FakePhone, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(6):
        fake.put(f"{CAMERA}/stuck{i}.jpg")
    _import(drives[0])
    _sync(*drives)
    monkeypatch.setattr(phone_space, "_FILES_PER_CALL", 1)
    result = _free(drives)
    assert (result.deleted, len(result.kept)) == (0, 3)
    assert result.stopped is not None
    assert len(fake.calls("remove")) == 3


def test_a_phone_that_locks_itself_is_not_taken_for_empty(
    fake: FakePhone, drives: tuple[Path, Path]
) -> None:
    _backed_up(fake, drives)
    plan = _find(drives)
    fake.set("locks")
    result = free_space(plan, ["camera"])
    assert result.deleted == 0
    assert result.stopped is not None
    assert "Unlock it" in result.stopped
    assert len(_on_phone(fake)) == 3


def test_only_files_that_are_really_gone_are_counted(
    fake: FakePhone, drives: tuple[Path, Path]
) -> None:
    _backed_up(fake, drives)
    plan = _find(drives)
    fake.set("lying")
    result = free_space(plan, ["camera"])
    assert (result.deleted, result.freed_bytes, len(result.kept)) == (0, 0, 3)


def test_folders_are_not_listed_for_every_file(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    _backed_up(fake, drives, 35)
    plan = _find(drives)
    fake.forget_calls()
    assert free_space(plan, ["camera"]).deleted == 35
    assert len(fake.calls("remove")) == 4
    assert len(fake.calls("list")) <= 4


def test_cancel_stops_between_deletions(
    fake: FakePhone, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _backed_up(fake, drives, 5)
    monkeypatch.setattr(phone_space, "_FILES_PER_CALL", 1)
    plan = _find(drives)

    class AfterTwo:
        def is_cancelled(self) -> bool:
            return len(fake.calls("remove")) >= 2

    result = free_space(plan, ["camera"], is_cancelled=AfterTwo())
    assert result.cancelled
    assert result.deleted == 2
    assert len(_on_phone(fake)) == 3


# --- Command line ---------------------------------------------------------------------------


def _run(drives: tuple[Path, Path], *options: str, answer: str = "") -> tuple[int, str]:
    arguments = ["free-phone-space", *map(str, drives), *options]
    result = CliRunner().invoke(app, arguments, input=answer, env={"COLUMNS": "200"})
    return result.exit_code, result.output


def test_the_command_shows_asks_and_deletes(fake: FakePhone, drives: tuple[Path, Path]) -> None:
    _backed_up(fake, drives)
    code, output = _run(drives)
    assert code == 0
    assert "DRY RUN" in output
    code, output = _run(drives, "--execute", answer="n\n")
    assert code == 1
    assert "Aborted" in output
    assert len(_on_phone(fake)) == 3

    code, output = _run(drives, "--execute", "--yes")

    assert code == 0
    assert "3 deleted from the phone" in output
    assert _on_phone(fake) == []
    assert "Nothing to delete" in _run(drives)[1]


def test_the_command_explains_problems(
    fake: FakePhone, drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "no group called x" in _run(drives, "--only", "x")[1]
    fake.set("unplugged")
    assert _run(drives)[0] == 1
    fake.clear("unplugged")
    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: True)
    code, output = _run(drives)
    assert code == 1
    assert "same disk" in output
