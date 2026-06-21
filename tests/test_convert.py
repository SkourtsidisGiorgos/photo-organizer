"""Tests for RAW -> JPG conversion (prompt 06), with rawpy/imageio mocked."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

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
    monkeypatch.setattr(convert, "resolve_taken_date", lambda _p: SimpleNamespace(taken=_dt()))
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

    result = convert.convert_raw_to_jpg(src, dst, skip_existing=True)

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
    monkeypatch.setattr(convert, "resolve_taken_date", lambda _p: SimpleNamespace(taken=_dt()))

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
