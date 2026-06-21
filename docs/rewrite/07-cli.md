# Prompt 07 — CLI (`cli/main.py`, Typer)

**Phase:** Rewrite · **Depends on:** 02–06 · **Hand to:** one agent.

## Context

The legacy scripts each had their own `argparse` `main()`. Replace them with one Typer app
that wraps the new `core/` engines and renders progress with `rich`. This both gives users a
clean CLI and serves as the reference for how the GUI workers should call core.

## Goal

A `photorganizer` command (entry point from prompt 01) with subcommands mapping 1:1 to core
operations, each accepting a `--dry-run/--no-dry-run` (default dry-run for destructive ops)
and rendering a `rich` progress bar + summary by implementing a `ProgressReporter` that
writes to the terminal.

## Subcommands (preserve legacy flags as options)

- `organize SOURCE DEST` — `--move/--copy`, `--dry-run`,
  `--duplicates [skip|rename|replace]` (default `skip`). Calls `Organizer.plan` +
  `.execute`. Prints the year/month summary.
- `dedupe DIRECTORY` — `--delete` (default off = dry-run), `--workers`, `--min-size`,
  `--confidence`, `--max-verify`. Calls `core/dedupe`.
- `clean-blur DIRECTORY` — `--threshold` (default 100), `--delete`.
- `clean-small DIRECTORY` — `--max-dimension` (default 400), `--delete`.
- `clean-pairs DIRECTORY` — `--delete` (removes JPG when RAW sibling exists).
- `convert SOURCE DEST` — `--quality` (default 95), `--skip-existing`.

## Constraints

- The CLI is the *only* place (besides GUI) that configures logging: call
  `logging_setup.configure_logging(rich=True)` at startup. Core still never prints.
- Destructive subcommands (`dedupe`, `clean-*`) default to dry-run / non-delete and must
  print a clear "DRY RUN — nothing deleted, pass --delete to apply" banner.
- Validate inputs (source exists, dest creatable) with friendly Typer errors, not tracebacks.
- A global `--verbose/-v` flag raises log level to DEBUG; `--quiet` lowers to WARNING.

## Done when

- `photorganizer --help` lists all subcommands; each `--help` shows its options.
- `photorganizer organize <src> <dst> --dry-run` previews the YEAR/MM plan without writing.
- Each destructive command refuses to delete unless `--delete` is passed.
- A `rich` progress bar shows during long ops; a summary prints at the end.
- `ruff` + `mypy` clean.
