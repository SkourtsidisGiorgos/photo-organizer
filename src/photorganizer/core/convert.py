"""RAW -> JPG batch conversion.

Ports ``raw_to_jpg.py``: demosaic each RAW with ``rawpy`` and encode a high-quality JPG
with ``imageio``, mirroring the source directory structure under the destination. The RAW
postprocess settings and the 16-bit -> 8-bit downscaling are preserved verbatim.

Improvements over the legacy script:

- ``skip_existing`` avoids re-converting when the destination JPG already exists.
- The output's modification time is set from the RAW's capture date (via
  :func:`photorganizer.core.dates.resolve_taken_date`) so a later Organize pass files the
  JPG into the correct ``YEAR/MM`` folder even though JPGs carry no original EXIF here.
- A bad RAW is logged and skipped; the batch continues.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

import imageio
import rawpy

from photorganizer.core.dates import resolve_taken_date
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import RAW_FORMATS, OperationResult

logger = logging.getLogger(__name__)

DEFAULT_QUALITY = 95


def _postprocess(raw: Any) -> Any:
    """Demosaic a RAW with the legacy high-quality settings."""
    return raw.postprocess(
        use_camera_wb=True,
        demosaic_algorithm=rawpy.DemosaicAlgorithm.AHD,  # type: ignore[attr-defined]
        output_bps=16,
        no_auto_bright=True,
        output_color=rawpy.ColorSpace.sRGB,  # type: ignore[attr-defined]
        bright=1.0,
        user_flip=0,
    )


def _convert_one(source: Path, dest: Path, quality: int) -> None:
    """Convert a single RAW file to a JPG at ``dest`` (raises on failure)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with rawpy.imread(str(source)) as raw:
        rgb16 = _postprocess(raw)
    rgb8 = (rgb16 / 256).astype("uint8")
    imageio.imsave(str(dest), rgb8, quality=quality, optimize=True, subsampling="4:4:4")

    # Preserve the capture date on the output so a later Organize pass dates it correctly.
    try:
        taken = resolve_taken_date(source).taken.timestamp()
        os.utime(dest, (taken, taken))
    except OSError as exc:
        logger.warning("Could not set capture time on %s: %s", dest, exc)


def convert_raw_to_jpg(
    source: Path,
    dest: Path,
    *,
    quality: int = DEFAULT_QUALITY,
    skip_existing: bool = False,
    reporter: ProgressReporter = NULL_REPORTER,
) -> OperationResult:
    """Convert every RAW file under ``source`` into a JPG under ``dest``.

    The source tree structure is mirrored: ``source/a/b/x.cr2`` -> ``dest/a/b/x.jpg``.
    Never deletes the source RAW. Returns an :class:`OperationResult` summarising the batch.
    """
    quality = max(1, min(100, quality))
    raws = [p for p in source.rglob("*") if p.is_file() and p.suffix.lower() in RAW_FORMATS]

    result = OperationResult()
    log_and_report(
        logger, reporter, logging.INFO, f"Converting {len(raws)} RAW file(s) at quality {quality}"
    )
    reporter.on_start(total_files=len(raws), total_bytes=0)

    start = time.time()
    for raw_path in raws:
        out_path = (dest / raw_path.relative_to(source)).with_suffix(".jpg")
        size = _safe_size(raw_path)
        if skip_existing and out_path.exists():
            log_and_report(logger, reporter, logging.INFO, f"Skipping (exists): {out_path}")
            result.skipped += 1
            reporter.on_file(raw_path, size)
            continue
        try:
            _convert_one(raw_path, out_path, quality)
            log_and_report(logger, reporter, logging.INFO, f"Converted {raw_path} -> {out_path}")
            result.processed += 1
            result.total_bytes += size
        except Exception as exc:
            log_and_report(logger, reporter, logging.ERROR, f"Failed to convert {raw_path}: {exc}")
            result.failed += 1
            result.failed_files.append(raw_path)
        reporter.on_file(raw_path, size)

    result.duration_seconds = time.time() - start
    reporter.on_done(result)
    return result


def _safe_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0
