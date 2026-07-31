# Photo Organizer — Phase 2 Prompts (Sync, Import & Quality of Life)

> **This file is context, not a task.** Each numbered file in this folder is a
> self-contained prompt you hand to a fresh LLM agent. Run them roughly in order;
> dependencies are noted at the top of each prompt. Read this once to understand the
> destination, then hand out the numbered prompts.

## Where the project stands

The app was rewritten from a Tkinter monolith into a clean `src/` layout (see
`docs/rewrite/` for that history — prompts 01–10 are implemented on branch `rewrite-v2`;
`11-tests.md` and `12-packaging.md` from that folder should be finished before or in
parallel with this phase). The current architecture, which **every prompt here builds
on and must not break**:

```
src/photorganizer/
  logging_setup.py   # central logging; two-tier (raw file log + curated user messages)
  models.py          # MediaFile, PlannedMove, DateResult, OperationResult, enums
  events.py          # ProgressReporter protocol (on_start/on_file/on_log/on_done)
  core/              # GUI/CLI-agnostic: scan, dates, organizer, dedupe, clean, convert
  cli/               # Typer CLI (main.py) + RichProgressReporter (progress.py)
  gui/               # PySide6: app shell, log_bus, workers (QtProgressReporter,
                     # Worker, CancelToken), views/{organize,clean,convert,settings}
tests/               # pytest; conftest.py builds synthetic photos with real EXIF
```

## Why this phase exists (the owner's goals, verbatim intent)

The photos and videos this app manages are **memories the owner wants to keep for
decades**. Everything here serves that:

1. **Safe long-term storage.** The owner keeps two copies of the library on two
   different hard drives and wants to **sync 2+ drives and verify they are identical
   and nothing is missing** — including detecting silent corruption (bitrot). This is
   the headline feature of this phase (prompts 01–03).
2. **Easy aggregation.** Photos arrive from a phone, a camera, SD cards, downloads.
   Importing them into the `YEAR/MM/` library should be one safe, guided step
   (prompt 04).
3. **Safe handling.** Destructive operations (dedupe, blur/small/blank cleaners) must
   be reversible (prompt 05) and reviewable before deletion (prompt 06).
4. **Easy navigation.** Understand what the library contains (prompt 07) and browse
   it visually (prompt 08).
5. **Better organization.** Configurable folder layout, trustworthy dates, and keeping
   RAW+JPG / Live-Photo pairs together (prompt 09).
6. **Robustness at scale.** Long operations must survive interruption and stay fast on
   tens of thousands of files (prompt 10).

## Prompt index

| #  | File                              | Theme                | Depends on |
|----|-----------------------------------|----------------------|------------|
| 01 | `01-checksum-index.md`            | Storage safety       | rewrite    |
| 02 | `02-sync-engine.md`               | Storage safety       | 01         |
| 03 | `03-sync-cli-gui.md`              | Storage safety       | 02         |
| 04 | `04-import-wizard.md`             | Aggregation          | 01         |
| 05 | `05-undo-trash.md`                | Safe handling        | rewrite    |
| 06 | `06-duplicate-review.md`          | Safe handling        | 05         |
| 07 | `07-library-dashboard.md`         | Navigation           | 01         |
| 08 | `08-gallery-browser.md`           | Navigation           | rewrite    |
| 09 | `09-date-quality-and-templates.md`| Organization         | rewrite    |
| 10 | `10-resilience-performance.md`    | Robustness           | rewrite    |
| 11 | `11-plugin-interface.md`          | Extensibility        | rewrite    |
| 12 | `12-cloud-backup-plugin.md`       | Storage safety       | 11, 01     |
| 13 | `13-similar-photos.md`            | Safe handling        | 05, 06     |
| 14 | `14-date-fixer.md`                | Organization         | 09 (pairs) |
| 15 | `15-events-albums.md`             | Navigation           | 08         |
| 16 | `16-rediscovery-export.md`        | Navigation / QoL     | 08         |
| 17 | `17-ai-plugin.md`                 | Extensibility        | 11, 01, 08 |

Prompts 01→02→03 are a strict chain, as is 11→{12,17}. Everything else is independent
and can run in any order (respecting the listed dependency). Suggested order for the
11–17 batch by value: 11 → 12 (off-site third copy completes 3-2-1 backup), 13
(reclaim space before paying to back it up), 14, 15, 16, 17.

**Supersedes:** these prompts replace and expand the sketches in
`docs/rewrite/20-improvements.md`, `docs/rewrite/30-new-features.md`, and
`docs/rewrite/90-future-plugins.md`
(20.1–20.5 → prompt 09/10; 30.1 → 05; 30.2 → 06; 30.3 → 07; 30.4 → 02/03; 30.6 → 04;
90.0 → 11; 90.1 → 12; 90.2 → 17). `20.6` (thumbnails/theme polish) is absorbed by
prompt 08. Treat those legacy files as historical notes only.

## Cross-cutting rules every agent MUST follow

1. **No `print()` in `core/`, `cli/`, or `gui/`.** Use `logging.getLogger(__name__)`;
   user-facing progress lines go through `events.log_and_report`.
2. **Core stays frontend-agnostic.** `core/` must not import PySide6 or Typer. Progress
   flows through the `ProgressReporter` protocol; cancellation through a polled token
   (see `gui/workers.CancelToken` — core accepts any object with `is_cancelled()`).
3. **Plan / execute separation.** Any operation that moves, copies, deletes, or writes
   files is split into a pure `plan()` (touches nothing, returns typed dataclasses) and
   an `execute(plan)` — dry-run is `plan` without `execute` and is first-class in every
   CLI command and GUI view.
4. **Never endanger originals.** Copy-then-verify-then-(maybe)-delete ordering wherever
   data moves between disks. An interrupted operation must never leave the library in a
   state where a file exists nowhere.
5. **GUI work runs on the prompt-08 worker spine** (`Worker` + `QtProgressReporter` +
   log bus). No new threading mechanisms; no widget access off the UI thread.
6. **Type-hinted, `ruff` + `mypy` clean**, formatted with `ruff format`, and every new
   behavior gets tests using the synthetic-photo fixtures in `tests/conftest.py`.
7. **New models live in `models.py`** (or a sibling module) as frozen dataclasses;
   new persistent state (indexes, manifests, journals) is documented in the prompt and
   stored in a well-known per-library location, never scattered.
