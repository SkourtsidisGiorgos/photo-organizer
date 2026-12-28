"""Importing straight from a phone, with a pretend phone that can misbehave."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from phone_helpers import STORAGE, WHATSAPP, FakePhone
from photorganizer.cli.main import app
from photorganizer.core import dates, importer, index, phone
from photorganizer.core.scan import STATE_DIR


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakePhone:
    return FakePhone(tmp_path / "phone", monkeypatch)


@pytest.fixture
def library(tmp_path: Path) -> Path:
    root = tmp_path / "library"
    root.mkdir()
    return root


class Token:
    """Cancels after so many files."""

    def __init__(self, after: int | None = None) -> None:
        self.after = after
        self.files = 0

    def is_cancelled(self) -> bool:
        return self.after is not None and self.files >= self.after

    def on_start(self, total_files: int, total_bytes: int) -> None: ...
    def on_file(self, path: Path, bytes_done: int) -> None:
        self.files += 1

    def on_log(self, level: int, message: str) -> None: ...
    def on_done(self, result: object) -> None: ...


def _camera(fake: FakePhone, count: int, start: int = 1) -> list[str]:
    names = [f"IMG_202601{i:02d}_101010.jpg" for i in range(start, start + count)]
    for name in names:
        fake.put(f"DCIM/Camera/{name}")
    return names


def _scan(library: Path, **options: bool) -> phone.PhoneScan:
    return phone.scan_phone(phone.find_phones()[0], library, **options)


def _new(scan: phone.PhoneScan) -> dict[str, list[str]]:
    return {g.group.key: sorted(Path(f.path).name for f in g.new) for g in scan.groups if g.new}


def _files(library: Path) -> list[str]:
    return sorted(
        p.relative_to(library).as_posix()
        for p in library.rglob("*")
        if p.is_file() and STATE_DIR not in p.parts
    )


def _staged(fake: FakePhone) -> list[Path]:
    return [p for p in (fake.root / "cache").rglob("*") if p.is_file()]


# --- Finding a phone -----------------------------------------------------------------------


def test_finds_the_phone_once_and_no_drives(fake: FakePhone) -> None:
    assert phone.find_phones() == [phone.Phone("Test phone", "mtp://Test_Phone_123/")]


def test_no_phone(fake: FakePhone) -> None:
    fake.set("unplugged")
    assert phone.find_phones() == []


def test_a_phone_the_desktop_has_not_opened_yet_is_opened(fake: FakePhone, library: Path) -> None:
    fake.set("unmounted")
    _camera(fake, 1)
    assert _new(_scan(library)) == {"camera": ["IMG_20260101_101010.jpg"]}


def test_a_locked_phone_is_explained(fake: FakePhone, library: Path) -> None:
    fake.set("locked")
    with pytest.raises(phone.PhoneError, match="Unlock it"):
        _scan(library)


def test_a_missing_program_is_explained(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(phone.PhoneError, match="libglib2"):
        phone.find_phones()


# --- What is on it -------------------------------------------------------------------------


def test_files_are_sorted_into_groups(fake: FakePhone, library: Path) -> None:
    fake.put("DCIM/Camera/IMG_1.jpg")
    fake.put("DCIM/100APPLE/IMG_0001.HEIC")
    fake.put("DCIM/Screenshots/Screenshot_1.jpg")
    fake.put("DCIM/CamScanner/scan.jpg")
    fake.put("Pictures/Image Sync/DSC1.jpg")
    fake.put("Movies/GoPro-Exports/GX1.mp4")
    fake.put(f"{WHATSAPP}/WhatsApp Images/IMG-20260101-WA0001.jpg")
    fake.put(f"{WHATSAPP}/WhatsApp Images/Sent/IMG-20260101-WA0002.jpg")
    fake.put(f"{WHATSAPP}/WhatsApp Stickers/STK-1.webp")
    fake.put("Pictures/Viber/IMG-a-V.jpg")
    fake.put("Pictures/Ελλάδα/παραλία #1; 100%.jpg")
    fake.put("Movies/Messenger/received_1.mp4")

    assert _new(_scan(library)) == {
        "camera": ["IMG_0001.HEIC", "IMG_1.jpg"],
        "gopro": ["DSC1.jpg", "GX1.mp4"],
        "screenshots": ["Screenshot_1.jpg"],
        "whatsapp": ["IMG-20260101-WA0001.jpg", "IMG-20260101-WA0002.jpg"],
        "viber": ["IMG-a-V.jpg"],
        "messenger": ["received_1.mp4"],
        "other": ["scan.jpg", "παραλία #1; 100%.jpg"],
    }


def test_trash_thumbnails_documents_and_empty_files_are_left_out(
    fake: FakePhone, library: Path
) -> None:
    fake.put("DCIM/.globalTrash/IMG_1.jpg")
    fake.put("Pictures/.thumbnails/1.jpg")
    fake.put("DCIM/Camera/.pending-123-IMG_2.jpg")
    fake.put("DCIM/Camera/empty.jpg", b"")
    fake.put("Pictures/notes.pdf")
    fake.put("Download/invoice.jpg")
    assert _scan(library).groups == []


def test_iphones_show_their_folders_without_a_storage(fake: FakePhone, library: Path) -> None:
    shutil.rmtree(fake.files / STORAGE)
    photo = fake.files / "DCIM" / "100APPLE" / "IMG_0001.jpg"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"apple")

    scan = _scan(library)
    result = phone.import_from_phone(scan, ["camera"])

    assert result.imported == 1
    assert _scan(library).groups[0].imported_before == 1


# --- Importing -----------------------------------------------------------------------------


def test_import_files_go_where_they_belong_and_the_phone_is_not_changed(
    fake: FakePhone, library: Path
) -> None:
    fake.put("DCIM/Camera/IMG_20260214_120000.jpg")
    fake.put("DCIM/Screenshots/Screenshot_2026-03-01-10-00-00-000_com.app.jpg")
    fake.put(f"{WHATSAPP}/WhatsApp Images/IMG-20260401-WA0001.jpg")
    fake.put("Pictures/Viber/not wanted.jpg")
    before = fake.snapshot()

    result = phone.import_from_phone(_scan(library), ["camera", "screenshots", "whatsapp"])

    assert (result.imported, result.failed, result.stopped) == (3, {}, None)
    assert _files(library) == [
        "2026/02/IMG_20260214_120000.jpg",
        "Chats/WhatsApp/2026/IMG-20260401-WA0001.jpg",
        "Screenshots/2026/03/Screenshot_2026-03-01-10-00-00-000_com.app.jpg",
    ]
    assert fake.snapshot() == before
    assert _staged(fake) == []


def test_only_new_files_are_copied_the_next_time(fake: FakePhone, library: Path) -> None:
    _camera(fake, 3)
    phone.import_from_phone(_scan(library), ["camera"])
    _camera(fake, 1, start=9)
    fake.forget_calls()

    scan = _scan(library)
    result = phone.import_from_phone(scan, ["camera"])

    assert scan.groups[0].imported_before == 3
    assert result.imported == 1
    assert len(fake.calls("copy")) == 1


def test_what_was_deleted_from_the_library_does_not_come_back(
    fake: FakePhone, library: Path
) -> None:
    fake.put(f"{WHATSAPP}/WhatsApp Images/IMG-20260401-WA0001.jpg")
    phone.import_from_phone(_scan(library), ["whatsapp"])
    (library / _files(library)[0]).unlink()

    assert _new(_scan(library)) == {}
    assert _new(_scan(library, again=True)) == {"whatsapp": ["IMG-20260401-WA0001.jpg"]}


def test_history_survives_a_clock_change_and_another_phone_language(
    fake: FakePhone, library: Path
) -> None:
    fake.put("DCIM/Camera/IMG_1.jpg", b"same", modified=1_770_000_000)
    fake.put("DCIM/Camera/IMG_2.jpg", b"edited", modified=1_770_000_000)
    fake.put("DCIM/Camera/IMG_3.jpg", b"short", modified=1_770_000_000)
    phone.import_from_phone(_scan(library), ["camera"])
    fake.put("DCIM/Camera/IMG_1.jpg", b"same", modified=1_770_003_600)
    fake.put("DCIM/Camera/IMG_2.jpg", b"EDITED", modified=1_770_005_001)
    fake.put("DCIM/Camera/IMG_3.jpg", b"longer than before", modified=1_770_000_000)
    (fake.files / STORAGE).rename(fake.files / "Εσωτερικός χώρος")

    assert _new(_scan(library)) == {"camera": ["IMG_2.jpg", "IMG_3.jpg"]}


def test_photos_the_library_already_has_are_recognised(fake: FakePhone, library: Path) -> None:
    fake.put("DCIM/Camera/IMG_20260101_101010.jpg", b"the same photo")
    (library / "2026" / "01").mkdir(parents=True)
    (library / "2026" / "01" / "holiday.jpg").write_bytes(b"the same photo")

    result = phone.import_from_phone(_scan(library), ["camera"])

    assert (result.imported, result.already_in_library) == (0, 1)
    assert _files(library) == ["2026/01/holiday.jpg"]
    assert _new(_scan(library)) == {}


def test_batches_keep_a_raw_and_its_jpg_together(
    fake: FakePhone, library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(1, 5):
        fake.put(f"DCIM/Camera/IMG_2026010{i}_101010.jpg", b"j" * 50 + str(i).encode())
        fake.put(f"DCIM/Camera/IMG_2026010{i}_101010.dng", b"d" * 50 + str(i).encode())
    monkeypatch.setattr(phone, "_BATCH_BYTES", 60)
    batches = list(phone._make_batches([("{year}", _scan(library).groups[0].new)], library, 60))

    assert [len({Path(f.path).stem for f in b.files}) for b in batches] == [1, 1, 1, 1]
    result = phone.import_from_phone(_scan(library), ["camera"])
    assert result.imported == 8
    assert index.verify(library).corrupted == 0


# --- When the phone misbehaves -------------------------------------------------------------


def test_the_folder_list_is_read_again_once_not_for_every_file(
    fake: FakePhone, library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(phone, "_SLOW_SECONDS", 0.4)
    _camera(fake, 9)
    scan = _scan(library)
    fake.set("forgetful")  # a new photo was taken
    fake.forget_calls()

    result = phone.import_from_phone(scan, ["camera"])

    assert result.imported == 9
    assert len(fake.calls("list")) == 1


def test_a_phone_that_is_simply_slow_is_not_asked_for_lists_all_the_time(
    fake: FakePhone, library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(phone, "_SLOW_SECONDS", 0.4)
    _camera(fake, 8)
    scan = _scan(library)
    fake.set("slow")
    fake.forget_calls()

    assert phone.import_from_phone(scan, ["camera"]).imported == 8
    assert len(fake.calls("list")) == 1


def test_a_file_that_arrives_incomplete_is_not_imported(fake: FakePhone, library: Path) -> None:
    _camera(fake, 2)
    fake.put("DCIM/Camera/cut.jpg", b"0123456789")
    fake.set("cutting")

    result = phone.import_from_phone(_scan(library), ["camera"])

    assert result.imported == 2
    assert list(result.failed) == [f"{STORAGE}/DCIM/Camera/cut.jpg"]
    assert "3 of 10 bytes" in result.failed[f"{STORAGE}/DCIM/Camera/cut.jpg"]
    assert _staged(fake) == []  # nothing stays on this computer when the import got to the end
    fake.clear("cutting")
    assert _new(_scan(library)) == {"camera": ["cut.jpg"]}
    assert phone.import_from_phone(_scan(library), ["camera"]).imported == 1


def test_unplugging_midway_keeps_what_arrived_and_continues_later(
    fake: FakePhone, library: Path
) -> None:
    _camera(fake, 12)
    scan = _scan(library)
    fake.set("leaving", "4")

    result = phone.import_from_phone(scan, ["camera"])

    assert result.imported == 4
    assert result.stopped is not None
    assert "continues where it stopped" in result.stopped
    fake.clear("unplugged")
    fake.forget_calls()
    assert phone.import_from_phone(_scan(library), ["camera"]).imported == 8
    assert len(fake.calls("copy")) == 8
    assert len(_files(library)) == 12


def test_a_silent_phone_ends_the_import_soon(
    fake: FakePhone, library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(phone, "_PATIENCE", 0.6)
    _camera(fake, 6)
    scan = _scan(library)
    fake.set("silent")

    result = phone.import_from_phone(scan, ["camera"])

    assert result.stopped is not None
    assert len(fake.calls("copy")) == 1
    assert _files(library) == []
    assert _staged(fake) == []


def test_cancelling_keeps_the_copied_files_for_the_next_time(
    fake: FakePhone, library: Path
) -> None:
    _camera(fake, 10)
    token = Token(after=4)

    result = phone.import_from_phone(_scan(library), ["camera"], reporter=token, is_cancelled=token)

    assert result.cancelled
    assert result.imported == 0
    assert len(_staged(fake)) == 4
    fake.forget_calls()
    assert phone.import_from_phone(_scan(library), ["camera"]).imported == 10
    assert len(fake.calls("copy")) == 6
    assert _staged(fake) == []


def test_old_copies_do_not_stay_on_this_computer_when_a_file_fails(
    fake: FakePhone, library: Path
) -> None:
    names = _camera(fake, 3)
    token = Token(after=3)
    phone.import_from_phone(_scan(library), ["camera"], reporter=token, is_cancelled=token)
    assert len(_staged(fake)) == 3
    (fake.files / STORAGE / "DCIM" / "Camera" / names[0]).unlink()  # so its copy isn't needed
    fake.put("DCIM/Camera/cut.jpg", b"0123456789")
    fake.set("cutting")

    result = phone.import_from_phone(_scan(library), ["camera"])

    assert (result.imported, len(result.failed)) == (2, 1)
    assert _staged(fake) == []


def test_cancelling_returns_at_once_and_does_not_cut_the_phone_off(
    fake: FakePhone, library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _camera(fake, 5)
    scan = _scan(library)
    fake.set("slow")
    killed: list[object] = []
    monkeypatch.setattr(phone.subprocess.Popen, "kill", killed.append)

    class DuringTheSecondCopy:
        def is_cancelled(self) -> bool:
            return len(fake.calls("copy")) >= 2

    result = phone.import_from_phone(scan, ["camera"], is_cancelled=DuringTheSecondCopy())

    assert result.cancelled
    assert killed == []
    assert len(fake.calls("finished")) == 1  # the second one is still running...
    fake.clear("slow")
    assert phone.import_from_phone(_scan(library), ["camera"]).imported == 5
    calls = (fake.root / "calls").read_text().splitlines()
    second = [i for i, line in enumerate(calls) if line.startswith("finished")][1]
    assert calls[second + 1].startswith("mount")  # ...and the next call waited for it


def test_a_half_copied_leftover_is_not_trusted(fake: FakePhone, library: Path) -> None:
    names = _camera(fake, 2)
    token = Token(after=1)
    phone.import_from_phone(_scan(library), ["camera"], reporter=token, is_cancelled=token)
    (staged,) = _staged(fake)
    staged.write_bytes(b"x" * staged.stat().st_size)  # right size, but never finished

    phone.import_from_phone(_scan(library), ["camera"])

    assert (library / "2026" / "01" / names[0]).read_bytes().startswith(b"content of")


def test_a_full_computer_is_noticed_before_copying(
    fake: FakePhone, library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _camera(fake, 1)
    scan = _scan(library)
    full = shutil.disk_usage(library)._replace(free=1_000_000)
    monkeypatch.setattr(phone.shutil, "disk_usage", lambda _path: full)

    with pytest.raises(phone.PhoneError, match="almost full"):
        phone.import_from_phone(scan, ["camera"])
    assert fake.calls("copy") == []


def test_a_file_the_library_could_not_take_is_offered_again(
    fake: FakePhone, library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = _camera(fake, 3)
    real = importer.copy_verified

    def flaky(src: Path, *args: object, **options: object) -> object:
        if src.name == names[1]:
            raise OSError("write error")
        return real(src, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(importer, "copy_verified", flaky)
        result = phone.import_from_phone(_scan(library), ["camera"])

    assert result.imported == 2
    assert [Path(p).name for p in result.failed] == [names[1]]
    assert _new(_scan(library)) == {"camera": [names[1]]}


def test_a_library_problem_stops_the_copying_too(
    fake: FakePhone, library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _camera(fake, 5)

    def broken(*_args: object, **_options: object) -> None:
        raise OSError("the drive is gone")

    monkeypatch.setattr(phone, "plan_import", broken)
    with pytest.raises(OSError, match="the drive is gone"):
        phone.import_from_phone(_scan(library), ["camera"])


# --- With the real program -----------------------------------------------------------------


@pytest.mark.skipif(shutil.which("gio") is None, reason="gio is not installed")
def test_the_real_program_lists_and_copies(tmp_path: Path, library: Path) -> None:
    root = tmp_path / "a phone"
    photo = root / "Storage" / "DCIM" / "Camera" / "Ελλάδα #1;%=.jpg"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"real")
    connected = phone.Phone("Folder", root.as_uri())

    scan = phone.scan_phone(connected, library)
    result = phone.import_from_phone(scan, ["camera"], staging=tmp_path / "staging")

    assert result.imported == 1
    assert Path(_files(library)[0]).name == photo.name
    assert phone.scan_phone(connected, library).groups[0].imported_before == 1


# --- Command line --------------------------------------------------------------------------


def test_command_line_shows_first_and_copies_with_execute(fake: FakePhone, library: Path) -> None:
    fake.put("DCIM/Camera/IMG_20260214_120000.jpg")
    fake.put("Pictures/Viber/IMG-a-V.jpg")
    run = CliRunner()

    shown = run.invoke(app, ["import-phone", str(library)])
    assert shown.exit_code == 0
    assert "DRY RUN" in shown.output
    assert _files(library) == []

    assert run.invoke(app, ["import-phone", str(library), "--execute"]).exit_code == 0
    assert _files(library) == ["2026/02/IMG_20260214_120000.jpg"]
    assert "Nothing new" in run.invoke(app, ["import-phone", str(library)]).output

    chats = run.invoke(app, ["import-phone", str(library), "--only", "viber", "--execute"])
    assert chats.exit_code == 0
    assert "Chats/Viber/2026/IMG-a-V.jpg" in _files(library)


def test_command_line_explains_problems(fake: FakePhone, library: Path) -> None:
    run = CliRunner()
    wrong = run.invoke(app, ["import-phone", str(library), "--only", "wasap"])
    assert wrong.exit_code == 1
    assert "whatsapp" in wrong.output
    fake.set("locked")
    locked = run.invoke(app, ["import-phone", str(library)])
    assert locked.exit_code == 1
    assert "Unlock it" in " ".join(locked.output.split())
    fake.set("unplugged")
    assert run.invoke(app, ["import-phone", str(library)]).exit_code == 1
