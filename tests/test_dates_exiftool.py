"""When exiftool is started, which is slow, and how it gets at files that a sandbox hides."""

from __future__ import annotations

import io
import struct
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from photorganizer.core import dates

_EXIF_IFD = 0x8769
_XMP = b"http://ns.adobe.com/xap/1.0/\0<x:xmpmeta/>"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What exiftool is called with. It always finds a date."""
    seen: list[str] = []

    def run(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        seen.append(args[-1])
        out = '[{"CreateDate": "2019:03:04 05:06:07"}]'
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: True)
    monkeypatch.setattr(dates, "_run_exiftool", run)
    return seen


def _jpg(
    *segments: tuple[int, bytes], exif: dict[int, object] | None = None, **ifd: object
) -> bytes:
    block = Image.Exif()
    block.update(exif or {})
    if ifd:
        block.get_ifd(_EXIF_IFD).update({int(tag[1:]): value for tag, value in ifd.items()})
    out = io.BytesIO()
    Image.new("RGB", (16, 16)).save(out, "JPEG", **({"exif": block} if exif or ifd else {}))
    data = out.getvalue()
    extra = b"".join(
        b"\xff" + bytes([marker]) + struct.pack(">H", len(body) + 2) + body
        for marker, body in segments
    )
    return data[:2] + extra + data[2:]


def _photoshop(kind: int) -> tuple[int, bytes]:
    return 0xED, b"Photoshop 3.0\0" + b"8BIM" + struct.pack(">HHI", kind, 0, 4) + b"data"


@pytest.mark.parametrize(
    "photo",
    [
        _jpg(),
        _jpg(exif={274: 1, 271: "Camera"}),
        _jpg(exif={306: "0000:00:00 00:00:00"}),
        _jpg((0xFE, b"a comment")),
        _jpg((0xEC, b"Ducky\0\1")),
        _jpg((0xE2, b"ICC_PROFILE\0\1\1data")),
        _jpg(_photoshop(1028)),
    ],
    ids=["nothing", "exif without date", "unset clock", "comment", "ducky", "colours", "captions"],
)
def test_exiftool_is_not_started_for_a_jpg_that_has_no_date(
    tmp_path: Path, calls: list[str], photo: bytes
) -> None:
    path = tmp_path / "IMG-20200102-WA0001.jpg"
    path.write_bytes(photo)
    result = dates.resolve_taken_date(path)
    assert calls == []
    assert (result.source, result.taken.date()) == ("filename", datetime(2020, 1, 2).date())


@pytest.mark.parametrize(
    "photo",
    [
        _jpg((0xE1, _XMP)),
        _jpg((0xEC, b"OLYMPUS DIGITAL CAMERA\0")),
        _jpg((0xE4, b"something new")),
        _jpg((0xE2, b"FPXR\0")),
        _jpg(_photoshop(0x0422)),
        _jpg(_photoshop(0x0424)),
        _jpg(exif={700: b"<x:xmpmeta/>"}),
        _jpg(_37500=b"maker notes"),
        _jpg(_36867="2019:03:04 05:06"),
        b"not a photo",
    ],
    ids=[
        "xmp",
        "picture info",
        "unknown",
        "flashpix",
        "photoshop exif",
        "photoshop xmp",
        "xmp in exif",
        "maker notes",
        "odd date",
        "damaged",
    ],
)
def test_exiftool_gets_its_turn_if_there_may_be_a_date(
    tmp_path: Path, calls: list[str], photo: bytes
) -> None:
    path = tmp_path / "IMG-20200102-WA0001.jpg"
    path.write_bytes(photo)
    result = dates.resolve_taken_date(path)
    assert len(calls) == 1
    assert (result.source, result.taken) == ("exiftool", datetime(2019, 3, 4, 5, 6, 7))


def test_the_block_of_the_thumbnail_counts_too(tmp_path: Path, calls: list[str]) -> None:
    def block(tag: int, next_block: int) -> bytes:
        return struct.pack("<HHHIII", 1, tag, 2, 4, 0, next_block)

    size = len(block(0, 0))
    for tag, expected in ((271, "filename"), (36867, "exiftool")):
        exif = b"II*\0" + struct.pack("<I", 8) + block(271, 8 + size) + block(tag, 0)
        path = tmp_path / f"IMG-20200102-WA{tag}.jpg"
        path.write_bytes(_jpg((0xE1, b"Exif\0\0" + exif)))
        assert dates.resolve_taken_date(path).source == expected
    assert len(calls) == 1


def test_only_a_jpg_is_judged_without_exiftool(tmp_path: Path, calls: list[str]) -> None:
    """A PNG can have its date after the picture, where Pillow doesn't look."""
    Image.new("RGB", (16, 16)).save(tmp_path / "a.png")
    (tmp_path / "b.jpg").write_bytes((tmp_path / "a.png").read_bytes())
    for name in ("a.png", "b.jpg"):
        assert dates.resolve_taken_date(tmp_path / name).source == "exiftool"
    assert len(calls) == 2


@pytest.fixture
def sandbox(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> list[str]:
    """An exiftool that can't see any file, but can read one that was opened for it."""

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args[-1])
        if args[-1] != "-":
            return subprocess.CompletedProcess(args, 1, "", f"Error: File not found - {args[-1]}")
        content = kwargs["stdin"].read()  # type: ignore[attr-defined]
        if content == b"damaged":
            return subprocess.CompletedProcess(args, 1, "", "Error: Unknown file type - -")
        out = '[{"CreateDate": "2019:03:04 05:06:07"}]'
        return subprocess.CompletedProcess(args, 0, out, "")

    dates.reset_exiftool_cache()
    monkeypatch.setattr(dates, "_run_exiftool", run)
    return calls


def test_a_sandbox_is_noticed_only_once(tmp_path: Path, sandbox: list[str]) -> None:
    for name in ("a.avi", "b.avi", "c.avi"):
        (tmp_path / name).write_bytes(b"video")
        assert dates.resolve_taken_date(tmp_path / name).source == "exiftool"
    assert sandbox == [str(tmp_path / "a.avi"), "-", "-", "-"]
    dates.reset_exiftool_cache()
    dates.resolve_taken_date(tmp_path / "a.avi")
    assert sandbox[4:] == [str(tmp_path / "a.avi"), "-"]


def test_a_damaged_file_does_not_pass_for_a_sandbox(tmp_path: Path, sandbox: list[str]) -> None:
    (tmp_path / "bad.avi").write_bytes(b"damaged")
    (tmp_path / "good.avi").write_bytes(b"video")
    bad, good = str(tmp_path / "bad.avi"), str(tmp_path / "good.avi")
    assert dates.resolve_taken_date(Path(bad)).source == "filesystem"
    assert sandbox == [bad, "-"]
    assert dates.resolve_taken_date(Path(good)).source == "exiftool"
    assert sandbox[2:] == [good, "-"]
    # Known by now, but a file that can't be read this way gets a second chance by its name.
    assert dates.resolve_taken_date(Path(bad)).source == "filesystem"
    assert sandbox[4:] == ["-", bad]
