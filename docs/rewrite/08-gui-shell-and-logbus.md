# Prompt 08 — GUI shell, threading, and the log bus (fixes the log bug)

**Phase:** Rewrite · **Depends on:** 01 · **Hand to:** one agent.

## Context

The #1 GUI complaint: **logs don't reliably appear**. Root cause in legacy
`photo_organizer_app.py`: every worker `print()`s, and the GUI captures stdout by
redirecting `sys.stdout` from *background threads* (a `PrintRedirector` class copy-pasted
into each `_*_thread`). That races and drops output. We fix it structurally here.

This prompt builds the PySide6 application shell + a correct threading/logging spine.
**No business logic** beyond wiring — the per-feature views come in prompts 09–10.

## Goal

A PySide6 app window with sidebar/tab navigation (Organize · Clean · Convert · Settings),
a **persistent log panel**, and a robust pattern for running `core/` operations off the UI
thread with progress + logs flowing to the UI **on the main thread only**.

## Build these

1. **`gui/log_bus.py`** — a `logging.Handler` subclass (`QtLogHandler`) that wraps a
   `QObject` exposing a `record = Signal(str, int)` (message, levelno). On `emit()`, it
   *emits the Qt signal* (thread-safe across threads via Qt's queued connections) instead
   of touching widgets directly. The main window connects this signal to append to the log
   panel. Register it via `logging_setup.configure_logging(extra_handlers=[handler])`.
   **This replaces stdout redirection entirely.**

2. **`gui/workers.py`** — a generic worker to run a core callable on a `QThread` (or
   `QThreadPool`+`QRunnable`). Provide a `ProgressReporter` implementation
   (`QtProgressReporter`) that turns `on_start/on_file/on_done` into Qt signals
   (`started`, `progress(int,int)`, `finished(OperationResult)`, `failed(str)`). All UI
   updates happen in slots on the main thread. The worker must be cancellable (cooperative
   cancel flag the core loop checks) and must never update widgets directly.

3. **`gui/app.py`** — the `QMainWindow`: navigation (a `QStackedWidget` + sidebar, or
   `QTabWidget`), a status bar with a `QProgressBar`, and a dockable/bottom **log panel**
   (read-only `QPlainTextEdit`) that shows the formatted records from `QtLogHandler`, with
   a level filter and a "clear"/"copy" action. A `main()` that calls
   `configure_logging(extra_handlers=[QtLogHandler()])`, creates the app, shows the window.
   Apply a clean modern style (e.g. Fusion + a tuned palette, or `qdarktheme` if added as a
   dep) so it feels smooth — the explicit reason we left Tkinter.

## Constraints

- **Zero `print`.** All user-visible logging goes through `logging` → `QtLogHandler` →
  signal → log panel.
- **No widget is ever touched from a worker thread.** Cross-thread communication is signals
  only. This is the contract that makes logs reliable.
- Views (prompts 09–10) plug into this shell; design the shell so adding a view is trivial
  (a base `OperationView` interface is welcome).
- Long operations must keep the UI responsive (no blocking the event loop) and show live
  progress + live logs.

## Done when

- App launches, shows the four sections, a status bar, and a live log panel.
- A throwaway demo task that logs from a worker thread shows its messages in the panel in
  real time, with the UI staying responsive and a working progress bar.
- Cancelling the demo task stops it promptly.
- `ruff` + `mypy` clean; `pytest-qt` smoke test instantiates the main window headless.
