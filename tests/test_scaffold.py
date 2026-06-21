"""Smoke tests proving the scaffold (prompt 01) is wired correctly."""

from __future__ import annotations

import importlib
import logging

import pytest


@pytest.mark.parametrize(
    "module",
    [
        "photorganizer",
        "photorganizer.logging_setup",
        "photorganizer.models",
        "photorganizer.events",
        "photorganizer.core.organizer",
        "photorganizer.core.dates",
        "photorganizer.core.scan",
        "photorganizer.core.dedupe",
        "photorganizer.core.clean",
        "photorganizer.core.convert",
        "photorganizer.cli.main",
        "photorganizer.gui.app",
    ],
)
def test_modules_import(module: str) -> None:
    importlib.import_module(module)


def test_supported_formats_match_legacy() -> None:
    from photorganizer.models import RAW_FORMATS, SUPPORTED, VIDEO_FORMATS

    # A few representative suffixes ported from the legacy organizer.
    assert {".jpg", ".png", ".gif"} <= SUPPORTED
    assert ".dng" in RAW_FORMATS
    assert ".mov" in VIDEO_FORMATS


def test_configure_logging_is_idempotent() -> None:
    from photorganizer.logging_setup import ROOT_LOGGER_NAME, configure_logging

    logger = logging.getLogger(ROOT_LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)

    configure_logging()
    count = len(logger.handlers)
    configure_logging()
    # Calling twice must not stack duplicate handlers.
    assert len(logger.handlers) == count


def test_callback_progress_reporter_routes_events() -> None:
    from photorganizer.events import CallbackProgressReporter
    from photorganizer.models import OperationResult

    seen: list[str] = []
    reporter = CallbackProgressReporter(
        on_start=lambda f, b: seen.append("start"),
        on_done=lambda r: seen.append("done"),
    )
    reporter.on_start(1, 10)
    reporter.on_done(OperationResult())
    assert seen == ["start", "done"]


def test_no_print_in_core() -> None:
    """Guards the legacy 'logs don't appear' regression: core must not use print()."""
    import ast
    from pathlib import Path

    import photorganizer.core as core_pkg

    core_dir = Path(core_pkg.__file__).parent
    offenders: list[str] = []
    for py in core_dir.glob("*.py"):
        tree = ast.parse(py.read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
            ):
                offenders.append(f"{py.name}:{node.lineno}")
    assert not offenders, f"print() found in core: {offenders}"
