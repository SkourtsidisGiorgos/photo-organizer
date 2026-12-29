"""Measuring the sharpness of pictures once, and remembering it."""

from __future__ import annotations

import contextlib
import logging
import shutil
import sqlite3
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from photorganizer.core import clean, index, library, sharpness
from photorganizer.events import NULL_REPORTER, NullProgressReporter

_FILE = Path(".photorganizer") / "sharpness.sqlite3"


def _picture(path: Path, seed: int, *, flat: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    dots = np.random.default_rng(seed).integers(0, 256, (90, 120, 3), dtype=np.uint8)
    if flat:
        dots = np.full_like(dots, seed * 20)
    Image.fromarray(dots).save(path, "JPEG", quality=90)
    return path


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "lib"
    for i in range(6):
        _picture(root / "2026" / f"{i}.jpg", i, flat=i % 2 == 0)
    library.identify(root)
    index.update(root)
    return root


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """The pictures that were measured, and not just remembered."""
    seen: list[bytes] = []
    real = sharpness.measure

    def measure(data: bytes) -> float | None:
        seen.append(data)
        return real(data)

    monkeypatch.setattr(sharpness, "measure", measure)
    return seen


def _blurry(folder: Path) -> list[tuple[str, float]]:
    return [(c.path.name, c.score) for c in clean.find_blurry_images(folder)]


def test_the_measure_is_the_variance_of_the_laplacian(tmp_path: Path) -> None:
    path = _picture(tmp_path / "a.jpg", 1)
    grey = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    assert sharpness.measure(path.read_bytes()) == float(cv2.Laplacian(grey, cv2.CV_64F).var())
    assert sharpness.measure(b"") is None
    assert sharpness.measure(b"not a picture") is None


def test_the_second_search_reads_nothing(
    root: Path, measured: list[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _blurry(root)
    assert [name for name, _score in first] == ["0.jpg", "2.jpg", "4.jpg"]
    assert len(measured) == 6

    def no_reading(path: Path) -> bytes:
        raise AssertionError(path)

    monkeypatch.setattr(Path, "read_bytes", no_reading)
    assert _blurry(root) == first
    assert len(measured) == 6


def test_another_limit_uses_what_is_known(root: Path, measured: list[bytes]) -> None:
    _blurry(root)
    assert len(clean.find_blurry_images(root, threshold=1e9)) == 6
    assert len(measured) == 6


def test_only_new_and_changed_pictures_are_measured(root: Path, measured: list[bytes]) -> None:
    _blurry(root)
    measured.clear()
    new = _picture(root / "2026" / "new.jpg", 9, flat=True)
    changed = _picture(root / "2026" / "0.jpg", 8)
    (root / "2026" / "2.jpg").rename(root / "moved.jpg")
    names = [name for name, _score in _blurry(root)]
    assert sorted(names) == ["4.jpg", "moved.jpg", "new.jpg"]
    # Not in the index yet, so they are read; the moved one is only recognised by its checksum.
    assert {new.read_bytes(), changed.read_bytes()} <= set(measured)
    index.update(root)
    measured.clear()
    _blurry(root)
    assert measured == []


def test_what_was_measured_before_a_stop_is_kept(root: Path, measured: list[bytes]) -> None:
    class StopAfterTwo:
        asked = 0

        def is_cancelled(self) -> bool:
            self.asked += 1
            return self.asked > 2

    clean.find_blurry_images(root, is_cancelled=StopAfterTwo())
    assert len(measured) == 2
    _blurry(root)
    assert len(measured) == 6


def test_a_folder_of_the_library_shares_the_memory(root: Path, measured: list[bytes]) -> None:
    _blurry(root / "2026")
    assert (root / _FILE).is_file()
    assert not (root / "2026" / ".photorganizer").exists()
    _blurry(root)
    assert len(measured) == 6


def test_an_ordinary_folder_is_left_as_it_was(tmp_path: Path) -> None:
    _picture(tmp_path / "x" / "a.jpg", 1, flat=True)
    assert [name for name, _score in _blurry(tmp_path / "x")] == ["a.jpg"]
    assert [p.name for p in (tmp_path / "x").iterdir()] == ["a.jpg"]


def test_a_broken_picture_is_tried_once(root: Path, measured: list[bytes]) -> None:
    (root / "broken.jpg").write_bytes(b"no picture")
    index.update(root)
    before = [name for name, _score in _blurry(root)]
    assert "broken.jpg" not in before
    measured.clear()
    assert [name for name, _score in _blurry(root)] == before
    assert measured == []


@pytest.mark.parametrize("damage", ["garbage", "other version"])
def test_a_damaged_or_old_memory_is_made_again(
    root: Path, measured: list[bytes], damage: str
) -> None:
    first = _blurry(root)
    if damage == "garbage":
        (root / _FILE).write_bytes(b"garbage" * 300)
    else:
        with sqlite3.connect(root / _FILE) as db:
            db.execute("UPDATE sharpness SET score = 0")
            db.execute("PRAGMA user_version = 99")
        db.close()
    assert _blurry(root) == first
    assert len(measured) == 12
    assert _blurry(root) == first
    assert len(measured) == 12


def test_a_search_works_when_nothing_can_be_remembered(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    first = _blurry(root)
    (root / _FILE).unlink()
    (root / _FILE).mkdir()
    with caplog.at_level(logging.WARNING):
        assert _blurry(root) == first
    assert "can't be remembered" in caplog.text


def test_two_searches_at_once_do_not_fail(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _blurry(root)
    (root / _FILE).unlink()
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda path: real(path, timeout=0.05))
    memory = sharpness._Memory(root)
    other = real(root / _FILE)
    other.execute("BEGIN IMMEDIATE")
    memory.add(b"x", 1.0)
    memory.save()  # the other one is writing: not saved, but no error either
    memory.close()
    other.rollback()
    other.close()
    assert _blurry(root) == first


def test_an_unplugged_drive_stops_the_search(root: Path) -> None:
    files = sorted((root / "2026").glob("*.jpg"))

    class Unplug:
        def is_cancelled(self) -> bool:
            if root.exists():
                shutil.rmtree(root)
            return False

    with pytest.raises(OSError, match="The folder is gone"):
        list(sharpness.scores(root, files, NULL_REPORTER, Unplug()))


def test_a_file_that_vanished_is_skipped_and_the_order_stays(root: Path) -> None:
    files = sorted((root / "2026").glob("*.jpg"))
    sharpness_of = [p for p, _s in sharpness.scores(root, files, NULL_REPORTER, index._null_token)]
    assert sharpness_of == files
    files[1].unlink()
    (root / _FILE).unlink()
    seen: list[Path] = []

    class Count(NullProgressReporter):
        def on_file(self, path: Path, size: int) -> None:
            seen.append(path)

    found = [p for p, _s in sharpness.scores(root, files, Count(), index._null_token)]
    assert found == [files[0], *files[2:]]
    assert seen == files  # the progress bar gets to its end


def test_a_long_search_saves_as_it_goes(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A crash or a power cut must not cost half an hour of reading."""
    monkeypatch.setattr(sharpness, "_SAVE_EVERY", 2)
    files = sorted((root / "2026").glob("*.jpg"))
    search = sharpness.scores(root, files, NULL_REPORTER, index._null_token)
    for _ in range(3):
        next(search)
    with contextlib.closing(sqlite3.connect(root / _FILE)) as db:
        assert db.execute("SELECT COUNT(*) FROM sharpness").fetchone()[0] == 2
    search.close()
