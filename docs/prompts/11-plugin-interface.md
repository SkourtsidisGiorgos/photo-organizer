# Prompt 11 — Plugin interface

**Phase:** Extensibility · **Depends on:** rewrite complete · **Blocks:** 12 (cloud
backup), 17 (AI features). Detailed version of `docs/rewrite/90-future-plugins.md` §90.0.
**Recommended model:** Claude Opus

## Goal

Heavy optional features (cloud backup, AI) must not weigh down the lean core app the
way legacy `cloud_backup.py`/`ai_features.py` did. Define a small, stable plugin
contract: a plugin ships as a separate installable extra, registers CLI subcommands
and/or a GUI view at startup, and the app runs perfectly when it is absent,
uninstalled, or unconfigured.

## Context you must respect

- `core/` must never import a plugin; plugins depend on `photorganizer`, never the
  reverse. Plugins get capabilities through an explicit context object, not by
  reaching into app internals.
- GUI shell is `gui/app.py` (PySide6, view-based navigation); CLI is Typer in
  `cli/main.py`. Both gain one mount point each — keep the diff to existing files
  minimal.
- Cross-cutting rules apply *inside plugins too*: no `print`, logging via the two-tier
  pipeline, long work on the worker spine, plan/execute for anything destructive.

## Requirements

### Contract (new module, suggest `src/photorganizer/plugins.py`)
- A `PhotoOrganizerPlugin` protocol (runtime-checkable, like `ProgressReporter`):
  - `id: str` (stable slug), `name: str`, `version: str`.
  - `api_version: int` — the plugin-API version it was built against; the host
    refuses (with a clear log + disabled placeholder, not a crash) plugins built for
    a newer API.
  - `is_available() -> tuple[bool, str]` — dependency/config check with a
    human-readable reason ("not configured: run `photorganizer backup login`").
  - `register_cli(app: typer.Typer) -> None` — optional; adds a subcommand group
    named after the plugin id.
  - `register_gui(context: AppContext) -> QWidget | None` — optional; returns a view
    the shell mounts in navigation.
- `AppContext` dataclass passed to plugins: the configured library root(s), the
  settings store, a `logging.Logger` child, and factory access to the worker spine
  (so plugin views run work exactly like built-in views). Nothing else — keep the
  surface deliberately small; growing it later is easy, shrinking it is not.

### Discovery & lifecycle
- Discovery via Python entry points, group `photorganizer.plugins`. A plugin package
  declares it in its own `pyproject.toml`; the host iterates
  `importlib.metadata.entry_points`.
- Loading is lazy and fault-isolated: a plugin whose import or `register_*` raises is
  caught, logged with traceback to the file log, and shown as a disabled item —
  one broken plugin never takes down the app.
- CLI: unavailable plugins' subcommands still appear in `--help` but exit with the
  `is_available` reason. GUI: unavailable plugins show a disabled nav entry with the
  reason as tooltip/placeholder page.
- `photorganizer plugins list` — id, name, version, available?, reason.

### Example plugin (in-repo, doubles as docs and test fixture)
- `examples/photorganizer-hello-plugin/` — a minimal separate package: one CLI
  command (`photorganizer hello greet`) and one trivial GUI view. Its README is the
  plugin-author guide: contract, entry point, worker usage, logging rules.

## Done when
- With the example plugin pip-installed: it appears in `plugins list`, its CLI
  command runs, its view mounts in the shell. Uninstalled: app identical to today.
- A deliberately-broken plugin (raises on import — test fixture) is contained:
  logged, disabled placeholder, everything else works.
- An `api_version`-from-the-future plugin is refused gracefully.
- Tests: discovery (via entry-point monkeypatching or a locally installed fixture
  package), fault isolation, availability gating of CLI + GUI, context contents.
- `ruff` + `mypy` clean; plugin API documented in the example's README.
