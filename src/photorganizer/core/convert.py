"""RAW -> JPG batch conversion.

Ports ``raw_to_jpg.py``: demosaic each RAW with ``rawpy`` and encode a high-quality JPG
with ``imageio``, mirroring the source directory structure under the destination.

Differences from the legacy script:

- An existing JPG is never overwritten by default: in a folder of RAW+JPG pairs it is the
  camera's own picture, not an old conversion. With ``overwrite`` the old file goes to the trash.
- The output carries the RAW's camera, exposure, date, and GPS metadata, and the pixels are
  rotated the way the camera was held.
- The JPG appears under its real name only once it is complete.
- The output's modification time is set from the RAW's capture date.
- A bad RAW is logged and skipped; the batch continues.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import imageio
import rawpy
from PIL import Image

from photorganizer.core import history
from photorganizer.core.busy import one_at_a_time
from photorganizer.core.dates import resolve_taken_date
from photorganizer.core.index import CancellableToken, _null_token
from photorganizer.core.scan import is_apple_double, walk_files
from photorganizer.core.trash import TrashSession
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import RAW_FORMATS, DateResult, OperationResult

logger = logging.getLogger(__name__)

DEFAULT_QUALITY = 95

_EXIF_IFD = 0x8769
_GPS_IFD = 0x8825
_DATE_TIME_ORIGINAL = 36867
#: Main-image tags worth carrying over. Everything else there describes the RAW's own layout.
_KEEP_MAIN_TAGS = (270, 271, 272, 306, 315, 33432)  # description, make, model, date, artist, (c)
#: Exif tags that would be wrong or broken in the JPG: maker notes (internal offsets), pixel
#: dimensions, interoperability pointer.
_DROP_EXIF_TAGS = frozenset({37500, 40962, 40963, 40965})


def _postprocess(raw: Any) -> Any:
    """Demosaic a RAW with the legacy high-quality settings, rotated upright."""
    return raw.postprocess(
        use_camera_wb=True,
        demosaic_algorithm=rawpy.DemosaicAlgorithm.AHD,
        output_bps=16,
        no_auto_bright=True,
        output_color=rawpy.ColorSpace.sRGB,
        bright=1.0,
    )


def _exif_for_jpg(source: Path, date: DateResult) -> bytes:
    """EXIF block for the JPG converted from ``source`` (best effort, never raises)."""
    out = Image.Exif()
    exif_ifd = out.get_ifd(_EXIF_IFD)
    try:
        with Image.open(source) as img:
            original = img.getexif()
            out.update({tag: original[tag] for tag in _KEEP_MAIN_TAGS if tag in original})
            exif_ifd.update(
                {k: v for k, v in original.get_ifd(_EXIF_IFD).items() if k not in _DROP_EXIF_TAGS}
            )
            out.get_ifd(_GPS_IFD).update(original.get_ifd(_GPS_IFD))
        encoded = out.tobytes()
        if len(encoded) < 65_000:  # must fit one JPEG segment
            return encoded
    except Exception as exc:  # Pillow can't open every RAW flavour, or re-encode every tag
        logger.debug("Could not copy metadata of %s: %s", source, exc)

    minimal = Image.Exif()
    if date.source not in ("filesystem", "now"):
        minimal.get_ifd(_EXIF_IFD)[_DATE_TIME_ORIGINAL] = date.taken.strftime("%Y:%m:%d %H:%M:%S")
    return minimal.tobytes()


def _convert_one(source: Path, dest: Path, quality: int, replaced: TrashSession) -> None:
    """Convert a single RAW file to a JPG at ``dest`` (raises on failure)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with rawpy.imread(str(source)) as raw:
        rgb16 = _postprocess(raw)
    rgb8 = (rgb16 / 256).astype("uint8")
    date = resolve_taken_date(source)

    # The encoder picks the format from the extension, so the temp name has to end in .jpg.
    tmp = dest.with_name(f"{dest.stem}.porg-tmp.jpg")
    try:
        imageio.imsave(
            str(tmp),
            rgb8,
            quality=quality,
            optimize=True,
            subsampling="4:4:4",
            exif=_exif_for_jpg(source, date),
        )
        # Preserve the capture date on the output so a later Organize pass dates it correctly.
        try:
            taken = date.taken.timestamp()
            os.utime(tmp, (taken, taken))
        except (OSError, OverflowError, ValueError) as exc:
            logger.warning("Could not set capture time on %s: %s", dest, exc)
        if dest.exists():
            replaced.send(dest)
        tmp.replace(dest)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _plan_outputs(source: Path, dest: Path) -> list[tuple[Path, Path]]:
    """Pair every RAW under ``source`` with its output path under ``dest``.

    Two RAWs that differ only by extension (``a.cr2``, ``a.dng``) would map to the same
    ``a.jpg``; all but the first get the extension in their name (``a_dng.jpg``).
    """
    by_output: defaultdict[Path, list[Path]] = defaultdict(list)
    for path in walk_files(source):
        if path.suffix.lower() in RAW_FORMATS and path.is_file():
            if is_apple_double(path, _safe_size(path)):
                continue
            by_output[(dest / path.relative_to(source)).with_suffix(".jpg")].append(path)
    pairs: list[tuple[Path, Path]] = []
    for output, raws in by_output.items():
        for i, raw in enumerate(raws):
            name = f"{output.stem}_{raw.suffix[1:].lower()}.jpg" if i else output.name
            pairs.append((raw, output.with_name(name)))
    return pairs


