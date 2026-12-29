"""Thumbnail cache — shared by the duplicate review (prompt 06) and the gallery browser
(prompt 08, when it lands). Whichever prompt lands second should reuse this module rather
than build a second cache: same location, same keying, same on-disk format.

Cache layout
------------
Real decoded thumbnails live at::

    <root>/.photorganizer/thumbs/<key[:2]>/<key>.jpg

where ``key`` is :func:`content_key`'s fingerprint (bucketed by its first two hex digits so
one directory never holds tens of thousands of entries). Placeholders (video icon, decode
failure) are *not* keyed per-source — they're identical regardless of which file produced
them, so they live at a couple of fixed filenames directly under ``thumbs/`` and are decoded
at most once per process/cache lifetime.

Cache key: a fingerprint, not a cryptographic hash
---------------------------------------------------
:func:`content_key` combines a file's size, mtime, and its first few KB — cheap to compute
even for a multi-gigabyte RAW or video file, because it never reads the whole thing. This is
deliberately *not* :mod:`photorganizer.core.index`'s BLAKE2b content hash: that hash exists
for integrity verification, where reading the whole file is the point. Here, hashing an
entire RAW just to look up a thumbnail that decodes in milliseconds from its embedded preview
would make the cache slower than not having one. The fingerprint is good enough to invalidate
the cache when a file is actually edited, and survives a plain rename/move (paths are never
part of the key).

Decoding strategy
-----------------
:func:`get_thumbnail` never performs a full-resolution RAW decode:

* RAW files: the embedded preview via ``rawpy.extract_thumb()``; only if a RAW carries no
  embedded preview at all does it fall back to a fast half-size demosaic.
* Raster images: decoded and downsampled directly with Pillow.
* Video: a frame from the beginning, taken with the ``ffmpeg`` program and marked with a play
  sign. Without ffmpeg, or if it can't read the video, an icon placeholder.
* Anything that fails to decode (corrupt file, unsupported codec): a "broken" placeholder,
  logged, never raised — a bad file must never crash the review UI.

Frontend contract
------------------
Everything in this module is synchronous, Qt-free, plain Python. The GUI is expected to call
:func:`get_thumbnail` from a worker thread (it can be slow the first time a file is seen) and
marshal the returned path back to the UI thread like any other core result — exactly the
``Worker``/``QtProgressReporter`` pattern used for every other slow core operation.

Larger previews (prompt 08)
----------------------------
:func:`get_preview` renders a bigger image for the gallery's full-window preview overlay. It
shares this module's cache directory (and so is covered by the same :func:`evict_lru` bound)
but is keyed by content *and* requested size (``<key>_<w>x<h>.jpg`` under a ``_preview/``
subfolder) so a preview request never silently returns a low-resolution grid thumbnail (or
vice versa) — :func:`get_thumbnail`'s cache key intentionally omits size, since prompt 06
only ever asked for one fixed size; prompt 08 introduces a second, larger one, so the size
had to become part of the key here rather than retrofitting it onto the original function.

Bounded cache / eviction (prompt 08)
--------------------------------------
:func:`evict_lru` trims this cache to a caller-supplied byte budget, deleting the
least-recently-*generated* entries first. Recency is each cache file's mtime, deliberately
**not** bumped on a cache hit: :func:`get_thumbnail` and :func:`get_preview` never write to an
existing cache file on a hit (see ``test_get_thumbnail_cache_persists_across_separate_calls``,
which asserts exactly that), so lookups stay side-effect-free and safe to call concurrently
from many worker threads without locking. The trade-off is that eviction is closer to
FIFO-by-generation than textbook access-order LRU — a thumbnail viewed constantly but decoded
long ago is evicted no differently than one nobody has looked at since. Given a >=1GB budget
and typical browsing patterns (a handful of hot months), this is judged an acceptable
simplification; the module name and public contract still call it "LRU" because that is the
crux of the sizing behavior (oldest generated goes first, not oldest touched).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import logging
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

from photorganizer.core import library
from photorganizer.models import RAW_FORMATS, VIDEO_FORMATS

logger = logging.getLogger(__name__)

#: Default thumbnail size (max side), used unless a caller asks for something else.
THUMB_SIZE: tuple[int, int] = (256, 256)

#: Bytes sampled from the start of the file for the cache-key fingerprint.
_SAMPLE_BYTES = 4096
#: Part of the cache key. Raise it when thumbnails come out differently, so old ones are redone.
_RENDER_VERSION = 2
_ORIENTATION_TAG = 274

_THUMBS_SUBDIR = "thumbs"
_PHOTORGANIZER_DIR = ".photorganizer"
_PLACEHOLDER_VIDEO = "_placeholder_video.jpg"
_PLACEHOLDER_BROKEN = "_placeholder_broken.jpg"
_JPEG_QUALITY = 85
_PREVIEW_SUBDIR = "_preview"
#: Seconds to wait for one video frame. A sleeping hard disk needs about 10 to wake up.
_FFMPEG_TIMEOUT = 30.0

#: Default size for :func:`get_preview` — big enough to fill most windows without the cost
#: of a full-resolution decode.
DEFAULT_PREVIEW_SIZE: tuple[int, int] = (1600, 1600)

#: Default cache size bound used by the GUI's Settings default (see gui/views/settings.py).
DEFAULT_MAX_CACHE_BYTES: int = 1024 * 1024 * 1024


@dataclass(slots=True)
class Thumbnail:
    """The result of a thumbnail lookup: always a usable image, never a crash."""

    path: Path
    #: True for a generic icon (video, or a decode failure) rather than a real preview.
    is_placeholder: bool
    #: Set when ``is_placeholder`` is due to a decode error, for a UI tooltip.
    error: str | None = None


def cache_dir_for(root: Path) -> Path:
    """The thumbnail cache directory for a library rooted at ``root``."""
    return library.home_of(root) / _PHOTORGANIZER_DIR / _THUMBS_SUBDIR


def content_key(path: Path) -> str:
    """A fast, cache-only content fingerprint for ``path`` (see module docstring).

    Not a cryptographic hash and not collision-proof — only meant to keep a thumbnail cache
    entry valid across restarts and invalidate it if the file is actually edited, without
    paying the cost of reading a whole multi-gigabyte file just to look up a thumbnail.
    """
    hasher = hashlib.blake2b(digest_size=16)
    try:
        stat = path.stat()
        hasher.update(f"v{_RENDER_VERSION}:{stat.st_size}:{stat.st_mtime_ns}".encode())
        with path.open("rb") as fh:
            hasher.update(fh.read(_SAMPLE_BYTES))
    except OSError as exc:
        logger.debug("Could not fingerprint %s for thumbnail cache: %s", path, exc)
        hasher.update(str(path).encode())
    return hasher.hexdigest()


def _ensure_placeholder(thumbs_dir: Path, name: str, size: tuple[int, int], glyph: str) -> Path:
    """Return the path to a shared placeholder image, generating it once if missing."""
    path = thumbs_dir / name
    if path.is_file():
        return path
    image = Image.new("RGB", size, color=(70, 72, 78))
    draw = ImageDraw.Draw(image)
    bbox = draw.textbbox((0, 0), glyph)
    text_w, text_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(
        ((size[0] - text_w) / 2, (size[1] - text_h) / 2),
        glyph,
        fill=(220, 220, 220),
    )
    _save(image, path)
    return path


def _save(image: Image.Image, path: Path) -> None:
    """Write a cache file. Several threads may write the same one, so each uses its own name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        image.save(tmp, "JPEG", quality=_JPEG_QUALITY)
        tmp.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


