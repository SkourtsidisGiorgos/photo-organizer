"""Headless smoke tests for the GUI shell, log bus, and worker spine (prompt 08).

These run under ``QT_QPA_PLATFORM=offscreen`` via ``pytest-qt``. They prove the structural
fix for the legacy "logs don't appear" bug: a record logged through the package logger reaches
the log panel widget, and a core callable run on a worker thread reports progress/finish (and
honours cancellation) via Qt signals only — never touching widgets directly.
"""

from __future__ import annotations

import logging
import time

from PySide6.QtWidgets import QApplication

from photorganizer.gui.app import MainWindow
from photorganizer.gui.log_bus import QtLogHandler
from photorganizer.gui.workers import CancelToken, QtProgressReporter, Worker
from photorganizer.logging_setup import configure_logging
from photorganizer.models import OperationResult


def test_log_record_reaches_panel(qtbot) -> None:
    handler = QtLogHandler()
    configure_logging(extra_handlers=[handler])
    window = MainWindow(handler)
    qtbot.addWidget(window.window)

    logger = logging.getLogger("photorganizer.tests.gui")
    logger.warning("hello from a logger")

    QApplication.processEvents()
    assert "hello from a logger" in window.log_panel.text.toPlainText()

    # Tear down the handler so it doesn't leak into other tests.
    logging.getLogger("photorganizer").removeHandler(handler)


def test_log_panel_level_filter() -> None:
    from photorganizer.gui.app import LogPanel

    panel = LogPanel()
    panel.append_record("a debug line", logging.DEBUG)
    panel.append_record("an info line", logging.INFO)
    # Default filter is INFO: debug hidden, info shown.
    text = panel.text.toPlainText()
    assert "an info line" in text
    assert "a debug line" not in text

    # Lower the filter to DEBUG and re-render: debug becomes visible.
    panel.level_combo.setCurrentText("Debug")
    text = panel.text.toPlainText()
    assert "a debug line" in text and "an info line" in text


def test_worker_runs_and_finishes(qtbot) -> None:
    reporter = QtProgressReporter()

    def job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
        from pathlib import Path

        rep.on_start(2, 0)
        for _ in range(2):
            rep.on_file(Path("x"), 1)
        return OperationResult(processed=2)

    worker = Worker(job, reporter)

    results: list[OperationResult] = []
    reporter.finished.connect(results.append)

    with qtbot.waitSignal(reporter.finished, timeout=2000):
        worker.start()

    worker.wait(2000)
    assert results and results[0].processed == 2


def test_worker_cancellation(qtbot) -> None:
    reporter = QtProgressReporter()

    def long_job(rep: QtProgressReporter, cancel: CancelToken) -> OperationResult:
        from pathlib import Path

        rep.on_start(1000, 0)
        processed = 0
        for _ in range(1000):
            if cancel.is_cancelled():
                break
            rep.on_file(Path("x"), 1)
            processed += 1
            time.sleep(0.001)
        return OperationResult(processed=processed)

    worker = Worker(long_job, reporter)
    results: list[OperationResult] = []
    reporter.finished.connect(results.append)

    with qtbot.waitSignal(reporter.finished, timeout=2000):
        worker.start()
        worker.cancel()

    worker.wait(2000)
    # Cancellation should stop the loop well before all 1000 iterations complete.
    assert results and results[0].processed < 1000