@one_at_a_time("a conversion to JPG", "dest")
def convert_raw_to_jpg(
    source: Path,
    dest: Path,
    *,
    quality: int = DEFAULT_QUALITY,
    overwrite: bool = False,
    reporter: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> OperationResult:
    """Convert every RAW file under ``source`` into a JPG under ``dest``.

    The source tree structure is mirrored: ``source/a/b/x.cr2`` -> ``dest/a/b/x.jpg``.
    Never deletes the source RAW. A RAW whose JPG already exists is skipped, unless
    ``overwrite`` is set: then the old JPG is moved to the trash of ``dest``. Returns an
    :class:`OperationResult` summarising the batch; cancelling stops before the next file.
    """
    token = is_cancelled if is_cancelled is not None else _null_token
    quality = max(1, min(100, quality))
    outputs = _plan_outputs(source, dest)

    result = OperationResult()
    log_and_report(
        logger,
        reporter,
        logging.INFO,
        f"Converting {len(outputs)} RAW file(s) at quality {quality}",
    )
    reporter.on_start(total_files=len(outputs), total_bytes=0)

    start = time.time()
    with TrashSession(dest, "convert-replace") as replaced:
        for raw_path, out_path in outputs:
            if token.is_cancelled():
                result.cancelled = True
                break
            size = _safe_size(raw_path)
            if out_path.exists() and not overwrite:
                log_and_report(logger, reporter, logging.INFO, f"Skipping (exists): {out_path}")
                result.skipped += 1
                reporter.on_file(raw_path, size)
                continue
            try:
                _convert_one(raw_path, out_path, quality, replaced)
                log_and_report(
                    logger, reporter, logging.INFO, f"Converted {raw_path} -> {out_path}"
                )
                result.processed += 1
                result.total_bytes += size
            except Exception as exc:
                log_and_report(
                    logger, reporter, logging.ERROR, f"Failed to convert {raw_path}: {exc}"
                )
                result.failed += 1
                result.failed_files.append(raw_path)
            reporter.on_file(raw_path, size)
    result.operation_id = replaced.operation_id

    result.duration_seconds = time.time() - start
    if result.processed:
        text = f"{history.count(result.processed, 'RAW photo')} converted to JPG in {dest}."
        history.note(text, dest)
    reporter.on_done(result)
    return result


def _safe_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0
