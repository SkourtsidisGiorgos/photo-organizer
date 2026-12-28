"""Three cleaners ported from the legacy scripts into one cohesive module.

Each operation has a pure *find* step (returns candidates, no side effects) and an *apply*
step that deletes only when ``delete=True`` (default dry-run), logging every removal and
reporting via :mod:`photorganizer.events`.

- Blur: Laplacian-variance sharpness (``blur_detector.py``); score below ``threshold`` is
  blurry. Lower threshold = more aggressive.
- Small images: largest side below ``max_dimension`` (``small_image_cleaner.py``).
- DNG+JPG pairs: the JPG a camera saves alongside its DNG is redundant (``dng_jpg_cleaner.py``);
  the JPG is removed, the RAW kept. Camera counters wrap around and reset, so the same file name
  means nothing by itself: a pair must be in the same folder and taken at the same moment.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import cv2
from PIL import Image

from photorganizer.core import history, remove, trash
from photorganizer.core.dates import resolve_taken_date
from photorganizer.core.index import CancellableToken, _null_token, digest_lookup
from photorganizer.core.scan import is_apple_double, walk_files
from photorganizer.events import NULL_REPORTER, ProgressReporter, log_and_report
from photorganizer.models import OperationResult

logger = logging.getLogger(__name__)

_BLUR_FORMATS = {".jpg", ".jpeg", ".png", ".bmp"}
_SMALL_FORMATS = {".jpg", ".jpeg", ".png", ".gif", ".bmp"}
_JPG_FORMATS = {".jpg", ".jpeg"}
_RAW_PAIR_FORMATS = {".dng"}

DEFAULT_BLUR_THRESHOLD = 100.0
DEFAULT_MAX_DIMENSION = 400

# A RAW and its JPG carry the same capture time; allow for one being written a moment later.
_SAME_SHOT_WINDOW = timedelta(seconds=5)


@dataclass(slots=True)
class BlurCandidate:
    path: Path
    score: float
    size: int


@dataclass(slots=True)
class SmallCandidate:
    path: Path
    dimensions: tuple[int, int]
    size: int


@dataclass(slots=True)
class PairCandidate:
    """A redundant JPG (``jpg``) shadowed by a kept RAW sibling (``raw``)."""

    jpg: Path
    raw: Path
    size: int


# --- Shared deletion scaffold --------------------------------------------------------


def _apply_deletions(
    root: Path,
    kind: str,
    paths_and_sizes: Sequence[tuple[Path, int]],
    *,
    delete: bool,
    reporter: ProgressReporter,
    noun: str,
) -> OperationResult:
    """Delete (or preview) a sequence of ``(path, size)`` candidates.

    Deletion never unlinks directly: matching files are moved into the managed trash
    (:mod:`photorganizer.core.trash`) as one operation under ``root``, so a bad run stays
    recoverable via ``undo``.
    """
    result = OperationResult()
    total_bytes = sum(size for _, size in paths_and_sizes)
    result.total_bytes = total_bytes

    verb = "Deleting" if delete else "Would delete (dry run)"
    log_and_report(
        logger,
        reporter,
        logging.INFO,
        f"{verb} {len(paths_and_sizes)} {noun} ({total_bytes} bytes)",
    )
    reporter.on_start(total_files=len(paths_and_sizes), total_bytes=total_bytes)

    if not delete:
        for path, size in paths_and_sizes:
            log_and_report(logger, reporter, logging.INFO, f"Would delete {path}")
            result.processed += 1
            reporter.on_file(path, size)
    elif paths_and_sizes:
        manifest = trash.trash(
            root,
            kind,
            [path for path, _ in paths_and_sizes],
            index_lookup=digest_lookup(root),
            reporter=reporter,
        )
        trashed = {tf.original_path for tf in manifest.files if tf.status == "trashed"}
        for path, size in paths_and_sizes:
            if path in trashed:
                log_and_report(logger, reporter, logging.INFO, f"Moved to trash: {path}")
                result.processed += 1
            else:
                log_and_report(logger, reporter, logging.ERROR, f"Failed to trash {path}")
                result.failed += 1
                result.failed_files.append(path)
            reporter.on_file(path, size)
        result.operation_id = manifest.operation_id
        if result.processed:
            history.note(f"{result.processed:,} {noun} deleted (moved to the trash).", root)
        log_and_report(
            logger,
            reporter,
            logging.INFO,
            f"Trash operation {manifest.operation_id} — undo with "
            f"'photorganizer undo {root} {manifest.operation_id}'",
        )

    reporter.on_done(result)
    return result


def _iter_files(directory: Path, suffixes: set[str]) -> list[Path]:
    out: list[Path] = []
    for path in walk_files(directory):
        if path.suffix.lower() not in suffixes:
            continue
        try:
            if path.is_file() and not is_apple_double(path, path.stat().st_size):
                out.append(path)
        except OSError as exc:
            logger.warning("Skipping unreadable file %s: %s", path, exc)
    return out


def _each(
    paths: list[Path], reporter: ProgressReporter, is_cancelled: CancellableToken | None
) -> Iterator[Path]:
    """Yield ``paths`` one by one, reporting progress and stopping early when cancelled."""
    token = is_cancelled if is_cancelled is not None else _null_token
    reporter.on_start(total_files=len(paths), total_bytes=0)
    for path in paths:
        if token.is_cancelled():
            return
        yield path
        reporter.on_file(path, 0)


def _safe_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


# --- Blur ----------------------------------------------------------------------------


def get_blur_score(image_path: Path) -> float:
    """Laplacian-variance sharpness score; lower = blurrier.

    Returns ``inf`` for images OpenCV cannot read, so callers skip them rather than delete.
    """
    try:
        img = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE)
        if img is None:
            raise ValueError("OpenCV failed to load image")
        return float(cv2.Laplacian(img, cv2.CV_64F).var())
    except Exception as exc:
        logger.warning("Could not score %s: %s", image_path, exc)
        return float("inf")


def find_blurry_images(
    directory: Path,
    *,
    threshold: float = DEFAULT_BLUR_THRESHOLD,
    reporter: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> list[BlurCandidate]:
    """Find images whose sharpness score is below ``threshold`` (blurriest first)."""
    candidates: list[BlurCandidate] = []
    for path in _each(_iter_files(directory, _BLUR_FORMATS), reporter, is_cancelled):
        score = get_blur_score(path)
        if score == float("inf"):
            continue
        if score < threshold:
            candidates.append(BlurCandidate(path=path, score=score, size=_safe_size(path)))
    candidates.sort(key=lambda c: c.score)
    return candidates


def clean_blurry_images(
    directory: Path,
    *,
    threshold: float = DEFAULT_BLUR_THRESHOLD,
    delete: bool = False,
    candidates: Sequence[BlurCandidate] | None = None,
    reporter: ProgressReporter = NULL_REPORTER,
) -> OperationResult:
    """Remove blurry images. Pass ``candidates`` to act on exactly the ones already reviewed."""
    if candidates is None:
        candidates = find_blurry_images(directory, threshold=threshold)
    return _apply_deletions(
        directory,
        "clean-blur",
        [(c.path, c.size) for c in candidates],
        delete=delete,
        reporter=reporter,
        noun="blurry image(s)",
    )


# --- Small images --------------------------------------------------------------------


def get_image_dimensions(file_path: Path) -> tuple[int, int]:
    """Return ``(width, height)``; ``(0, 0)`` if the image can't be read."""
    try:
        with Image.open(file_path) as img:
            return img.size
    except Exception as exc:
        logger.warning("Could not read dimensions of %s: %s", file_path, exc)
        return (0, 0)


