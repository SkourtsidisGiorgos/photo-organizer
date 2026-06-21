"""Tests for the two-tier logging policy: raw logs to file, curated messages to frontends."""

from __future__ import annotations

import gzip
import logging
import logging.handlers
from pathlib import Path

import pytest

from photorganizer import events, logging_setup
from photorganizer.logging_setup import (
    UserMessageFilter,
    configure_logging,
    set_level,
)


@pytest.fixture(autouse=True)
def _clean_logging() -> None:
    logging_setup._reset_for_tests()
    yield
    logging_setup._reset_for_tests()


# --- File logging --------------------------------------------------------------------


def test_raw_logs_written_to_file(tmp_path: Path) -> None:
    configure_logging(level=logging.INFO, log_dir=tmp_path)
    logging.getLogger("photorganizer.test").debug("a raw diagnostic line")

    for handler in logging.getLogger("photorganizer").handlers:
        handler.flush()

    log_file = tmp_path / "photorganizer.log"
    assert log_file.exists()
    assert "a raw diagnostic line" in log_file.read_text()


def test_file_handler_captures_debug_even_when_display_level_higher(tmp_path: Path) -> None:
    configure_logging(level=logging.WARNING, log_dir=tmp_path)
    set_level(logging.WARNING)
    logging.getLogger("photorganizer.test").debug("still recorded to file")

    for handler in logging.getLogger("photorganizer").handlers:
        handler.flush()

    assert "still recorded to file" in (tmp_path / "photorganizer.log").read_text()


def test_rotation_compacts_with_gzip(tmp_path: Path) -> None:
    configure_logging(log_dir=tmp_path)
    file_handler = next(
        h
        for h in logging.getLogger("photorganizer").handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
    )
    (tmp_path / "photorganizer.log").write_text("seed\n")
    file_handler.doRollover()

    compacted = tmp_path / "photorganizer.log.1.gz"
    assert compacted.exists()
    with gzip.open(compacted, "rt") as fh:
        assert "seed" in fh.read()


def test_retention_bound(tmp_path: Path) -> None:
    configure_logging(log_dir=tmp_path)
    file_handler = next(
        h
        for h in logging.getLogger("photorganizer").handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
    )
    assert file_handler.backupCount == 5  # bounded retention


# --- Curation filter -----------------------------------------------------------------


def test_user_message_filter_passes_marked_and_warnings() -> None:
    f = UserMessageFilter()

    plain_info = logging.LogRecord("photorganizer", logging.INFO, __file__, 0, "noise", None, None)
    assert f.filter(plain_info) is False

    warning = logging.LogRecord("photorganizer", logging.WARNING, __file__, 0, "warn", None, None)
    assert f.filter(warning) is True

    user_info = logging.LogRecord("photorganizer", logging.INFO, __file__, 0, "useful", None, None)
    user_info.photorganizer_user = True
    assert f.filter(user_info) is True


def test_extra_handlers_are_curated(tmp_path: Path) -> None:
    seen: list[str] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.getMessage())

    handler = _Collector()
    configure_logging(level=logging.INFO, extra_handlers=[handler])

    logger = logging.getLogger("photorganizer.test")
    logger.info("routine diagnostic")  # plain INFO -> filtered out of the display handler
    events.log_and_report(logger, events.NULL_REPORTER, logging.INFO, "useful update")
    logger.warning("a warning")

    assert "routine diagnostic" not in seen
    assert "useful update" in seen  # marked user-facing by log_and_report
    assert "a warning" in seen


def test_rich_handler_not_curated_only_extra(tmp_path: Path) -> None:
    # The CLI's own handler stream should not get the curation filter; only extra_handlers do.
    seen: list[str] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.getMessage())

    handler = _Collector()
    configure_logging(level=logging.INFO, extra_handlers=[handler], curate_extra_handlers=False)

    logging.getLogger("photorganizer.test").info("routine diagnostic")
    assert "routine diagnostic" in seen  # not curated when disabled
