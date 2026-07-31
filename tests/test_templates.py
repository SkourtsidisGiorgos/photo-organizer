"""Tests for the configurable destination-folder template (prompt 09)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from photorganizer.core import templates
from photorganizer.core.templates import TemplateError
from photorganizer.models import MediaKind

_SAMPLE = datetime(2023, 7, 4, 10, 30, 0)


def test_default_template_matches_legacy_year_month_layout() -> None:
    assert templates.DEFAULT_TEMPLATE == "{year}/{month}"
    rendered = templates.render_template(templates.DEFAULT_TEMPLATE, _SAMPLE, MediaKind.IMAGE)
    assert rendered == Path("2023") / "07"


def test_month_name_field_renders_full_english_name() -> None:
    rendered = templates.render_template("{year}/{month_name}", _SAMPLE, MediaKind.IMAGE)
    assert rendered == Path("2023") / "July"


def test_day_and_kind_fields() -> None:
    rendered = templates.render_template(
        "{year}/{month}/{day}/{kind}", _SAMPLE, MediaKind.RAW
    )
    assert rendered == Path("2023") / "07" / "04" / "raw"


def test_literal_text_around_fields_is_preserved() -> None:
    rendered = templates.render_template("{year}-{month}/{kind}s", _SAMPLE, MediaKind.IMAGE)
    assert rendered == Path("2023-07") / "images"


@pytest.mark.parametrize(
    "template",
    [
        "{yeer}/{month}",  # unknown field
        "{year}/{unknown_field}",
    ],
)
def test_unknown_field_rejected(template: str) -> None:
    with pytest.raises(TemplateError, match="unknown field"):
        templates.validate_template(template)


@pytest.mark.parametrize(
    "template",
    [
        "/year/{month}",
        "{year}//{month}",
        "{year}/{month}/",
        "",
        "   ",
    ],
)
def test_empty_segment_rejected(template: str) -> None:
    with pytest.raises(TemplateError):
        templates.validate_template(template)


def test_path_traversal_rejected() -> None:
    with pytest.raises(TemplateError, match="\\.\\."):
        templates.validate_template("{year}/../{month}")


def test_separator_inside_field_rejected() -> None:
    with pytest.raises(TemplateError, match="/"):
        templates.validate_template("{year/month}")


def test_unterminated_field_rejected() -> None:
    with pytest.raises(TemplateError, match="unterminated"):
        templates.validate_template("{year}/{month")


def test_unmatched_closing_brace_rejected() -> None:
    with pytest.raises(TemplateError, match="unmatched"):
        templates.validate_template("year}/{month}")


def test_valid_template_does_not_raise() -> None:
    templates.validate_template("{year}/{month}/{day}")
    templates.validate_template(templates.DEFAULT_TEMPLATE)
