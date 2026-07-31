# Prompt 10 — Resilience & performance at scale

**Phase:** Robustness · **Depends on:** rewrite complete (benefits every prior
prompt; run late so gains apply to sync/import too). Supersedes sketches 20.4–20.5.
**Recommended model:** Claude Sonnet

## Goal

The library will grow for decades and long operations (organize a 30k-file backlog,
first-time index build, drive sync over USB) will be interrupted — laptop sleep,
unplugged drive, impatient Ctrl-C. Two properties: **(a) every long operation is
resumable** — re-running continues instead of restarting; **(b) the pipeline is fast
at 10k+ files** — measured, not assumed.

## Context you must respect

- Plan/execute split and copy-verify-rename safety ordering already guarantee no
  *corruption* on interrupt; this prompt adds *continuation* on top — don't weaken
  the former for the latter.
- Core stays frontend-agnostic; cancellation stays cooperative via the polled token.
- Don't invent a new persistence mechanism if prompt 01's `.photorganizer/` SQLite
  exists — a `journal` table (or sibling db) in the same location is fine.

## 10.1 — Operation journal / resume

- Long executes (organize, convert, import, sync) write a lightweight journal:
  operation id + kind + parameters-hash at start; per-file outcome
  (done/failed/skipped) as they complete; a final "finished" mark.
- On a fresh run with **identical parameters** over a tree containing an unfinished
  journal, offer resume: skip files journaled as done (cheap re-validation: the
  destination exists with expected size), re-attempt failures, continue the
  remainder. CLI: `--resume/--no-resume` (interactive prompt when a journal is found
  and neither given); GUI: a "Resume previous run?" dialog on entering the view.
- `retry-failed`: after a completed-with-failures run, re-execute **only** the
  journaled failures (CLI subcommand or flag; GUI button on the completion state —
  the GUI views already show failure lists; wire them to this).
- Journals are per-library, capped (keep last N operations), and cleaned by the same
  retention pass as trash (prompt 05) if it exists.
- Parameter changes (different template, different policy) invalidate resume — a
  stale journal must never make a *different* operation skip files.

## 10.2 — Performance pass

- **Benchmark first.** Add `tests/benchmarks/` (or a `make bench` script) that
  generates a synthetic library (10k+ small files with real EXIF — extend
  `conftest.py` generators) and times: scan, date-resolution, organize plan+execute,
  index build (01), index-based compare (02). Record baseline numbers in the PR.
- Known wins to implement (verify each against the baseline; drop any that doesn't
  measure up):
  1. **Batch exiftool.** One `exiftool` subprocess per file is the dominant cost for
     RAW/video-heavy trees. Use `-stay_open` daemon mode or many-files-per-invocation
     batching behind the existing `core/dates.py` API (callers unchanged).
  2. **Parallel hashing/date-resolution.** Thread pool for the I/O-bound scan/hash
     phase (index build, import hashing) with a worker count that respects spinning
     disks (Settings-able, conservative default) — parallel random reads can *hurt*
     HDDs; the benchmark must cover both a parallel and serial run so the tradeoff
     is documented.
  3. **Progress throttling.** `ProgressReporter.on_file` fires per file; ensure GUI
     signal traffic and rich redraws are coalesced (emit at most ~20 updates/sec)
     so reporting never bottlenecks the operation.
- Correctness is non-negotiable: all existing tests pass unchanged; parallel paths
  produce results identical to serial (test compares outputs).

## Edge cases
- Journal exists but the tree changed underneath (files moved manually): re-validation
  catches missing destinations and re-processes rather than trusting the journal.
- Two app instances on the same library: journal/index writes must not corrupt
  (SQLite handles locking; verify with a test that a second writer fails gracefully
  or queues, not corrupts).
- exiftool daemon dies mid-run: transparent restart, per-file failure at worst.

## Done when
- Kill an organize mid-run (test: cancel token after N files) → re-run with resume
  skips the done files, completes the rest, final tree identical to an uninterrupted
  run (hash-compare test).
- `retry-failed` re-runs only journaled failures (test plants two failing files).
- A parameters-changed re-run refuses to resume the stale journal.
- Benchmark script runs in CI-feasible time and the PR documents before/after
  numbers, including the exiftool-batching win and the HDD-vs-parallel note.
- Progress emission is measurably coalesced (unit test on the throttle).
- `ruff` + `mypy` clean; no correctness regressions.
