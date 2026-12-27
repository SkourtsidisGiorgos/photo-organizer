"""Tests for RAW -> JPG conversion (prompt 06), with rawpy/imageio mocked."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image, TiffImagePlugin

from photorganizer.core import convert


class _FakeRaw:
    """Stand-in for a rawpy context manager yielding a postprocess()-able object."""

    def __enter__(self) -> _FakeRaw:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def postprocess(self, **_kwargs: Any) -> np.ndarray:
        # 16-bit RGB image; convert.py divides by 256 -> uint8.
        return np.full((4, 4, 3), 30000, dtype=np.uint16)


@pytest.fixture
def _mock_rawpy_imageio(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Mock rawpy.imread + imageio.imsave; record written JPG paths."""
    written: list[Path] = []

    monkeypatch.setattr(convert.rawpy, "imread", lambda _p: _FakeRaw())

    def _imsave(path: str, _data: Any, **_kw: Any) -> None:
        Path(path).write_bytes(b"jpeg")
        written.append(Path(path))

    monkeypatch.setattr(convert.imageio, "imsave", _imsave)
    # Avoid touching the real exiftool/EXIF path during date resolution.
    monkeypatch.setattr(
        convert, "resolve_taken_date", lambda _p: SimpleNamespace(taken=_dt(), source="exif")
    )
    return written


def _dt():
    from datetime import datetime

    return datetime(2022, 5, 1, 12, 0, 0)


def test_converts_raw_to_jpg_mirroring_structure(
    tmp_path: Path, _mock_rawpy_imageio: list[Path]
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "sub").mkdir(parents=True)
    (src / "a.cr2").write_bytes(b"raw")
    (src / "sub" / "b.nef").write_bytes(b"raw")

    result = convert.convert_raw_to_jpg(src, dst, quality=90)

    assert result.processed == 2
    assert (dst / "a.jpg").exists()
    assert (dst / "sub" / "b.jpg").exists()
    assert (src / "a.cr2").exists()  # source never deleted


def test_skip_existing(tmp_path: Path, _mock_rawpy_imageio: list[Path]) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "a.cr2").write_bytes(b"raw")
    (dst).mkdir()
    (dst / "a.jpg").write_bytes(b"old")

    result = convert.convert_raw_to_jpg(src, dst, overwrite=False)

    assert result.skipped == 1
    assert result.processed == 0


def test_corrupt_raw_skipped_batch_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "good.cr2").write_bytes(b"raw")
    (src / "bad.cr2").write_bytes(b"raw")

    def _imread(p: str):
        if "bad" in p:
            raise OSError("corrupt RAW")
        return _FakeRaw()

    monkeypatch.setattr(convert.rawpy, "imread", _imread)
    monkeypatch.setattr(
        convert.imageio, "imsave", lambda path, *_a, **_k: Path(path).write_bytes(b"jpeg")
    )
    monkeypatch.setattr(
        convert, "resolve_taken_date", lambda _p: SimpleNamespace(taken=_dt(), source="exif")
    )

    result = convert.convert_raw_to_jpg(src, dst)

    assert result.processed == 1
    assert result.failed == 1
    assert (src / "bad.cr2") in result.failed_files


def test_quality_clamped(tmp_path: Path, _mock_rawpy_imageio: list[Path]) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "a.cr2").write_bytes(b"raw")

    # Out-of-range quality must not crash (clamped to 1..100).
    result = convert.convert_raw_to_jpg(src, dst, quality=999)
    assert result.processed == 1


def test_no_raw_files(tmp_path: Path, _mock_rawpy_imageio: list[Path]) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "photo.jpg").write_bytes(b"not raw")

    result = convert.convert_raw_to_jpg(src, dst)
    assert result.processed == 0 and result.failed == 0


