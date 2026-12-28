"""Tests for the shared thumbnail cache (prompt 06/08's `core/thumbnails.py`)."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import rawpy
from PIL import Image

from photorganizer.core import thumbnails


def _jpeg(path: Path, *, color: tuple[int, int, int] = (10, 20, 30), size=(64, 64)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color=color).save(path, "JPEG", quality=90)
    return path


def test_content_key_stable_for_unchanged_file(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "a.jpg")
    assert thumbnails.content_key(path) == thumbnails.content_key(path)


def test_content_key_changes_when_file_edited(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "a.jpg", color=(1, 1, 1), size=(64, 64))
    before = thumbnails.content_key(path)
    # A different size guarantees both the byte length and the sampled bytes differ.
    _jpeg(path, color=(1, 1, 1), size=(96, 96))
    after = thumbnails.content_key(path)
    assert before != after


def test_get_thumbnail_decodes_and_caches_raster_image(tmp_path: Path) -> None:
    root = tmp_path / "library"
    source = _jpeg(root / "photo.jpg")

    thumb = thumbnails.get_thumbnail(root, source)

    assert not thumb.is_placeholder
    assert thumb.path.is_file()
    assert thumb.path.is_relative_to(thumbnails.cache_dir_for(root))
    with Image.open(thumb.path) as img:
        assert max(img.size) <= max(thumbnails.THUMB_SIZE)


def test_get_thumbnail_cache_persists_across_separate_calls(tmp_path: Path) -> None:
    """Simulates an app restart: a fresh call reuses the on-disk cache, keyed by content."""
    root = tmp_path / "library"
    source = _jpeg(root / "photo.jpg")

    first = thumbnails.get_thumbnail(root, source)
    mtime_before = first.path.stat().st_mtime_ns

    # A brand new lookup (as if the app restarted) for the same content must hit the same
    # cache file rather than re-decode.
    second = thumbnails.get_thumbnail(root, source)
    assert second.path == first.path
    assert second.path.stat().st_mtime_ns == mtime_before


def test_get_thumbnail_video_returns_shared_placeholder(tmp_path: Path) -> None:
    root = tmp_path / "library"
    video = root / "clip.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"not-a-real-video")

    thumb = thumbnails.get_thumbnail(root, video)

    assert thumb.is_placeholder
    assert thumb.path.is_file()
    # A second, different video reuses the exact same placeholder file (not per-file keyed).
    video2 = root / "clip2.mov"
    video2.write_bytes(b"also-not-a-real-video")
    thumb2 = thumbnails.get_thumbnail(root, video2)
    assert thumb2.path == thumb.path


def test_get_thumbnail_corrupt_file_returns_placeholder_not_crash(tmp_path: Path) -> None:
    root = tmp_path / "library"
    bad = root / "broken.jpg"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"this is not a jpeg")

    thumb = thumbnails.get_thumbnail(root, bad)

    assert thumb.is_placeholder
    assert thumb.error is not None
    assert thumb.path.is_file()


def test_get_preview_decodes_at_larger_size(tmp_path: Path) -> None:
    root = tmp_path / "library"
    source = _jpeg(root / "photo.jpg", size=(512, 512))

    preview = thumbnails.get_preview(root, source, size=(400, 400))

    assert not preview.is_placeholder
    assert preview.path.is_relative_to(thumbnails.cache_dir_for(root))
    with Image.open(preview.path) as img:
        assert max(img.size) <= 400


def test_get_preview_does_not_collide_with_grid_thumbnail(tmp_path: Path) -> None:
    """A preview request must never silently return the small grid thumbnail (or vice versa),
    since get_thumbnail's cache key omits size — get_preview keys by size too, precisely to
    avoid this collision."""
    root = tmp_path / "library"
    source = _jpeg(root / "photo.jpg", size=(800, 800))

    grid_thumb = thumbnails.get_thumbnail(root, source)
    preview = thumbnails.get_preview(root, source, size=(600, 600))

    assert grid_thumb.path != preview.path
    with Image.open(grid_thumb.path) as img:
        assert max(img.size) <= max(thumbnails.THUMB_SIZE)
    with Image.open(preview.path) as img:
        assert max(img.size) <= 600


def test_get_preview_persists_across_separate_calls(tmp_path: Path) -> None:
    root = tmp_path / "library"
    source = _jpeg(root / "photo.jpg")

    first = thumbnails.get_preview(root, source)
    mtime_before = first.path.stat().st_mtime_ns
    second = thumbnails.get_preview(root, source)

    assert second.path == first.path
    assert second.path.stat().st_mtime_ns == mtime_before


def test_get_preview_video_returns_placeholder(tmp_path: Path) -> None:
    root = tmp_path / "library"
    video = root / "clip.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"not-a-real-video")

    preview = thumbnails.get_preview(root, video)

    assert preview.is_placeholder


def test_get_preview_corrupt_file_returns_placeholder(tmp_path: Path) -> None:
    root = tmp_path / "library"
    bad = root / "broken.jpg"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"this is not a jpeg")

    preview = thumbnails.get_preview(root, bad)

    assert preview.is_placeholder
    assert preview.error is not None


def test_get_thumbnail_second_lookup_does_not_redecode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The core assertion behind "second visit to a month does zero decoding": a cache hit
    never calls the (slow) decode path again."""
    root = tmp_path / "library"
    source = _jpeg(root / "photo.jpg")

    calls = {"n": 0}
    original_decode = thumbnails._decode

    def counting_decode(path: Path, size: tuple[int, int]) -> Image.Image:
        calls["n"] += 1
        return original_decode(path, size)

    monkeypatch.setattr(thumbnails, "_decode", counting_decode)

    thumbnails.get_thumbnail(root, source)
    assert calls["n"] == 1

    thumbnails.get_thumbnail(root, source)
    thumbnails.get_thumbnail(root, source)
    assert calls["n"] == 1  # still just the one decode from the very first call