#: LibRaw's ``flip`` codes for a rotated camera, as counter-clockwise degrees.
_RAW_ROTATIONS = {3: 180, 5: 90, 6: 270}


def _raw_embedded_preview(source: Path) -> Image.Image:
    """The embedded JPEG/bitmap preview of a RAW file, or a fast half-size demosaic.

    Upright, unless it is a JPEG that carries its own orientation tag for the caller to apply.
    """
    import rawpy

    with rawpy.imread(str(source)) as raw:
        try:
            rotation = _RAW_ROTATIONS.get(raw.sizes.flip, 0)
            thumb = raw.extract_thumb()
        except rawpy.LibRawNoThumbnailError:
            rgb = raw.postprocess(half_size=True, use_camera_wb=True, output_bps=8)
            return Image.fromarray(rgb)

    if thumb.format == rawpy.ThumbFormat.JPEG:
        image: Image.Image = Image.open(io.BytesIO(thumb.data))
        if _ORIENTATION_TAG in image.getexif():
            return image
        return image.rotate(rotation, expand=True)
    if thumb.format == rawpy.ThumbFormat.BITMAP:
        return Image.fromarray(thumb.data).rotate(  # type: ignore[arg-type]
            rotation, expand=True
        )
    raise ValueError(f"Unsupported embedded thumbnail format: {thumb.format!r}")


