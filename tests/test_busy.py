"""Two jobs on one library: the second one waits a moment, and then says who is in the way."""

from __future__ import annotations

import contextlib
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextvars import copy_context
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from photorganizer.core import (
    backup,
    busy,
    clean,
    convert,
    dedupe,
    disks,
    importer,
    index,
    library,
    phone,
    phone_space,
    plugged,
    remove,
    similar,
    sync,
    trash,
)
from photorganizer.core.busy import LibraryBusyError, one_at_a_time, working_on
from photorganizer.core.organizer import Organizer
from photorganizer.events import NULL_REPORTER


@pytest.fixture(autouse=True)
def _no_patience(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(busy, "_PATIENCE", 0.0)


@pytest.fixture
def drives(tmp_path: Path) -> tuple[Path, Path]:
    """The same six photos on two drives, each of them twice: in ``x`` and in ``y``."""
    roots = tmp_path / "A" / "photos", tmp_path / "B" / "photos"
    for root in roots:
        for folder in ("x", "y"):
            (root / folder).mkdir(parents=True)
            for i in range(6):
                (root / folder / f"{i}.jpg").write_bytes(f"photo {i} ".encode() * 2000)
        library.identify(root)
        index.update(root)
    return roots


@contextlib.contextmanager
def _other_job(what: str, *folders: Path) -> Iterator[None]:
    """Another job, in a thread of its own, that has ``folders`` until the block ends."""
    started, finish = threading.Event(), threading.Event()

    def run() -> None:
        with working_on(what, *folders):
            started.set()
            finish.wait(20)

    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(5)
    try:
        yield
    finally:
        finish.set()
        thread.join()


def _names(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for d in ("x", "y") for p in (root / d).iterdir()}


# --- The lock itself -----------------------------------------------------------------------------


def test_the_second_job_hears_who_is_in_the_way(drives: tuple[Path, Path]) -> None:
    a, b = drives
    with working_on("a comparison of the drives", a):  # an older job isn't the answer
        pass
    message = r"photos is in use by a backup\. Nothing was changed"
    with (
        _other_job("a backup", a, b),
        pytest.raises(LibraryBusyError, match=message),
        working_on("an import", a),
    ):
        pytest.fail("two jobs at once")
    with working_on("an import", a):
        pass


def test_a_folder_inside_the_library_counts_as_the_library(drives: tuple[Path, Path]) -> None:
    a, b = drives
    with _other_job("a backup", a / "x"):
        with pytest.raises(LibraryBusyError), working_on("a sync", a / "y"):
            pass
        with working_on("a sync", b):  # the other drive is free
            pass


def test_a_link_to_the_library_counts_as_the_library(
    drives: tuple[Path, Path], tmp_path: Path
) -> None:
    link = tmp_path / "link"
    link.symlink_to(drives[0])
    with (
        _other_job("a backup", drives[0]),
        pytest.raises(LibraryBusyError),
        working_on("a sync", link),
    ):
        pass


def test_nothing_stays_locked_if_one_of_two_drives_is_busy(drives: tuple[Path, Path]) -> None:
    a, b = drives
    for busy_one, free_one in ((a, b), (b, a)):
        with _other_job("a backup", busy_one):
            with pytest.raises(LibraryBusyError), working_on("a sync", a, b):
                pass
            with _other_job("an import", free_one):
                pass


def test_a_job_made_of_smaller_jobs_does_not_block_itself(drives: tuple[Path, Path]) -> None:
    a, b = drives
    seen: list[str] = []

    @one_at_a_time("a sync", "root")
    def small(root: Path) -> None:
        seen.append(root.parent.name)

    with working_on("a backup", a):
        small(a)
        small(b)
        thread = threading.Thread(target=copy_context().run, args=(small, a))
        thread.start()
        thread.join()
        with _other_job("an import", b):  # given back when the small job ended
            pass
        with pytest.raises(LibraryBusyError):
            _as_another_job(lambda: small(a))
    assert seen == ["A", "B", "A"]


def _as_another_job(job: Callable[[], object]) -> None:
    """Run ``job`` in a thread that doesn't belong to the running job, and raise what it raised."""
    raised: list[BaseException] = []

    def run() -> None:
        try:
            job()
        except BaseException as exc:
            raised.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    if raised:
        raise raised[0]


def test_the_lock_is_free_after_an_error(drives: tuple[Path, Path]) -> None:
    with pytest.raises(ZeroDivisionError), working_on("a backup", drives[0]):
        raise ZeroDivisionError
    with _other_job("an import", drives[0]):
        pass


def test_a_job_that_is_about_to_finish_is_waited_for(
    drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(busy, "_PATIENCE", 20.0)
    waiting = threading.Event()
    monkeypatch.setattr(busy.time, "sleep", lambda _s: waiting.set())
    order: list[str] = []

    def second() -> None:
        with working_on("a sync", drives[0]):
            order.append("second")

    with working_on("a backup", drives[0]):
        thread = threading.Thread(target=second)
        thread.start()
        assert waiting.wait(5)
        order.append("first")
    thread.join(10)
    assert order == ["first", "second"]


def test_another_program_counts_and_a_crash_frees_the_library(drives: tuple[Path, Path]) -> None:
    code = (
        "import sys, time; from pathlib import Path\n"
        "from photorganizer.core.busy import working_on\n"
        "with working_on('a sync', Path(sys.argv[1])):\n"
        "    print('ready', flush=True); time.sleep(60)\n"
    )
    other = subprocess.Popen(
        [sys.executable, "-c", code, str(drives[0])], stdout=subprocess.PIPE, text=True
    )
    try:
        assert other.stdout is not None
        assert other.stdout.readline() == "ready\n"
        in_use = pytest.raises(LibraryBusyError, match="in use by a sync")
        with in_use, working_on("an import", drives[0]):
            pass
    finally:
        other.kill()
        other.communicate()
    with working_on("an import", drives[0]):
        pass


def test_nothing_is_written_to_the_drive(tmp_path: Path) -> None:
    """An open file there would keep the drive from being removed."""
    folder = tmp_path / "photos"
    folder.mkdir()
    with working_on("a sync", folder):
        assert list(folder.iterdir()) == []


def test_jobs_run_without_a_place_for_locks(
    drives: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "file").touch()
    monkeypatch.setattr(busy, "default_log_dir", lambda: tmp_path / "file" / "logs")
    with working_on("a sync", *drives):
        pass


def test_arguments_can_be_given_by_name_or_left_out(drives: tuple[Path, Path]) -> None:
    a, b = drives

    @one_at_a_time("a deletion", "root", "other")
    def job(root: Path, *, other: Path | None = None) -> str:
        """What it does."""
        return "done"

    assert job.__name__ == "job"
    assert job.__doc__ == "What it does."
    with _other_job("a backup", b):
        assert job(a) == job(root=a, other=None) == "done"
        with pytest.raises(LibraryBusyError):
            job(a, other=b)


# --- Every job that changes a library ------------------------------------------------------------


def _too_early() -> Iterator[Any]:
    """What a review looks at first. That only counts under the lock."""
    pytest.fail("looked at the files before it had the library")
    yield


def _jobs(a: Path, b: Path) -> dict[str, Callable[[], Any]]:
    photo = a / "x" / "0.jpg"
    empty_plan = sync.SyncPlan(mode="additive", root_a=a, root_b=b)
    pictures = phone.PhoneScan(phone.Phone("Phone", "mtp://phone/"), a, [])
    space = phone_space.SpacePlan(phone.Phone("Phone", "mtp://phone/"), a, b, [])
    done = remove.RemoveReport(library=remove.DriveReport(a, operation_id="20260101-000000-x"))
    return {
        "delete": lambda: remove.delete_selected(a, [photo]),
        "delete on the other drive": lambda: remove.delete_selected(b, [], other_root=a),
        "undo": lambda: remove.undo(done),
        "undo one operation": lambda: trash.undo(a),
        "trash": lambda: trash.trash(a, "dedupe", [photo]),
        "resume": lambda: trash.resume(a, "20260101-000000-x"),
        "empty the trash": lambda: trash.purge(a, older_than=timedelta(0)),
        "duplicates": lambda: dedupe.delete_reviewed(a, [], []),
        "duplicates in the terminal": lambda: dedupe.apply_review(a, [], []),
        "all duplicates": lambda: dedupe.Dedupe(a).apply([], delete=True),
        "similar": lambda: similar.delete_reviewed(a, _too_early(), []),
        "pairs": lambda: clean.delete_pairs(a, _too_early()),
        "blurry in the terminal": lambda: clean._apply_deletions(
            a, "clean-blur", [(photo, 1)], delete=True, reporter=NULL_REPORTER, noun="photos"
        ),
        "convert": lambda: convert.convert_raw_to_jpg(b, a),
        "organize into it": lambda: Organizer(b, a).execute([]),
        "organize out of it": lambda: Organizer(a, b).execute([]),
        "import": lambda: importer.execute_import(importer.plan_import(b, a)),
        "import from the phone": lambda: phone.import_from_phone(pictures, []),
        "free phone space": lambda: phone_space.free_space(space, []),
        "compare": lambda: sync.compare(b, a),
        "sync": lambda: sync.execute(empty_plan),
        "check": lambda: index.verify(a),
        "backup": lambda: backup.back_up(b, a, groups=[]),
    }


@pytest.mark.parametrize("name", list(_jobs(Path(), Path())))
def test_a_job_does_not_start_while_another_one_runs(
    drives: tuple[Path, Path], name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: False)
    a, b = drives
    before = _names(a), _names(b)
    with _other_job("a backup", a), pytest.raises(LibraryBusyError, match="a backup"):
        _jobs(a, b)[name]()
    assert (_names(a), _names(b)) == before


def test_looking_and_trying_out_go_on(drives: tuple[Path, Path]) -> None:
    a, b = drives
    with _other_job("a backup", a, b):
        index.update(a)
        assert dedupe.Dedupe(a).apply(dedupe.Dedupe(a).find()).processed == 6
        assert importer.plan_import(a / "x", b).new_items == []
        assert Organizer(a, b, dry_run=True).execute().failed == 0


def test_a_compare_reads_both_drives_at_once_under_one_lock(
    drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(disks, "on_same_disk", lambda _a, _b: False)
    diff = sync.compare(*drives, deep_verify=True)  # its two threads check for damage
    assert diff.is_identical


def test_a_drive_in_use_is_not_taken_out(
    drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    a = drives[0]
    monkeypatch.setattr(plugged, "_mount_folder", lambda _f: a.parent)
    monkeypatch.setattr(plugged.udisks, "everything", lambda: pytest.fail("began to close it"))
    with _other_job("an import", a):
        result = plugged.take_out(a)
    assert not result.safe
    assert "in use by an import" in result.problem


# --- What went wrong without it ------------------------------------------------------------------


def test_emptying_the_trash_during_an_undo_loses_nothing(
    drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = drives[0]
    photos = sorted((root / "x").iterdir())
    deleted = remove.delete_selected(root, photos)
    real, tried = trash._restore_entry, []

    def empty_the_trash_too(*args: Any) -> None:
        real(*args)
        if not tried:
            tried.append(True)
            with pytest.raises(LibraryBusyError):
                _as_another_job(lambda: trash.purge(root, older_than=timedelta(0)))

    monkeypatch.setattr(trash, "_restore_entry", empty_the_trash_too)
    assert remove.undo(deleted).restored == 6
    assert sorted((root / "x").iterdir()) == photos


def test_two_reviews_that_keep_each_others_copy_leave_one(
    drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One review keeps ``x`` and the other keeps ``y``. Whoever is second finds its copy gone."""
    monkeypatch.setattr(busy, "_PATIENCE", 20.0)
    a, b = drives
    groups = dedupe.Dedupe(a).enrich(dedupe.Dedupe(a).find())
    assert len(groups) == 6

    def keeping(folder: str) -> Callable[[], object]:
        kept = [
            dedupe.GroupSelection.keeping_only(
                next(i for i, m in enumerate(g.members) if m.path.parent.name == folder)
            )
            for g in groups
        ]
        return lambda: dedupe.delete_reviewed(a, groups, kept, other_root=b)

    real, second = trash._send_entry, threading.Thread(target=keeping("y"))

    def start_the_second(*args: Any) -> None:
        if second.ident is None:
            second.start()
        real(*args)

    monkeypatch.setattr(trash, "_send_entry", start_the_second)
    keeping("x")()
    second.join(30)
    for root in (a, b):
        assert _names(root) == {f"x/{i}.jpg" for i in range(6)}


def test_duplicates_stay_if_the_one_to_keep_is_gone_by_now(drives: tuple[Path, Path]) -> None:
    root = drives[0]
    engine = dedupe.Dedupe(root)
    groups = engine.find()
    groups[0].keep.path.unlink()
    result = engine.apply(groups, delete=True)
    assert result.processed == 5
    assert {name.rpartition("/")[2] for name in _names(root)} == {f"{i}.jpg" for i in range(6)}


def test_the_index_is_free_while_files_are_being_read(
    drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Held during a long read, it stopped an import with "database is locked"."""
    root = drives[0]
    for i in range(4):
        (root / "x" / f"new {i}.jpg").write_bytes(b"new" * (i + 1))
    entry = index.entry_lookup(root)(root / "x" / "0.jpg")
    assert entry is not None
    real, wrote = index._hash_file, []

    def write_meanwhile(path: Path, *args: Any) -> bytes:
        with index.IndexDB(root) as db:
            db._require_conn().execute("PRAGMA busy_timeout = 0")
            db.upsert(entry)
            db.commit()
        wrote.append(path.name)
        return real(path, *args)

    monkeypatch.setattr(index, "_hash_file", write_meanwhile)
    assert index.update(root).added == 4
    assert index.verify(root).verified == 16
    assert len(wrote) == 20
    assert index.status(root).indexed_files == 16


def test_the_index_is_saved_as_it_goes(
    drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first index of a large library takes hours. A crash must not cost all of it."""
    monkeypatch.setattr(index, "_BATCH_SIZE", 2)
    root = drives[0]
    (root / ".photorganizer" / "index.sqlite3").unlink()
    real, saved = index._hash_file, []

    def look(path: Path, *args: Any) -> bytes:
        saved.append(index.status(root).indexed_files)
        return real(path, *args)

    monkeypatch.setattr(index, "_hash_file", look)
    index.update(root)
    assert saved == [0, 0, 2, 2, 4, 4, 6, 6, 8, 8, 10, 10]


def test_an_entry_is_written_only_once(drives: tuple[Path, Path]) -> None:
    root = drives[0]
    entry = index.entry_lookup(root)(root / "x" / "0.jpg")
    assert entry is not None
    with index.IndexDB(root) as db:
        db.upsert_later(entry)
        db.commit()
        db.remove(entry.relative_path)
        db.commit()
    assert index.entry_lookup(root)(root / "x" / "0.jpg") is None
