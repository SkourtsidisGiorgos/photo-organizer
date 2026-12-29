"""A folder inside the library, such as one year, is not a library of its own.

With a trash of its own, the library would not know what was deleted there, and the next sync would
bring the photos back from the other drive.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from PIL import Image

from photorganizer.core import (
    clean,
    importer,
    index,
    library,
    remove,
    sync,
    thumbnails,
    trash,
)
from photorganizer.core.library import PartOfLibraryError
from photorganizer.events import NULL_REPORTER
from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.views.gallery import GalleryView
from photorganizer.gui.views.settings import SettingsKey, SettingsStore


@pytest.fixture
def drives(tmp_path: Path) -> tuple[Path, Path]:
    roots = tmp_path / "A" / "photos", tmp_path / "B" / "photos"
    for root in roots:
        (root / "2024" / "05").mkdir(parents=True)
        for i in range(3):
            Image.new("RGB", (60, 40), (i * 60, 80, 90)).save(root / "2024" / "05" / f"{i}.jpg")
        library.identify(root)
        index.update(root)
    sync.compare(*roots)
    return roots


def _names(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "2024" / "05").iterdir())


def _deletions(part: Path) -> dict[str, Callable[[Path], object]]:
    def in_a_session(photo: Path) -> None:
        with trash.TrashSession(part, "clean-blur") as session:
            session.send(photo)

    return {
        "gallery": lambda photo: remove.delete_selected(part, [photo]),
        "clean": lambda photo: clean._apply_deletions(
            part, "clean-blur", [(photo, 1)], delete=True, reporter=NULL_REPORTER, noun="photos"
        ),
        "duplicates": lambda photo: trash.trash(part, "dedupe", [photo]),
        "session": in_a_session,
    }


@pytest.mark.parametrize("way", list(_deletions(Path())))
def test_what_is_deleted_in_a_part_does_not_come_back(drives: tuple[Path, Path], way: str) -> None:
    a, b = drives
    _deletions(a / "2024")[way](a / "2024" / "05" / "0.jpg")
    assert not (a / "2024" / ".photorganizer").exists()
    diff = sync.compare(a, b)
    assert diff.counts["deleted_in_a"] == 1
    sync.execute(sync.plan(diff))
    assert _names(a) == ["1.jpg", "2.jpg"]


@pytest.mark.parametrize("other", ["", "2024"])
def test_both_drives_from_a_part(drives: tuple[Path, Path], other: str) -> None:
    a, b = drives
    photo = a / "2024" / "05" / "0.jpg"
    report = remove.delete_selected(a / "2024", [photo], other_root=b / other)
    assert _names(a) == _names(b) == ["1.jpg", "2.jpg"]
    assert remove.undo(report).restored == 2
    assert _names(a) == _names(b) == ["0.jpg", "1.jpg", "2.jpg"]


def test_the_trash_of_a_part_is_that_of_the_library(drives: tuple[Path, Path]) -> None:
    a = drives[0]
    part = a / "2024"
    trash.trash(a, "clean-blur", [part / "05" / "0.jpg"])
    trash.trash(a, "clean-blur", [part / "05" / "1.jpg"])
    assert trash.list_operations(part) == trash.list_operations(a) != []
    assert trash.trash_size(part) == trash.trash_size(a) > 0
    assert trash.undo(part).restored == 1
    assert _names(a) == ["1.jpg", "2.jpg"]
    assert trash.purge(part, older_than=timedelta(0)).purged_operations == 2


def test_a_trash_that_a_part_got_from_an_older_version_can_be_restored(
    drives: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    a = drives[0]
    part = a / "2024"
    with monkeypatch.context() as old:
        old.setattr(library, "home_of", lambda folder: folder)
        trash.trash(part, "clean-blur", [part / "05" / "0.jpg"])
    assert (part / ".photorganizer" / "trash").is_dir()
    assert library.find_root(part) == a
    assert len(trash.list_operations(part)) == 1
    assert trash.undo(part).restored == 1
    assert _names(a) == ["0.jpg", "1.jpg", "2.jpg"]


def test_a_job_in_a_part_can_be_undone_after_a_crash(drives: tuple[Path, Path]) -> None:
    a = drives[0]
    session = trash.TrashSession(a / "2024", "clean-blur")
    session.send(a / "2024" / "05" / "0.jpg")  # and the program is gone before it could finish
    assert _names(a) == ["1.jpg", "2.jpg"]
    assert trash.undo(a).restored == 1
    assert _names(a) == ["0.jpg", "1.jpg", "2.jpg"]


def test_looking_at_a_part_leaves_nothing_there(drives: tuple[Path, Path]) -> None:
    a = drives[0]
    photo = a / "2024" / "05" / "0.jpg"
    assert thumbnails.cache_dir_for(a / "2024") == thumbnails.cache_dir_for(a)
    find = index.digest_lookup(a / "2024")
    assert find(photo) == index.checksum(photo)
    assert not (a / "2024" / ".photorganizer").exists()


def test_a_part_can_not_become_a_library(drives: tuple[Path, Path], tmp_path: Path) -> None:
    a, b = drives
    (tmp_path / "card").mkdir()
    for job in (
        lambda: library.identify(a / "2024"),
        lambda: index.update(a / "2024"),
        lambda: index.verify(a / "2024"),
        lambda: sync.compare(a / "2024", b / "2024"),
        lambda: importer.execute_import(importer.plan_import(tmp_path / "card", a / "2024")),
    ):
        with pytest.raises(PartOfLibraryError, match=r"Choose the whole library instead: .*photos"):
            job()
    assert not (a / "2024" / ".photorganizer").exists()


def test_small_pictures_alone_do_not_make_a_library(tmp_path: Path) -> None:
    """Whoever looks at a whole new drive first can still make a library in a folder on it."""
    drive = tmp_path / "NEW"
    (drive / "photos").mkdir(parents=True)
    thumbnails.cache_dir_for(drive).mkdir(parents=True)
    assert library.find_root(drive) is None
    library.identify(drive / "photos")
    assert library.find_root(drive / "photos") == drive / "photos"


def test_the_other_drive_is_known_for_a_part_and_with_a_slash(
    drives: tuple[Path, Path], tmp_path: Path
) -> None:
    a, b = drives
    store = SettingsStore(tmp_path / "settings.json")
    assert store.synced_partner(str(a)) == ""
    store.set(SettingsKey.LAST_SYNC_ROOT_A, f"{a}/")
    store.set(SettingsKey.LAST_SYNC_ROOT_B, str(b))
    assert store.synced_partner(str(a)) == store.synced_partner(f"{a}/") == str(b)
    assert store.synced_partner(str(a / "2024")) == str(b)
    assert store.synced_partner(str(b)) == f"{a}/"
    assert store.synced_partner("") == store.synced_partner(str(tmp_path)) == ""
    store.set(SettingsKey.LAST_SYNC_ROOT_B, str(a))
    assert store.synced_partner(str(a)) == ""


def test_the_gallery_deletes_from_both_drives_in_a_part(
    qtbot, drives: tuple[Path, Path], tmp_path: Path
) -> None:
    a, b = drives
    store = SettingsStore(tmp_path / "settings.json")
    store.set(SettingsKey.LAST_SYNC_ROOT_A, str(a))
    store.set(SettingsKey.LAST_SYNC_ROOT_B, str(b))
    window = MainWindow(QtLogHandler())
    qtbot.addWidget(window.window)
    view = GalleryView(window, store)
    qtbot.addWidget(view.widget)
    view.confirm_delete = lambda _count, other, _note: other == b
    view.root_edit.setText(str(a / "2024"))
    with qtbot.waitSignal(view.signals.tree_loaded, timeout=10000):
        view._on_load()
    with qtbot.waitSignal(view.signals.entries_loaded, timeout=10000):
        view.tree.setCurrentItem(view.tree.topLevelItem(0))
    view.list_view.selectAll()
    assert len(view.selected_entries()) == 3
    view._on_delete()
    qtbot.waitUntil(lambda: view._delete_worker is None and view._last_delete is not None)
    assert _names(a) == _names(b) == []
    assert not (a / "2024" / ".photorganizer").exists()