def can_show_videos() -> bool:
    """Whether this computer has the program that reads a picture out of a video."""
    return shutil.which("ffmpeg") is not None


def _video_frame(source: Path, size: tuple[int, int]) -> Image.Image:
    """A frame of a video, marked with a play sign. Raises if ffmpeg can't read it."""
    error = ""
    # The very first frame is often black or blurred, but a short clip has no later one.
    for second in ("1", "0"):
        command = ["ffmpeg", "-v", "error", "-nostdin", "-ss", second, "-i", str(source.absolute())]
        command += ["-frames:v", "1", "-an", "-sn", "-vf"]
        command += [f"scale={size[0]}:{size[1]}:force_original_aspect_ratio=decrease"]
        command += ["-f", "image2pipe", "-c:v", "png", "-"]
        done = subprocess.run(command, capture_output=True, timeout=_FFMPEG_TIMEOUT)
        if done.stdout:
            image = Image.open(io.BytesIO(done.stdout)).convert("RGB")
            break
        error = done.stderr.decode(errors="replace").strip()
    else:
        raise ValueError(error.splitlines()[-1] if error else "ffmpeg found no picture in it")

    radius = max(min(image.size) // 7, 6)
    x, y = image.width // 2, image.height // 2
    shade = Image.new("L", image.size, 0)
    ImageDraw.Draw(shade).ellipse((x - radius, y - radius, x + radius, y + radius), fill=150)
    image.paste((0, 0, 0), mask=shade)
    half = radius * 0.5
    ImageDraw.Draw(image).polygon(
        [(x - half * 0.7, y - half), (x - half * 0.7, y + half), (x + half, y)], fill="white"
    )
    return image


def _decode(source: Path, size: tuple[int, int]) -> Image.Image:
    if source.suffix.lower() in VIDEO_FORMATS:
        return _video_frame(source, size)
    if source.suffix.lower() in RAW_FORMATS:
        image = _raw_embedded_preview(source)
    else:
        image = Image.open(source)
        image.load()
    image = ImageOps.exif_transpose(image).convert("RGB")
    image.thumbnail(size)
    return image


def get_thumbnail(root: Path, source: Path, *, size: tuple[int, int] = THUMB_SIZE) -> Thumbnail:
    """Return a cached (decoding + caching on first call) thumbnail for ``source``.

    Safe to call repeatedly and from any thread (pure filesystem + decode work, no Qt) —
    intended to be called from a background worker, once per visible row, never eagerly for
    an entire library.
    """
    thumbs_dir = cache_dir_for(root)

    is_video = source.suffix.lower() in VIDEO_FORMATS
    if is_video and not can_show_videos():
        return Thumbnail(
            path=_ensure_placeholder(thumbs_dir, _PLACEHOLDER_VIDEO, size, "▶"),
            is_placeholder=True,
        )

    key = content_key(source)
    cache_path = thumbs_dir / key[:2] / f"{key}.jpg"
    if cache_path.is_file():
        return Thumbnail(path=cache_path, is_placeholder=False)

    try:
        image = _decode(source, size)
    except Exception as exc:
        logger.warning("Could not decode thumbnail for %s: %s", source, exc)
        return Thumbnail(
            path=_ensure_placeholder(
                thumbs_dir,
                _PLACEHOLDER_VIDEO if is_video else _PLACEHOLDER_BROKEN,
                size,
                "▶" if is_video else "?",
            ),
            is_placeholder=True,
            error=str(exc),
        )

    _save(image, cache_path)
    return Thumbnail(path=cache_path, is_placeholder=False)


def get_preview(
    root: Path, source: Path, *, size: tuple[int, int] = DEFAULT_PREVIEW_SIZE
) -> Thumbnail:
    """Return a cached, larger preview of ``source`` for the gallery's preview overlay.

    Same cache directory and eviction bound as :func:`get_thumbnail`, but keyed by content
    *and* size (see the module docstring) so this never collides with a smaller grid
    thumbnail cached for the same file. Safe to call from any thread, same as
    :func:`get_thumbnail`.
    """
    thumbs_dir = cache_dir_for(root)

    is_video = source.suffix.lower() in VIDEO_FORMATS
    if is_video and not can_show_videos():
        return Thumbnail(
            path=_ensure_placeholder(thumbs_dir, _PLACEHOLDER_VIDEO, size, "▶"),
            is_placeholder=True,
        )

    key = content_key(source)
    cache_path = thumbs_dir / _PREVIEW_SUBDIR / key[:2] / f"{key}_{size[0]}x{size[1]}.jpg"
    if cache_path.is_file():
        return Thumbnail(path=cache_path, is_placeholder=False)

    try:
        image = _decode(source, size)
    except Exception as exc:
        logger.warning("Could not decode preview for %s: %s", source, exc)
        return Thumbnail(
            path=_ensure_placeholder(
                thumbs_dir,
                _PLACEHOLDER_VIDEO if is_video else _PLACEHOLDER_BROKEN,
                size,
                "▶" if is_video else "?",
            ),
            is_placeholder=True,
            error=str(exc),
        )

    _save(image, cache_path)
    return Thumbnail(path=cache_path, is_placeholder=False)


@dataclass(slots=True)
class EvictionReport:
    """Outcome of :func:`evict_lru`."""

    scanned_files: int = 0
    scanned_bytes: int = 0
    evicted_files: int = 0
    evicted_bytes: int = 0


def cache_size(root: Path) -> int:
    """Total bytes of cached thumbnails and previews under ``root``."""
    total = 0
    for path in cache_dir_for(root).rglob("*.jpg"):
        with contextlib.suppress(OSError):  # replaced or evicted meanwhile
            total += path.stat().st_size
    return total


def evict_lru(root: Path, *, max_bytes: int) -> EvictionReport:
    """Trim the on-disk thumbnail cache under ``root`` to at most ``max_bytes``.

    Deletes the least-recently-generated cache files first (see the module docstring for why
    "recently generated" rather than "recently viewed" — a deliberate trade-off to keep cache
    lookups side-effect-free). The two shared placeholders (video icon, broken-decode icon)
    are never evicted: they're tiny, shared by every video/broken file in the library, and
    regenerating them buys nothing. A missing cache directory is a no-op, not an error —
    nothing has been cached yet.
    """
    thumbs_dir = cache_dir_for(root)
    report = EvictionReport()
    if not thumbs_dir.is_dir():
        return report

    candidates: list[tuple[float, int, Path]] = []
    for path in thumbs_dir.rglob("*.jpg"):
        if path.name in (_PLACEHOLDER_VIDEO, _PLACEHOLDER_BROKEN):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        report.scanned_files += 1
        report.scanned_bytes += stat.st_size
        candidates.append((stat.st_mtime, stat.st_size, path))

    if report.scanned_bytes <= max_bytes:
        return report

    candidates.sort(key=lambda c: c[0])  # oldest generated first
    remaining = report.scanned_bytes
    for _mtime, size, path in candidates:
        if remaining <= max_bytes:
            break
        try:
            path.unlink()
        except OSError as exc:
            logger.warning("Could not evict thumbnail cache entry %s: %s", path, exc)
            continue
        remaining -= size
        report.evicted_files += 1
        report.evicted_bytes += size
    return report