def test_evict_lru_noop_under_budget(tmp_path: Path) -> None:
    root = tmp_path / "library"
    source = _jpeg(root / "photo.jpg")
    thumb = thumbnails.get_thumbnail(root, source)

    report = thumbnails.evict_lru(root, max_bytes=10_000_000)

    assert report.evicted_files == 0
    assert thumb.path.is_file()


def test_evict_lru_missing_cache_dir_is_noop(tmp_path: Path) -> None:
    report = thumbnails.evict_lru(tmp_path / "library", max_bytes=1024)
    assert report == thumbnails.EvictionReport()


def test_evict_lru_removes_oldest_first_until_under_budget(tmp_path: Path) -> None:
    root = tmp_path / "library"
    paths = [_jpeg(root / f"photo{i}.jpg", color=(i, i, i)) for i in range(5)]
    thumbs = [thumbnails.get_thumbnail(root, p) for p in paths]

    # Stamp mtimes so eviction order is deterministic: thumbs[0] is oldest, thumbs[4] newest.
    now = time.time()
    for i, thumb in enumerate(thumbs):
        os.utime(thumb.path, (now - (len(thumbs) - i) * 100, now - (len(thumbs) - i) * 100))

    total_bytes = sum(t.path.stat().st_size for t in thumbs)
    per_file = total_bytes // len(thumbs)
    # Budget for ~2 files' worth: everything older must go, newest survive.
    budget = per_file * 2

    report = thumbnails.evict_lru(root, max_bytes=budget)

    assert report.scanned_files == 5
    assert report.evicted_files >= 3
    # The newest-generated entries must survive.
    assert thumbs[-1].path.is_file()
    assert thumbs[-2].path.is_file()
    # The oldest must be gone.
    assert not thumbs[0].path.is_file()


def test_evict_lru_never_removes_shared_placeholders(tmp_path: Path) -> None:
    root = tmp_path / "library"
    video = root / "clip.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"stub")
    placeholder = thumbnails.get_thumbnail(root, video)
    assert placeholder.is_placeholder

    # A budget of 0 would evict everything else, but never the shared placeholders.
    thumbnails.evict_lru(root, max_bytes=0)

    assert placeholder.path.is_file()


def test_evict_lru_handles_corrupt_or_vanishing_entries_gracefully(tmp_path: Path) -> None:
    """Eviction must never crash even if a cache file disappears mid-scan (e.g. another
    process/thread cleaned it up first)."""
    root = tmp_path / "library"
    source = _jpeg(root / "photo.jpg")
    thumb = thumbnails.get_thumbnail(root, source)
    thumb.path.unlink()  # simulate a vanished/corrupt entry disappearing before eviction runs

    report = thumbnails.evict_lru(root, max_bytes=0)
    assert report.scanned_files == 0  # the vanished file was simply skipped, no crash


