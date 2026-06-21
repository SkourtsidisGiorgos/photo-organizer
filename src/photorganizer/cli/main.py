"""Command-line entry point.

The full subcommand set (organize, dedupe, clean-*, convert) is built in prompt 07
(``07-cli.md``). For now this is a runnable skeleton so the ``photorganizer`` console
script resolves and ``--help`` works.
"""

from __future__ import annotations

import logging

import typer

from photorganizer import __version__
from photorganizer.logging_setup import configure_logging

app = typer.Typer(
    name="photorganizer",
    help="Organize, clean, and convert your photo collection.",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def _root(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable DEBUG logging."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Only show warnings/errors."),
) -> None:
    """Configure logging once for every invocation."""
    level = logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO
    configure_logging(level=level, rich=True)


@app.command()
def version() -> None:
    """Print the installed version."""
    logging.getLogger("photorganizer.cli").info("photorganizer %s", __version__)


# TODO(prompt-07): add organize / dedupe / clean-blur / clean-small / clean-pairs / convert.


if __name__ == "__main__":
    app()
