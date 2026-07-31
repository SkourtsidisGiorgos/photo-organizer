# Prompt 03 — Sync frontends (CLI commands + GUI Sync view)

**Phase:** Storage safety · **Depends on:** prompt 02 (sync engine)
**Recommended model:** Claude Sonnet

## Goal

Expose the sync engine to both frontends so the owner's real workflow is effortless:
plug in the backup drive, see exactly how the two copies differ, reconcile with one
action, and get an unambiguous "your drives are identical" confirmation.

## Context you must respect

- CLI: `cli/main.py` (Typer). Follow existing patterns — `RichProgressReporter`,
  `log_result`, destructive commands default to dry-run with a clear banner and an
  explicit flag to execute.
- GUI: PySide6. New view in `gui/views/sync.py`, registered in the `gui/app.py` shell
  navigation like organize/clean/convert. All engine calls run through `gui/workers.py`
  (`Worker` + `QtProgressReporter` + `CancelToken`); logs surface via the log bus.
  Never touch widgets off the UI thread.
- The engine's plan/execute split maps directly: "preview" renders `compare()`/`plan()`
  output; the execute button feeds resolved plans to `execute()`.

## Requirements

### CLI
```
photorganizer sync compare <root_a> <root_b>       # diff table, no changes ever
photorganizer sync run <root_a> <root_b>           # additive mode; dry-run by default
    [--mode additive|mirror] [--allow-delete] [--execute]
photorganizer sync verify <root_a> <root_b>        # exit 0 iff content-identical
```
- `compare` prints a readable rich table grouped by class (missing in A / missing in B
  / mismatch / corrupt) with counts and total bytes per group; large groups summarize
  with a `--full` flag to list everything.
- `run` without `--execute` prints the plan (what would be copied where, bytes,
  anything needing a decision) and exits. `mismatch`/`corrupt` entries cannot be
  auto-resolved in additive mode from the CLI — print them and instruct the user to
  resolve in the GUI or pass explicit `--resolve keep-a|keep-b` (applies to all, with
  a confirmation prompt).
- `mirror --allow-delete --execute` re-prompts for confirmation listing the number of
  files that will be quarantined from B (skippable with `--yes` for scripts).
- `verify` output ends with one unmistakable line:
  `IDENTICAL: 12,345 files, 456.7 GB on both drives` or
  `DIFFERENT: 3 missing on B, 1 mismatch — run 'sync compare' for details`.

### GUI Sync view
- Two path pickers (A: primary, B: backup) with recent-pair memory (QSettings, same
  mechanism the other views use), a mode selector (additive default / mirror), and a
  prominent **Compare** button.
- Compare runs in a worker with progress ("hashing 2,341/12,000 …" — index update
  dominates; surface it honestly). Results land in a grouped table: sections for
  missing-in-A, missing-in-B, mismatches, corruption; columns for relative path, size,
  and per-side hash/mtime where relevant.
- Mismatch/corruption rows get an inline resolution control (Keep A / Keep B / Skip);
  corruption rows pre-select the healthy side and are visually flagged (this is the
  "your disk is dying" signal — make it impossible to miss).
- A summary bar: "A: 12,340 files · B: 12,338 · 5 to copy to B (1.2 GB) · 2 need
  decision". The **Sync** button is disabled while undecided rows remain (additive) and
  shows a confirmation dialog for mirror-with-delete.
- Execution shows per-file progress + bytes/sec via `QtProgressReporter`, is cancellable,
  and finishes with a **Verify identical** follow-up action; success renders an
  unambiguous green "Drives are identical" state with counts.
- Empty-diff compare goes straight to the green identical state.

## Edge cases
- One or both roots disappear mid-operation (drive unplugged): worker surfaces a clear
  error, view returns to a re-runnable state, no crash.
- Very large diffs (10k+ rows): table must stay responsive (chunked/model-based
  population, not one row-widget per file).
- Re-running compare after a sync must not require restarting the app or re-picking
  paths.

## Done when
- Full CLI round-trip works on two synthetic libraries: `compare` shows the seeded
  differences, `run --execute` reconciles, `verify` exits 0 with the IDENTICAL line.
- GUI: compare → resolve a mismatch → sync → verify flow works end-to-end with live
  progress and logs in the log pane; mirror deletion is confirmed and quarantines.
- CLI dry-run remains the default everywhere; nothing writes without `--execute`.
- Tests: CLI commands via Typer's runner (plan output, exit codes, confirmation
  gating); GUI view logic with the same approach used by `tests/test_gui_organize.py`
  (offscreen Qt, worker wiring, table population, button enable/disable rules).
- `ruff` + `mypy` clean; no `print`; no widget access off the UI thread.
