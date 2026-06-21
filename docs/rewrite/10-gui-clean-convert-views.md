# Prompt 10 — GUI: Clean view, Convert view, Settings

**Phase:** Rewrite · **Depends on:** 04, 05, 06 (cores), 08 (shell) · **Hand to:** one agent.

## Context

With the shell, log bus, and worker pattern (prompt 08) and the organize view (prompt 09)
done, fill the remaining screens. Same rules: core runs on workers, logs flow through the
log bus, no `print`, no widget access off the UI thread.

## Build

### Clean view (`gui/views/clean.py`)
One screen with sub-sections (sub-tabs or an accordion) for the four cleaners:
- **Duplicates** (`core/dedupe`): dir picker; options `min-size`, `confidence`, `workers`,
  `max-verify`; **Scan** button shows duplicate groups in a table (keep vs delete marked);
  **Delete** button (guarded, default-off) removes redundant copies. Show what will be kept.
- **Blurry** (`core/clean` blur): dir picker; `threshold` slider (default 100); Scan lists
  `(path, score)`; Delete removes flagged.
- **Small images** (`core/clean` small): dir picker; `max-dimension` (default 400); Scan
  lists `(path, w×h)`; Delete removes flagged.
- **DNG+JPG pairs** (`core/clean` pairs): dir picker; Scan lists JPGs shadowed by a RAW;
  Delete removes the JPGs.

All deletes are **dry-run/preview first**, with an explicit confirm dialog before real
deletion (irreversible). Live progress + logs.

### Convert view (`gui/views/convert.py`)
- Source (RAW) dir + destination dir pickers; **quality** slider (1–100, default 95);
  `skip-existing` checkbox. Run on a worker with progress + summary.

### Settings (`gui/views/settings.py`)
- Persist user prefs to a platform-appropriate config location (e.g. `QSettings` or a JSON
  in the user config dir): last-used directories, default duplicate policy, default blur
  threshold / small-dimension / quality, log level, theme. Expose a log-level selector that
  calls `logging_setup` to adjust verbosity live. Provide the read/write API the other views
  use to remember paths/options.

## Constraints

- Reuse the prompt-08 worker + `QtProgressReporter`; never block the event loop.
- Destructive actions: preview → confirm dialog → delete, with the count shown in the
  dialog. Disable run buttons while a job runs; provide Cancel.
- No core internals beyond public APIs + `models`. No `print`.

## Done when

- All four cleaners scan and (after confirm) delete; convert works; settings persist across
  restarts and feed defaults into every view.
- Live progress + logs on every operation; UI responsive; Cancel works.
- `ruff` + `mypy` clean; `pytest-qt` smoke tests load each view.