def test_get_thumbnail_raw_uses_embedded_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RAW thumbnails must use the embedded preview, never a full demosaic."""
    import numpy as np

    root = tmp_path / "library"
    raw_path = root / "photo.cr2"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_bytes(b"stub-raw-bytes")

    calls: dict[str, int] = {"postprocess": 0}

    class _FakeThumb:
        format = rawpy.ThumbFormat.BITMAP
        data = np.full((8, 8, 3), 128, dtype=np.uint8)

    class _FakeRaw:
        sizes = SimpleNamespace(flip=0)

        def __enter__(self) -> _FakeRaw:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def extract_thumb(self) -> _FakeThumb:
            return _FakeThumb()

        def postprocess(self, **_kwargs: object) -> np.ndarray:
            calls["postprocess"] += 1
            return np.zeros((8, 8, 3), dtype=np.uint8)

    monkeypatch.setattr(rawpy, "imread", lambda _p: _FakeRaw())

    thumb = thumbnails.get_thumbnail(root, raw_path)

    assert not thumb.is_placeholder
    assert calls["postprocess"] == 0  # embedded preview used, no full decode
    assert thumb.path.is_file()


# --- Orientation ----------------------------------------------------------------------


def _sideways() -> Image.Image:
    """A 60x40 landscape frame whose left third is white, as a sensor stores a portrait shot."""
    image = Image.new("RGB", (60, 40), color=(0, 0, 0))
    image.paste((255, 255, 255), (0, 0, 20, 40))
    return image


def _white_edge(path: Path) -> str:
    with Image.open(path) as image:
        assert image.size == (40, 60)
        top, bottom = image.getpixel((20, 5)), image.getpixel((20, 55))
    assert isinstance(top, tuple) and isinstance(bottom, tuple)
    return "top" if top[0] > bottom[0] else "bottom"


def test_thumbnail_of_a_portrait_photo_is_upright(tmp_path: Path) -> None:
    photo = tmp_path / "portrait.jpg"
    exif = Image.Exif()
    exif[274] = 6  # turn a quarter clockwise to view: the left edge becomes the top
    _sideways().save(photo, "JPEG", exif=exif)
    assert _white_edge(thumbnails.get_thumbnail(tmp_path, photo).path) == "top"
    assert _white_edge(thumbnails.get_preview(tmp_path, photo).path) == "top"


@pytest.mark.parametrize(("flip", "edge"), [(5, "bottom"), (6, "top")])
@pytest.mark.parametrize("kind", ["bitmap", "jpeg", "tagged jpeg"])
def test_thumbnail_of_a_portrait_raw_is_upright(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, flip: int, edge: str
) -> None:
    import io

    import numpy as np

    if kind == "bitmap":
        thumb = SimpleNamespace(format=rawpy.ThumbFormat.BITMAP, data=np.asarray(_sideways()))
    else:
        exif = Image.Exif()
        if kind == "tagged jpeg":
            exif[274] = {5: 8, 6: 6}[flip]
        buffer = io.BytesIO()
        _sideways().save(buffer, "JPEG", exif=exif)
        thumb = SimpleNamespace(format=rawpy.ThumbFormat.JPEG, data=buffer.getvalue())

    class _FakeRaw:
        sizes = SimpleNamespace(flip=flip)

        def __enter__(self) -> _FakeRaw:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def extract_thumb(self) -> SimpleNamespace:
            return thumb

    monkeypatch.setattr(rawpy, "imread", lambda _p: _FakeRaw())
    raw = tmp_path / "portrait.dng"
    raw.write_bytes(b"raw")
    assert _white_edge(thumbnails.get_thumbnail(tmp_path, raw).path) == edge


# --- Videos ----------------------------------------------------------------------------------


def _fake_ffmpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    program = tmp_path / "bin" / "ffmpeg"
    program.parent.mkdir()
    program.write_text(f"#!/bin/sh\n{script}\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")


def _video(tmp_path: Path) -> Path:
    video = tmp_path / "lib" / "clip.mp4"
    video.parent.mkdir()
    video.write_bytes(b"video")
    return video


def test_a_video_shows_a_frame_with_a_play_sign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Image.new("RGB", (256, 144), (200, 30, 30)).save(tmp_path / "frame.png")
    _fake_ffmpeg(tmp_path, monkeypatch, f'cat "{tmp_path}/frame.png"')
    video = _video(tmp_path)

    thumb = thumbnails.get_thumbnail(video.parent, video)

    assert not thumb.is_placeholder
    with Image.open(thumb.path) as image:
        assert image.size == (256, 144)
        assert image.getpixel((5, 5))[0] > 180  # the frame
        assert min(image.getpixel((128, 72))) > 200  # the white triangle


def test_a_very_short_video_uses_its_first_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Image.new("RGB", (64, 64)).save(tmp_path / "frame.png")
    only_at_0 = f'case "$*" in *"-ss 0 "*) cat "{tmp_path}/frame.png";; esac'
    _fake_ffmpeg(tmp_path, monkeypatch, only_at_0)
    video = _video(tmp_path)
    assert not thumbnails.get_preview(video.parent, video).is_placeholder


def test_a_video_that_cannot_be_read_gets_the_video_sign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_ffmpeg(tmp_path, monkeypatch, "echo 'moov atom not found' >&2; exit 1")
    video = _video(tmp_path)
    thumb = thumbnails.get_thumbnail(video.parent, video)
    assert thumb.is_placeholder
    assert thumb.error == "moov atom not found"
    assert thumb.path.name == "_placeholder_video.jpg"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_a_real_video(tmp_path: Path) -> None:
    video = tmp_path / "clip.mp4"
    make = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:d=0.4", str(video)]
    if subprocess.run(make, check=False).returncode != 0:
        pytest.skip("this ffmpeg can't write videos")
    thumb = thumbnails.get_thumbnail(tmp_path, video)
    assert not thumb.is_placeholder
    with Image.open(thumb.path) as image:
        assert image.size == (256, 144)


def test_the_same_picture_can_be_loaded_twice_at_once(tmp_path: Path) -> None:
    photo = tmp_path / "a.jpg"
    Image.effect_noise((900, 900), 50).convert("RGB").save(photo)
    for _ in range(5):
        shutil.rmtree(thumbnails.cache_dir_for(tmp_path), ignore_errors=True)
        with ThreadPoolExecutor(8) as pool:
            jobs = [pool.submit(thumbnails.get_thumbnail, tmp_path, photo) for _ in range(8)]
        assert all(not job.result().is_placeholder for job in jobs)
    assert list(thumbnails.cache_dir_for(tmp_path).rglob("*.tmp")) == []
