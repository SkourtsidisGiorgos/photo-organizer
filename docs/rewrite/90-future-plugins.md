# Prompt 90 — Deferred features: cloud backup & AI (plugin interface)

**Phase:** Deferred · **Depends on:** rewrite (01–12) complete · **Hand to:** design agent
first, then one agent per plugin.

## Context

The legacy `cloud_backup.py` (~58 KB, "in progress") and `ai_features.py` (~60 KB, "TODO")
were intentionally **dropped** from the rewrite (project owner's decision). They were
half-baked and dragged down the whole app. This prompt is for *if/when* they return — and
they should return as **optional plugins**, not bolted into the core.

## 90.0 — Plugin interface (do this first)
Define a small plugin contract so heavy/optional features load only when installed and
configured, without `core/` depending on them:
- A `Plugin` protocol: `id`, `name`, `register(app_context)` (adds a GUI view and/or CLI
  subcommands), declared extra dependencies, and a `is_available()` check.
- Discovery via entry points (`photorganizer.plugins`) so a plugin ships as a separate
  optional package / extra (`pip install photorganizer[cloud]`).
- The GUI shell (prompt 08) gains a plugin-mount point; missing/unconfigured plugins show a
  disabled, clearly-labeled placeholder instead of crashing.
**Done when** a trivial example plugin registers a view + a CLI command purely via the entry
point, and the app runs fine with it absent.

## 90.1 — Cloud backup plugin (rebuild, don't port)
Re-implement backup as a plugin: Dropbox / Google Drive / S3 backends behind one interface,
async uploads with progress through `ProgressReporter`, a timestamped
`Photo_Organizer_Backup/` layout, and restore. Use the modern SDKs; do **not** copy the
legacy 58 KB file — extract only the *behaviors* worth keeping (per-service auth flow, the
backup-folder convention). Credentials handled securely (OS keyring, never plaintext in
repo). **Done when** one backend (pick the simplest) backs up and restores a folder via the
plugin, fully optional.

## 90.2 — AI features plugin (rebuild, don't port)
Re-implement as an optional, heavyweight plugin: smart tagging, face clustering, image
enhancement. Models downloaded on demand, processing batched and cancellable via the worker
pattern, results written to sidecars/CSV (not destructively into originals by default).
Gate behind `pip install photorganizer[ai]` because of the large deps. **Done when** tagging
runs on a folder and writes tags without touching originals, fully optional.

## Constraints (both plugins)
- `core/` must never import a plugin. Plugins depend on core, not the reverse.
- No `print`; logs via the log bus. Long ops on prompt-08 workers, cancellable.
- Optional deps isolated in extras so the base app stays lean.
