"""Configurable destination-folder templates for the organizer (prompt 09).

A template is a small, validated string like ``"{year}/{month}"`` (the default — exactly
today's hardcoded ``<dest>/YEAR/MM/`` layout) that resolves to a *relative*, multi-segment
path from a file's resolved capture date (and its :class:`~photorganizer.models.MediaKind`).
``/`` in the template marks a folder boundary; everything else is either literal text or a
``{field}`` placeholder.

Validation happens at parse time — before any scanning/planning — so a typo surfaces
immediately as a clear, actionable :class:`TemplateError` rather than mid-run or as a
mysteriously wrong destination:

- unknown fields (only :data:`KNOWN_FIELDS` are recognized)
- empty path segments (a leading/trailing/doubled ``/``)
- ``..`` anywhere (path traversal)
- a ``/`` inside a ``{field}`` brace (a field can't itself introduce a folder boundary)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import TypeAlias

from photorganizer.models import MediaKind

#: Fields a template may reference, resolved from the file's resolved capture date (and kind).
KNOWN_FIELDS: frozenset[str] = frozenset({"year", "month", "month_name", "day", "kind"})

#: Exactly today's hardcoded ``<dest>/YEAR/MM/`` layout.
DEFAULT_TEMPLATE = "{year}/{month}"

# English month names, independent of the runtime locale (unlike ``%B``/``calendar.month_name``,
# which are locale-sensitive) — "2023-07" must always render as "July".
_MONTH_NAMES: tuple[str, ...] = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


#: Folders at the top of a library that are kept apart from the photos: the import from a phone
#: fills them, and organizing the library must not empty them again.
SCREENSHOTS_FOLDER = "Screenshots"
CHATS_FOLDER = "Chats"
SEPARATE_FOLDERS: frozenset[str] = frozenset({SCREENSHOTS_FOLDER, CHATS_FOLDER})


class TemplateError(ValueError):
    """Raised for an invalid destination-folder template, with an actionable message."""


@dataclass(frozen=True, slots=True)
class _Field:
    name: str


_Part: TypeAlias = str | _Field
_Segment: TypeAlias = tuple[_Part, ...]


def _tokenize(template: str) -> list[_Segment]:
    """Split ``template`` into segments of literal/field parts; raise on malformed syntax."""
    segments: list[list[_Part]] = []
    current: list[_Part] = []
    literal = ""
    field = ""
    in_field = False

    def flush_literal() -> None:
        nonlocal literal
        if literal:
            current.append(literal)
            literal = ""

    for ch in template:
        if ch == "{":
            if in_field:
                raise TemplateError(f"Invalid template {template!r}: nested '{{' inside a field.")
            flush_literal()
            in_field = True
            field = ""
        elif ch == "}":
            if not in_field:
                raise TemplateError(f"Invalid template {template!r}: unmatched '}}'.")
            if not field:
                raise TemplateError(f"Invalid template {template!r}: empty field '{{}}'.")
            if field not in KNOWN_FIELDS:
                raise TemplateError(
                    f"Invalid template {template!r}: unknown field '{{{field}}}'. "
                    f"Known fields: {', '.join(sorted(KNOWN_FIELDS))}."
                )
            current.append(_Field(field))
            in_field = False
        elif ch == "/":
            if in_field:
                raise TemplateError(
                    f"Invalid template {template!r}: a field cannot contain '/' "
                    f"(found inside '{{{field}'); '/' is a folder separator between fields, "
                    "not part of a field name."
                )
            flush_literal()
            segments.append(current)
            current = []
        elif in_field:
            field += ch
        else:
            literal += ch

    if in_field:
        raise TemplateError(f"Invalid template {template!r}: unterminated field (missing '}}').")
    flush_literal()
    segments.append(current)
    return [tuple(seg) for seg in segments]


@lru_cache(maxsize=64)
def _parse_cached(template: str) -> tuple[_Segment, ...]:
    """Validate and tokenize ``template``, caching the (small, bounded) result.

    A call that raises is never cached (``lru_cache`` only memoizes successful returns), so
    invalid templates re-validate every time — a non-issue since they're the error path.
    """
    if not template or not template.strip():
        raise TemplateError("Template must not be empty.")
    if ".." in template:
        raise TemplateError(f"Invalid template {template!r}: '..' is not allowed (path traversal).")

    segments = _tokenize(template)
    for segment in segments:
        if not segment:
            raise TemplateError(
                f"Invalid template {template!r}: empty path segment (from a leading/trailing "
                "or doubled '/')."
            )
    return tuple(segments)


def validate_template(template: str) -> None:
    """Validate ``template``, raising :class:`TemplateError` with a clear message if invalid."""
    _parse_cached(template)


def kept_folder(folder: PurePosixPath, expected: PurePosixPath) -> PurePosixPath | None:
    """The folder that a file in ``folder`` was put into on purpose, or ``None``.

    Both paths are relative to the library; ``expected`` is where the file's date says it goes.
    Two kinds of folders are deliberate: those in :data:`SEPARATE_FOLDERS`, and an album inside
    the right date folder, like ``2024/12/Christmas``. A folder the template could have made
    (``2024/12/25``, ``2024/December``) is no album.
    """
    if folder.parts and folder.parts[0] in SEPARATE_FOLDERS:
        return PurePosixPath(folder.parts[0])
    if folder == expected or not folder.is_relative_to(expected):
        return None
    album = folder.parts[len(expected.parts)]
    if album.isdigit() or album in _MONTH_NAMES or album in {kind.value for kind in MediaKind}:
        return None
    return expected / album


def render_template(template: str, taken: datetime, kind: MediaKind) -> Path:
    """Render ``template`` against a resolved capture ``taken`` date (and file ``kind``).

    Returns a *relative* multi-segment path — join it onto a destination root. Raises
    :class:`TemplateError` if ``template`` is invalid (call :func:`validate_template` up front,
    e.g. at construction time, to fail fast before any scanning/planning).
    """
    segments = _parse_cached(template)
    values: dict[str, str] = {
        "year": str(taken.year),
        "month": f"{taken.month:02d}",
        "month_name": _MONTH_NAMES[taken.month - 1],
        "day": f"{taken.day:02d}",
        "kind": kind.value,
    }
    parts: list[str] = []
    for segment in segments:
        parts.append("".join(values[p.name] if isinstance(p, _Field) else p for p in segment))
    return Path(*parts)
