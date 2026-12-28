"""Finding pictures that look alike without being the same file."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import piexif
import pytest
from PIL import Image, ImageDraw, ImageFilter
from typer.testing import CliRunner

from photorganizer.cli.main import app
from photorganizer.core import dates, index, library, remove, similar
from photorganizer.core.dedupe import GroupSelection
from photorganizer.core.similar import COPIES, SERIES, SimilarReport, find_similar


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "library").mkdir()
    return tmp_path / "library"


def scene(seed: int, *, shift: int = 0, size: tuple[int, int] = (800, 600)) -> Image.Image:
    """A picture with some shapes, always the same for one seed."""
    import random

    dice = random.Random(seed)
    img = Image.new("RGB", (800, 600), tuple(dice.randrange(60, 200) for _ in range(3)))
    draw = ImageDraw.Draw(img)
    for _ in range(12):
        x, y, w = dice.randrange(700), dice.randrange(500), dice.randrange(60, 300)
        colour = tuple(dice.randrange(256) for _ in range(3))
        draw.ellipse((x + shift, y, x + w + shift, y + w), fill=colour)
    return img if size == img.size else img.resize(size)


def save(img: Image.Image, path: Path, *, taken: datetime | None = None, quality: int = 92) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    options = {}
    if taken is not None:
        text = taken.strftime("%Y:%m:%d %H:%M:%S").encode()
        options["exif"] = piexif.dump({"Exif": {piexif.ExifIFD.DateTimeOriginal: text}})
    img.save(path, quality=quality, **options)
    return path


def _names(report: SimilarReport) -> list[tuple[str, list[str]]]:
    return [(g.note, [m.path.name for m in g.members]) for g in report.groups]


NOON = datetime(2026, 2, 3, 12, 0, 0)


def test_a_photo_and_its_small_copy(root: Path) -> None:
    save(scene(1), root / "2026" / "photo.jpg")
    save(scene(1, size=(400, 300)), root / "Chats" / "IMG-WA1.jpg", quality=50)
    save(scene(2), root / "2026" / "another.jpg")
    report = find_similar(root)
    assert _names(report) == [(COPIES, ["photo.jpg", "IMG-WA1.jpg"])]
    assert (report.pictures, report.unreadable, report.complete) == (3, 0, True)
    assert report.groups[0].suggested_keeper == 0
    assert report.groups[0].members[1].dimensions == (400, 300)
    assert similar.smaller_copies(report.groups[0]) == {1}


def test_a_series_has_the_sharpest_first(root: Path) -> None:
    for i in range(3):
        img = scene(1, shift=i * 6).filter(ImageFilter.GaussianBlur((2 - i) * 2))
        save(img, root / f"s{i}.jpg", taken=NOON.replace(second=i * 5))
    report = find_similar(root)
    note, names = _names(report)[0]
    assert (note, names[0], sorted(names)) == (SERIES, "s2.jpg", ["s0.jpg", "s1.jpg", "s2.jpg"])
    assert similar.smaller_copies(report.groups[0]) == set()


def test_one_view_at_another_time_is_no_series(root: Path) -> None:
    save(scene(1), root / "morning.jpg", taken=NOON.replace(hour=8))
    save(scene(1, shift=8), root / "noon.jpg", taken=NOON)
    save(scene(1, shift=16), root / "undated.jpg")
    assert find_similar(root).groups == []


def test_a_photo_in_a_series_brings_its_small_copy_along(root: Path) -> None:
    save(scene(1), root / "s0.jpg", taken=NOON)
    save(scene(1, shift=10).filter(ImageFilter.GaussianBlur(2)), root / "s1.jpg", taken=NOON)
    small = scene(1, shift=10).filter(ImageFilter.GaussianBlur(2)).resize((400, 300))
    save(small, root / "s1 small.jpg")
    report = find_similar(root)
    assert _names(report) == [(SERIES, ["s0.jpg", "s1.jpg", "s1 small.jpg"])]
    # It is a copy of s1, not of the best one. So it must not go just because s0 stays.
    assert similar.smaller_copies(report.groups[0]) == set()


def test_blank_and_differently_coloured_pictures_are_not_alike(root: Path) -> None:
    save(Image.new("RGB", (800, 600), (0, 0, 0)), root / "black.jpg")
    save(Image.new("RGB", (800, 600), (2, 2, 2)), root / "nearly black.jpg")
    first = scene(1)
    red, green, blue = first.split()
    save(first, root / "colours.jpg")
    save(Image.merge("RGB", (green, blue, red)), root / "swapped.jpg")
    save(scene(1).resize((800, 400)), root / "squashed.jpg")
    assert find_similar(root).groups == []


def test_a_black_and_white_version_is_another_picture(root: Path) -> None:
    save(scene(1), root / "colour.jpg")
    save(scene(1).convert("L").convert("RGB"), root / "grey.jpg")
    assert find_similar(root).groups == []


def test_nearly_blank_pages_are_not_alike(root: Path) -> None:
    for i, words in enumerate(["see you at five", "please call home"]):
        page = Image.linear_gradient("L").resize((800, 600)).point(lambda v: 235 + v // 16)
        ImageDraw.Draw(page).text((300, 300), words, fill=200)
        save(page.convert("RGB"), root / f"page{i}.jpg")
    assert find_similar(root).groups == []


def test_a_turned_photo_and_its_upright_copy(root: Path) -> None:
    upright = scene(1).rotate(90, expand=True)
    exif = piexif.dump({"0th": {piexif.ImageIFD.Orientation: 6}})
    path = root / "turned.jpg"
    upright.rotate(90, expand=True).save(path, quality=95, exif=exif)
    save(upright.resize((300, 400)), root / "copy.jpg")
    report = find_similar(root)
    assert _names(report) == [(COPIES, ["turned.jpg", "copy.jpg"])]
    assert report.groups[0].members[0].dimensions == (600, 800)


def test_pictures_are_read_only_once(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    save(scene(1), root / "a.jpg")
    save(scene(1, size=(400, 300)), root / "b.jpg")
    (root / "broken.jpg").write_bytes(b"not a picture")
    first = find_similar(root)
    assert first.unreadable == 1

    seen: list[int] = []
    real = similar._look_at
    monkeypatch.setattr(similar, "_look_at", lambda data: seen.append(len(data)) or real(data))
    assert _names(find_similar(root)) == _names(first)
    assert seen == [len(b"not a picture")]  # only what couldn't be read is tried again

    (root / ".photorganizer" / "looks.sqlite3").write_bytes(b"garbage" * 200)
    assert _names(find_similar(root)) == _names(first)


def test_only_a_folder_of_the_library(root: Path) -> None:
    for folder in ("2025", "2026"):
        save(scene(int(folder)), root / folder / "a.jpg")
        save(scene(int(folder), size=(400, 300)), root / folder / "b.jpg")
    report = find_similar(root, within=root / "2026")
    assert [m.path.parent.name for g in report.groups for m in g.members] == ["2026", "2026"]
    assert not (root / "2026" / ".photorganizer").exists()


def test_stopping_keeps_what_was_read(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(8):
        save(scene(i), root / f"{i}.jpg")
    index.update(root)
    looked: list[int] = []
    real = similar._look_at
    monkeypatch.setattr(similar, "_look_at", lambda data: looked.append(1) or real(data))

    class AfterThree:
        def is_cancelled(self) -> bool:
            return len(looked) >= 3

    report = find_similar(root, is_cancelled=AfterThree())
    assert not report.complete
    assert report.groups == []
    first = len(looked)
    assert 3 <= first < 8
    assert find_similar(root).complete
    assert len(looked) == 8


# --- Deleting --------------------------------------------------------------------------------


@pytest.fixture
def pair(root: Path, tmp_path: Path) -> tuple[Path, Path, SimilarReport]:
    """The same library on two drives, with a photo and its small copy."""
    other = tmp_path / "other"
    for drive in (root, other):
        save(scene(1), drive / "photo.jpg")
        save(scene(1, size=(400, 300)), drive / "small.jpg")
        library.identify(drive)
        index.update(drive)
    return root, other, find_similar(root)


def test_deletes_on_both_drives_and_undoes_it(pair: tuple[Path, Path, SimilarReport]) -> None:
    root, other, found = pair
    done = similar.delete_reviewed(root, found.groups, [GroupSelection({0})], other_root=other)
    assert "1 file(s) here and 1 on the other drive" in done.describe()
    for drive in (root, other):
        assert sorted(p.name for p in drive.glob("*.jpg")) == ["photo.jpg"]
    assert remove.undo(done).restored == 2
    for drive in (root, other):
        assert sorted(p.name for p in drive.glob("*.jpg")) == ["photo.jpg", "small.jpg"]


@pytest.mark.parametrize("kept", [set(), {0, 1}])
def test_deletes_nothing_when_nothing_was_decided(
    pair: tuple[Path, Path, SimilarReport], kept: set[int]
) -> None:
    root, other, found = pair
    done = similar.delete_reviewed(root, found.groups, [GroupSelection(kept)], other_root=other)
    assert done.library.deleted == []
    assert len(list(root.glob("*.jpg"))) == len(list(other.glob("*.jpg"))) == 2


def test_keeps_the_copy_when_the_photo_to_keep_is_gone(
    pair: tuple[Path, Path, SimilarReport],
) -> None:
    root, other, found = pair
    (root / "photo.jpg").unlink()
    done = similar.delete_reviewed(root, found.groups, [GroupSelection({0})], other_root=other)
    assert done.library.deleted == []
    assert (root / "small.jpg").exists()
    assert (other / "small.jpg").exists()


def test_the_small_copy_stays_on_a_drive_without_the_photo(
    pair: tuple[Path, Path, SimilarReport],
) -> None:
    root, other, found = pair
    (other / "photo.jpg").unlink()
    done = similar.delete_reviewed(root, found.groups, [GroupSelection({0})], other_root=other)
    assert not (root / "small.jpg").exists()
    assert (other / "small.jpg").exists()
    assert done.needed_on_other == ["small.jpg"]


def test_the_command_only_lists(pair: tuple[Path, Path, SimilarReport]) -> None:
    root, _other, _found = pair
    result = CliRunner().invoke(app, ["similar", str(root)], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    assert "Same picture" in result.output
    assert "small.jpg (400x300" in result.output
    assert "1 group(s) in 2 picture(s)." in result.output
    assert (root / "small.jpg").exists()