def find_small_images(
    directory: Path,
    *,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    reporter: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> list[SmallCandidate]:
    """Find images whose largest side is ``<= max_dimension``."""
    candidates: list[SmallCandidate] = []
    for path in _each(_iter_files(directory, _SMALL_FORMATS), reporter, is_cancelled):
        width, height = get_image_dimensions(path)
        if (width, height) == (0, 0):
            continue
        if width <= max_dimension and height <= max_dimension:
            candidates.append(
                SmallCandidate(path=path, dimensions=(width, height), size=_safe_size(path))
            )
    return candidates


def clean_small_images(
    directory: Path,
    *,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    delete: bool = False,
    candidates: Sequence[SmallCandidate] | None = None,
    reporter: ProgressReporter = NULL_REPORTER,
) -> OperationResult:
    """Remove small images. Pass ``candidates`` to act on exactly the ones already reviewed."""
    if candidates is None:
        candidates = find_small_images(directory, max_dimension=max_dimension)
    return _apply_deletions(
        directory,
        "clean-small",
        [(c.path, c.size) for c in candidates],
        delete=delete,
        reporter=reporter,
        noun="small image(s)",
    )


# --- DNG + JPG pairs -----------------------------------------------------------------


def _same_shot(jpg: Path, raw: Path) -> bool:
    """Whether two same-named files are the same photo, as far as their dates can tell.

    Only a *contradiction* between two real capture dates rules a pair out; file timestamps
    say when something was copied, not when it was taken.
    """
    dates = [resolve_taken_date(path) for path in (jpg, raw)]
    if any(date.source in ("filesystem", "now") for date in dates):
        return True
    return abs(dates[0].taken - dates[1].taken) <= _SAME_SHOT_WINDOW


def find_dng_jpg_pairs(
    directory: Path,
    *,
    reporter: ProgressReporter = NULL_REPORTER,
    is_cancelled: CancellableToken | None = None,
) -> list[PairCandidate]:
    """Find JPGs that duplicate a DNG of the same name in the same folder."""
    by_name: dict[tuple[Path, str], list[Path]] = defaultdict(list)
    for path in _iter_files(directory, _JPG_FORMATS | _RAW_PAIR_FORMATS):
        by_name[path.parent, path.stem].append(path)

    raw_of: dict[Path, Path] = {}
    for files in by_name.values():
        raws = [f for f in files if f.suffix.lower() in _RAW_PAIR_FORMATS and _safe_size(f) > 0]
        if raws:
            raw_of.update({f: raws[0] for f in files if f.suffix.lower() in _JPG_FORMATS})

    pairs: list[PairCandidate] = []
    for jpg in _each(list(raw_of), reporter, is_cancelled):
        raw = raw_of[jpg]
        if _same_shot(jpg, raw):
            pairs.append(PairCandidate(jpg=jpg, raw=raw, size=_safe_size(jpg)))
        else:
            logger.info("Keeping %s: taken at a different time than %s", jpg, raw.name)
    return pairs


def _with_raw(pairs: Sequence[PairCandidate], reporter: ProgressReporter) -> list[PairCandidate]:
    """The pairs whose RAW is still there. The JPG of any other one is the only copy left."""
    there = [p for p in pairs if _safe_size(p.raw) > 0]
    if len(there) < len(pairs):
        log_and_report(
            logger,
            reporter,
            logging.WARNING,
            f"Keeping {len(pairs) - len(there)} JPG(s): the RAW is no longer there",
        )
    return there


def delete_pairs(
    root: Path,
    pairs: Sequence[PairCandidate],
    *,
    other_root: Path | None = None,
    reporter: ProgressReporter = NULL_REPORTER,
) -> remove.RemoveReport:
    """Delete the JPGs of ``pairs``, on both drives if ``other_root`` is the other one.

    On neither drive does a JPG go whose RAW isn't there.
    """
    raws = {p.jpg: [p.raw] for p in _with_raw(pairs, reporter)}
    return remove.delete_selected(
        root, list(raws), other_root=other_root, kept=raws, reporter=reporter
    )


def clean_dng_jpg_pairs(
    directory: Path,
    *,
    delete: bool = False,
    candidates: Sequence[PairCandidate] | None = None,
    reporter: ProgressReporter = NULL_REPORTER,
) -> OperationResult:
    """Remove JPGs that have a RAW. Pass ``candidates`` to act on exactly the reviewed ones.

    A reviewed JPG whose RAW is gone by now is the only copy left, so it stays.
    """
    found = find_dng_jpg_pairs(directory) if candidates is None else candidates
    pairs = _with_raw(found, reporter)
    return _apply_deletions(
        directory,
        "clean-pairs",
        [(p.jpg, p.size) for p in pairs],
        delete=delete,
        reporter=reporter,
        noun="redundant JPG(s) paired with RAW",
    )


# Convenience: a registry the CLI/GUI can iterate over.
CLEANERS: dict[str, Callable[..., OperationResult]] = {
    "blur": clean_blurry_images,
    "small": clean_small_images,
    "pairs": clean_dng_jpg_pairs,
}
