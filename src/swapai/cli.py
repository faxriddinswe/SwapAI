"""Command-line entrypoint. Logic lives in ``swapai.core``; this layer stays thin."""

from __future__ import annotations

import typer

from swapai import __version__

app = typer.Typer(
    name="swapai",
    help="SwapAI: one terminal agent that switches AI providers when one hits its limit.",
    no_args_is_help=True,
    add_completion=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"swapai {__version__}")
        raise typer.Exit()


@app.callback()
def root(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the version and exit.",
    ),
) -> None:
    """SwapAI command group. Subcommands are added in later phases."""


# TODO(Phase 6/7): remove once a real command exists.
@app.command(hidden=True)
def _placeholder() -> None:
    """Keeps the command group valid until real commands land (Phase 6/7)."""


def main() -> None:
    app()
