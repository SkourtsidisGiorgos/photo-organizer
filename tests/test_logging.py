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


def test_rich_handler_writes_to_stderr_not_stdout() -> None:
    """Commands like `stats --json` write data to stdout; a log line landing there too
    would corrupt it for any pipe/redirect. The CLI's RichHandler must target stderr."""
    configure_logging(rich=True)

    handler = next(
        h for h in logging.getLogger("photorganizer").handlers if type(h).__name__ == "RichHandler"
    )
    assert handler.console.stderr is True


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


# --- Core logging contract -----------------------------------------------------


def test_no_print_in_core_modules(tmp_path: Path) -> None:
    """Guard test: core modules must emit through logging, never print().

    This protects the original regression where logs didn't appear in the UI because
    code used print() instead of logging. The check is simple: grep for "print(" in
    the core source files.
    """
    from pathlib import Path

    core_dir = Path(__file__).parent.parent / "src" / "photorganizer" / "core"
    if not core_dir.exists():
        pytest.skip("core dir not found")

    violations = []
    for py_file in core_dir.rglob("*.py"):
        text = py_file.read_text()
        # Ignore lines that are comments or strings (heuristic: # " or ')
        for i, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if "print(" in stripped and not stripped.startswith("#"):
                # Could be inside a string literal; allow it if the line contains both "
                # quotes around the print (likely a docstring or example)
                if '"' in stripped or "'" in stripped:
                    # Check if print( is actually part of the code or just a string
                    if "print(" in stripped.split('"')[0] and "print(" in stripped.split("'")[0]:
                        violations.append(f"{py_file.relative_to(core_dir)}:{i}: {line.strip()}")
                else:
                    violations.append(f"{py_file.relative_to(core_dir)}:{i}: {line.strip()}")

    assert not violations, "Found print() calls in core modules:\n" + "\n".join(violations)


def test_level_applies_to_what_is_shown_not_to_the_file(tmp_path: Path) -> None:
    """--quiet and the Log level setting had no effect while the log file was on."""
    shown: list[str] = []

    class Panel(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            shown.append(record.getMessage())

    logger = configure_logging(level=logging.WARNING, extra_handlers=[Panel()], log_dir=tmp_path)
    events.log_and_report(logger, events.NULL_REPORTER, logging.INFO, "too quiet")
    set_level(logging.INFO)
    events.log_and_report(logger, events.NULL_REPORTER, logging.INFO, "now shown")
    set_level(logging.ERROR)
    logger.warning("hidden again")

    assert shown == ["now shown"]
    for handler in logger.handlers:
        handler.flush()
    text = (tmp_path / "photorganizer.log").read_text()
    assert "too quiet" in text and "hidden again" in text


def test_configuring_twice_does_not_print_twice(capsys: pytest.CaptureFixture[str]) -> None:
    for _ in range(3):
        logger = configure_logging(level=logging.INFO, rich=True)
    logger.info("only once")
    assert capsys.readouterr().err.count("only once") == 1
