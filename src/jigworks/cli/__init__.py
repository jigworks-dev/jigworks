"""The ``jigworks`` command line."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from jigworks import __version__

app = typer.Typer(
    name="jigworks",
    help="CI/CD for embedded software: plans, stations, hardware tests and reports.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    add_completion=False,
)

HomeOpt = Annotated[
    Path | None,
    typer.Option("--home", envvar="JIGWORKS_HOME", help="Jigworks home directory."),
]
JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable output.")]


def _version(value: bool) -> None:
    if value:
        print(f"jigworks {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True, help="Print the version.")
    ] = False,
) -> None:
    pass


from jigworks.cli import agent as _agent  # noqa: E402,F401
from jigworks.cli import check as _check  # noqa: E402,F401
from jigworks.cli import daemon as _daemon  # noqa: E402,F401
from jigworks.cli import env as _env  # noqa: E402,F401
from jigworks.cli import init as _init  # noqa: E402,F401
from jigworks.cli import lab as _lab  # noqa: E402,F401
from jigworks.cli import mcp as _mcp  # noqa: E402,F401
from jigworks.cli import netns as _netns  # noqa: E402,F401
from jigworks.cli import override as _override  # noqa: E402,F401
from jigworks.cli import report as _report  # noqa: E402,F401
from jigworks.cli import repro as _repro  # noqa: E402,F401
from jigworks.cli import run as _run  # noqa: E402,F401
from jigworks.cli import token as _token  # noqa: E402,F401


def main() -> None:
    app()