def test_existing_jpg_is_kept_unless_overwriting(
    tmp_path: Path, _mock_rawpy_imageio: list[Path]
) -> None:
    """In a RAW+JPG folder the JPG is the camera's own picture, not an old conversion."""
    from photorganizer.core import trash

    (tmp_path / "a.dng").write_bytes(b"raw")
    (tmp_path / "a.jpg").write_bytes(b"camera jpg")

    kept = convert.convert_raw_to_jpg(tmp_path, tmp_path)
    assert (kept.processed, kept.skipped, kept.operation_id) == (0, 1, None)
    assert (tmp_path / "a.jpg").read_bytes() == b"camera jpg"

    replaced = convert.convert_raw_to_jpg(tmp_path, tmp_path, overwrite=True)
    assert replaced.processed == 1
    assert (tmp_path / "a.jpg").read_bytes() == b"jpeg"
    assert replaced.operation_id is not None
    trash.undo(tmp_path, replaced.operation_id)
    assert (tmp_path / "a (restored).jpg").read_bytes() == b"camera jpg"


def test_raws_with_the_same_name_do_not_overwrite_each_other(
    tmp_path: Path, _mock_rawpy_imageio: list[Path]
) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    for name in ("a.cr2", "a.dng", "b.dng"):
        (src / name).write_bytes(b"raw")
    assert convert.convert_raw_to_jpg(src, dst).processed == 3
    assert {p.name for p in dst.glob("*.jpg")} == {"a.jpg", "a_dng.jpg", "b.jpg"}
    assert convert.convert_raw_to_jpg(src, dst).skipped == 3  # and the names are stable


def test_interrupted_conversion_leaves_no_half_written_jpg(
    tmp_path: Path, _mock_rawpy_imageio: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _dies(path: str, *_a: Any, **_k: Any) -> None:
        Path(path).write_bytes(b"half")
        raise OSError("disk full")

    monkeypatch.setattr(convert.imageio, "imsave", _dies)
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "a.dng").write_bytes(b"raw")
    assert convert.convert_raw_to_jpg(src, dst).failed == 1
    assert [p for p in dst.rglob("*") if p.is_file()] == []


def test_output_keeps_camera_metadata_but_not_the_raw_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(convert.rawpy, "imread", lambda _p: _FakeRaw())
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    tags = TiffImagePlugin.ImageFileDirectory_v2()
    tags[271] = "Vivo"
    tags[274] = 6  # orientation: already applied to the pixels
    tags[0x8769] = {36867: "2024:08:14 23:24:22", 37500: b"maker note"}
    Image.new("RGB", (8, 8)).save(src / "a.dng", "TIFF", tiffinfo=tags)

    assert convert.convert_raw_to_jpg(src, dst).processed == 1

    with Image.open(dst / "a.jpg") as img:
        exif = img.getexif()
        details = exif.get_ifd(0x8769)
        assert img.size == (4, 4)
    assert exif[271] == "Vivo"
    assert details[36867] == "2024:08:14 23:24:22"
    assert 274 not in exif
    assert 37500 not in details


def test_capture_date_survives_when_the_raw_cannot_be_parsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(convert.rawpy, "imread", lambda _p: _FakeRaw())
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "IMG_20240814_232422.cr3").write_bytes(b"not a tiff")
    convert.convert_raw_to_jpg(src, dst)
    with Image.open(dst / "IMG_20240814_232422.jpg") as img:
        assert img.getexif().get_ifd(0x8769)[36867] == "2024:08:14 23:24:22"


def test_convert_stops_when_cancelled(tmp_path: Path, _mock_rawpy_imageio: list[Path]) -> None:
    written = _mock_rawpy_imageio
    for i in range(4):
        (tmp_path / f"{i}.dng").write_bytes(b"raw")

    class _AfterTwo:
        def is_cancelled(self) -> bool:
            return len(written) >= 2

    result = convert.convert_raw_to_jpg(tmp_path, tmp_path / "out", is_cancelled=_AfterTwo())
    assert result.cancelled
    assert result.processed == 2
    assert len(list((tmp_path / "out").glob("*.jpg"))) == 2
