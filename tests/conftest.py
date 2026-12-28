"""Shared pytest fixtures.

Synthetic-media fixtures for hermetic, fast, deterministic testing:
- make_jpeg() — Pillow-written JPEG with optional EXIF DateTimeOriginal
- make_blurry_jpeg() / make_sharp_jpeg() — for blur cleaner
- make_small_jpeg() — under dimension threshold
- make_dng_jpg_pair() — .jpg + stub .dng sharing base name
- photo_tree — messy source dir with varied EXIF dates, duplicates, bursts, etc.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import numpy as np
import piexif
import pytest
from PIL import Image

from photorganizer.core import disks, drive_health, udisks


@pytest.fixture(scope="session", autouse=True)
def _isolate_log_dir(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Redirect log files to a throwaway dir so file-logging tests stay hermetic.

    The CLI (and GUI) enable file logging, which would otherwise write to the developer's
    real per-user state directory during the test run.
    """
    os.environ["PHOTORGANIZER_LOG_DIR"] = str(tmp_path_factory.mktemp("logs"))


@pytest.fixture(autouse=True)
def _no_real_drives(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests away from the drives that happen to be plugged into this computer."""
    monkeypatch.setattr(disks, "external_drives", lambda: [])
    monkeypatch.setattr(disks, "attached", frozenset)
    monkeypatch.setattr(drive_health, "check", lambda _folder: drive_health.UNKNOWN)
    # Nothing may ever reach the real service: it could close or repair a drive.
    monkeypatch.setattr(udisks, "_PROGRAM", "/no/such/busctl")


@pytest.fixture
def make_jpeg(tmp_path: Path) -> callable:
    """Create a JPEG on disk with optional EXIF DateTimeOriginal.

    Args:
        path: Where to write the file (parent dirs created).
        dt: Capture datetime; if None, no EXIF is written.
        size: (width, height) in pixels.
        color: RGB tuple for the image content.
        quality: JPEG quality (1-100).

    Returns:
        The Path object that was written.
    """

    def _fn(
        path: Path,
        *,
        dt: datetime | None = None,
        size: tuple[int, int] = (256, 256),
        color: tuple[int, int, int] = (128, 128, 128),
        quality: int = 95,
    ) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGB", size, color=color)

        if dt is not None:
            stamp = dt.strftime("%Y:%m:%d %H:%M:%S").encode()
            exif = {
                "0th": {},
                "Exif": {piexif.ExifIFD.DateTimeOriginal: stamp},
                "GPS": {},
                "1st": {},
                "thumbnail": None,
            }
            img.save(path, "JPEG", exif=piexif.dump(exif), quality=quality)
        else:
            img.save(path, "JPEG", quality=quality)

        return path

    return _fn


@pytest.fixture
def make_blurry_jpeg(tmp_path: Path) -> callable:
    """Create a blurry JPEG (solid color -> Laplacian variance ~0).

    Args:
        path: Where to write.
        size: (width, height).
        color: RGB tuple for the flat fill.

    Returns:
        The Path that was written.
    """

    def _fn(
        path: Path,
        *,
        size: tuple[int, int] = (256, 256),
        color: tuple[int, int, int] = (128, 128, 128),
    ) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, color=color).save(path, "JPEG", quality=95)
        return path

    return _fn


@pytest.fixture
def make_sharp_jpeg(tmp_path: Path) -> callable:
    """Create a sharp JPEG (high-frequency noise -> high Laplacian variance).

    Args:
        path: Where to write.
        size: (width, height).

    Returns:
        The Path that was written.
    """

    def _fn(
        path: Path,
        *,
        size: tuple[int, int] = (256, 256),
    ) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        arr = np.random.randint(0, 256, (size[1], size[0], 3), dtype=np.uint8)
        Image.fromarray(arr, "RGB").save(path, "JPEG", quality=95)
        return path

    return _fn


@pytest.fixture
def make_small_jpeg(tmp_path: Path) -> callable:
    """Create a JPEG under the typical dimension threshold.

    Args:
        path: Where to write.
        size: (width, height); both should be < threshold (typically 500px).

    Returns:
        The Path that was written.
    """

    def _fn(
        path: Path,
        *,
        size: tuple[int, int] = (100, 100),
        color: tuple[int, int, int] = (128, 128, 128),
    ) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, color=color).save(path, "JPEG", quality=95)
        return path

    return _fn


@pytest.fixture
def make_dng_jpg_pair(tmp_path: Path) -> callable:
    """Create a .jpg + stub .dng pair sharing a base name.

    The DNG is a stub (just bytes), but co-located as a real RAW file would be.

    Args:
        base_path: Directory and base name (e.g., Path(/tmp)/"photo").
                   The function writes "photo.jpg" and "photo.dng".
        dt: Optional EXIF date for the JPG.

    Returns:
        Tuple of (jpg_path, dng_path).
    """

    def _fn(
        base_path: Path,
        *,
        dt: datetime | None = None,
    ) -> tuple[Path, Path]:
        base_path.parent.mkdir(parents=True, exist_ok=True)

        jpg = base_path.with_suffix(".jpg")
        dng = base_path.with_suffix(".dng")

        # Write JPG with optional EXIF
        if dt is not None:
            stamp = dt.strftime("%Y:%m:%d %H:%M:%S").encode()
            exif = {
                "0th": {},
                "Exif": {piexif.ExifIFD.DateTimeOriginal: stamp},
                "GPS": {},
                "1st": {},
                "thumbnail": None,
            }
            Image.new("RGB", (16, 16)).save(jpg, "JPEG", exif=piexif.dump(exif))
        else:
            Image.new("RGB", (16, 16)).save(jpg, "JPEG")

        # Write stub DNG
        dng.write_bytes(b"stub-raw-bytes")

        return jpg, dng

    return _fn


@pytest.fixture
def photo_tree(
    tmp_path: Path,
    make_jpeg: callable,
    make_blurry_jpeg: callable,
    make_sharp_jpeg: callable,
    make_small_jpeg: callable,
    make_dng_jpg_pair: callable,
) -> Path:
    """A messy source directory for integration testing.

    Structure:
        source/
            has_exif/                # Photos with real EXIF dates
                2021-07-09.jpg       # 2021/07
                2023-12-01.jpg       # 2023/12
                2020-01-15.jpg       # 2020/01
            no_exif/                 # Falls back to filesystem date
                old.jpg              # mtime 2019/05
            duplicates/
                same_name_collision/  # Same name, same month -> rename
                    folder1/a.jpg     # 2022/03
                    folder2/a.jpg     # 2022/03, different content
                exact_duplicate/      # Byte-for-byte duplicate
                    original.jpg      # 2021/06
                    copy.jpg          # 2021/06, identical
            burst/                   # Burst sequence (must not dedupe)
                IMG_0001.jpg         # 2022/04
                IMG_0002.jpg         # 2022/04, same size, different content
                IMG_0003.jpg         # 2022/04
            blur_test/
                sharp.jpg            # High Laplacian variance
                blurry.jpg           # ~0 variance (flat color)
            small_test/
                tiny.jpg             # 100x100
                normal.jpg           # 800x800
            dng_pairs/
                photo.jpg            # Has shadowing RAW
                photo.dng
                lone.jpg             # No RAW sibling

    Returns:
        The source directory Path.
    """
    src = tmp_path / "source"
    has_exif = src / "has_exif"
    no_exif = src / "no_exif"
    dup = src / "duplicates"
    burst = src / "burst"
    blur = src / "blur_test"
    small = src / "small_test"
    pairs = src / "dng_pairs"

    # Has EXIF dates
    make_jpeg(has_exif / "2021-07-09.jpg", dt=datetime(2021, 7, 9, 10, 0, 0))
    make_jpeg(has_exif / "2023-12-01.jpg", dt=datetime(2023, 12, 1, 8, 0, 0))
    make_jpeg(has_exif / "2020-01-15.jpg", dt=datetime(2020, 1, 15, 14, 30, 0))

    # No EXIF -> filesystem date
    no_exif_jpg = make_jpeg(no_exif / "old.jpg", dt=None)  # No EXIF
    mtime = datetime(2019, 5, 20, 7, 8, 9)
    os.utime(no_exif_jpg, (mtime.timestamp(), mtime.timestamp()))

    # Name collision (same name, same month, different content)
    make_jpeg(
        dup / "same_name_collision" / "folder1" / "a.jpg",
        dt=datetime(2022, 3, 10),
        color=(200, 0, 0),
        size=(256, 256),
    )
    make_jpeg(
        dup / "same_name_collision" / "folder2" / "a.jpg",
        dt=datetime(2022, 3, 15),
        color=(0, 0, 200),
        size=(256, 256),
    )

    # Exact duplicate (same content, same size) - must be >= 1024 bytes for dedupe
    orig = make_jpeg(
        dup / "exact_duplicate" / "original.jpg",
        dt=datetime(2021, 6, 5),
        color=(50, 50, 50),
        size=(512, 512),
    )
    copy = dup / "exact_duplicate" / "copy.jpg"
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(orig.read_bytes())
    # Make copy slightly newer so original is kept as oldest
    os.utime(copy, (orig.stat().st_mtime + 1, orig.stat().st_mtime + 1))

    # Burst sequence (same size, different content -> NOT duplicates)
    make_jpeg(burst / "IMG_0001.jpg", dt=datetime(2022, 4, 1), color=(1, 1, 1))
    make_jpeg(burst / "IMG_0002.jpg", dt=datetime(2022, 4, 1), color=(2, 2, 2))
    make_jpeg(burst / "IMG_0003.jpg", dt=datetime(2022, 4, 1), color=(3, 3, 3))

    # Blur test
    make_sharp_jpeg(blur / "sharp.jpg")
    make_blurry_jpeg(blur / "blurry.jpg")

    # Small test
    make_small_jpeg(small / "tiny.jpg", size=(100, 100))
    make_jpeg(small / "normal.jpg", size=(800, 800))

    # DNG+JPG pairs
    make_dng_jpg_pair(pairs / "photo", dt=datetime(2023, 1, 10))
    make_jpeg(pairs / "lone.jpg", dt=datetime(2023, 1, 11))

    return src


@pytest.fixture(autouse=True)
def _no_exiftool(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Keep date resolution deterministic: EXIF or filesystem only, never exiftool.

    This autouse fixture applies to all tests except those marked with @pytest.mark.exiftool_test,
    ensuring we don't accidentally depend on the exiftool binary being present.
    """
    if request.node.get_closest_marker("exiftool_test"):
        return

    from photorganizer.core import dates

    monkeypatch.setattr(dates, "_exiftool_is_available", lambda: False)


@pytest.fixture(autouse=True)
def _no_leftover_workers(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """End a GUI test's background jobs with it, so none runs into the next test.

    A test that fails mid-job closes its window with the job running. Nobody is there to answer
    "Stop it and close?", so answer yes instead of hanging the whole run.
    """
    if "photorganizer.gui.app" in sys.modules:
        from photorganizer.gui.window import AppWindow

        monkeypatch.setattr(AppWindow, "_confirm_close_dialog", lambda _self: True)
    yield
    workers = sys.modules.get("photorganizer.gui.workers")
    if workers is not None:
        workers.stop_all_workers()
