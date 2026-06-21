# Prompt 09 — GUI: Organize view

**Phase:** Rewrite · **Depends on:** 03 (organizer core), 08 (shell + workers/log bus) ·
**Hand to:** one agent.

## Context

Build the marquee screen: organizing photos into `YEAR/MM/` folders. The core engine
(`core/organizer.Organizer`, plan + execute) and the GUI threading/log spine
(`gui/workers.py`, `gui/log_bus.py`) already exist. This view only wires them to widgets.

## Goal

A `gui/views/organize.py` that lets the user pick source + destination, choose options,
**preview the plan** (dry-run), then run it — with live progress and live logs, never
freezing the UI.

## UI / behavior

- Source dir picker + destination dir picker (with browse buttons, remembering last paths
  from Settings).
- Options: **Move vs Copy** toggle, **Duplicate policy** (Skip / Rename / Replace),
  **Dry run** checkbox.
- **Preview button** → runs `Organizer.plan(...)` on a worker and shows the resulting
  `PlannedMove`s in a table (source → `YEAR/MM/dest`, action, taken-date, and the
  date *source* so users can spot files dated only by filesystem). No disk writes.
- **Organize button** → runs `execute(plan)` on a worker (respecting the Dry-run checkbox),
  driving the status-bar progress bar and the shared log panel.
- A summary area showing `OperationResult` (processed / skipped-duplicates / failed, total
  size, duration, avg speed) when done; list failed files with a "retry failed" affordance.
- A visible **Cancel** button wired to the worker's cooperative cancel.

## Constraints

- All core calls go through the prompt-08 worker pattern; **no core work on the UI thread**,
  **no widget access from the worker thread**, **no `print`** (logs flow through the log
  bus). Disable the run buttons while a job is in flight.
- The view must not import `core` internals beyond the public `Organizer` API and `models`.
- Persist last-used paths/options through the Settings mechanism (prompt 10/Settings).

## Done when

- User can preview a plan, see the YEAR/MM destinations in a table without writing anything,
  then run (or dry-run) with live progress + logs and a correct summary.
- Cancel works mid-run. UI stays responsive throughout. `ruff` + `mypy` clean;
  `pytest-qt` smoke test loads the view.
