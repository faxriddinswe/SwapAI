from typer.testing import CliRunner

from swapai import __version__
from swapai.cli import app

runner = CliRunner()


def test_version_flag() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"swapai {__version__}"


def test_help_lists_program_name() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "swapai" in result.output.lower()


def test_no_args_shows_help() -> None:
    result = runner.invoke(app, [])
    assert "Usage" in result.output
