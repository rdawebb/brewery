"""Shared CLI runtime: the ExtendedTyper app, console, and per-command helpers."""

from __future__ import annotations

import os
import sys
from collections.abc import Coroutine, Generator
from contextlib import contextmanager
from typing import Annotated, Any

from rich.console import Console
from typer_extensions import ExtendedTyper

from brewery import __version__
from brewery.core.errors import UserError
from brewery.core.logging import BreweryLogger, configure_logging, get_logger
from brewery.core.models import PackageKind
from brewery.core.repo import Repository

log: BreweryLogger = get_logger(name=__name__)

app = ExtendedTyper(help="Brewery: A package management CLI tool")

FormulaFlag = Annotated[
    bool, app.Option("--formula", "-f", help="Treat the package(s) as formulae")
]
CaskFlag = Annotated[
    bool, app.Option("--cask", "-c", help="Treat the package(s) as casks")
]


def kind_from_flags(formula: bool, cask: bool) -> PackageKind | None:
    """Map the mutually exclusive --formula/--cask flags to a package kind.

    Args:
        formula: Whether --formula was passed.
        cask: Whether --cask was passed.

    Returns:
        The selected kind, or None when neither flag was passed.

    Raises:
        UserError: If both flags were passed.
    """
    if formula and cask:
        raise UserError("--formula and --cask are mutually exclusive")

    if cask:
        return PackageKind.CASK

    return PackageKind.FORMULA if formula else None


def _make_console() -> Console:
    """Build the CLI console, honouring `display.format`.

    "plain" is compact single-column list/search, no live progress display,
    no colour, no snytax highlighting, and no emojis.

    Returns:
        The console every command renders through.
    """
    from brewery.core.settings import load_settings

    plain: bool = load_settings().display.format == "plain"

    return Console(
        emoji=False,
        highlight=False,
        no_color=plain,
        force_terminal=False if plain else None,
    )


console = _make_console()


def _print_version(value: bool) -> None:
    """Print the Brewery version and exit, when --version was passed.

    Args:
        value: Whether the --version flag was present.
    """
    if not value:
        return

    console.print(f"\nBrewery [green]{__version__}[/green]\n", style="bold")
    sys.exit(0)


@app.callback()
def setup(
    # Unused by the body: the eager callback prints and exits during parsing
    version: Annotated[
        bool,
        app.Option(
            "--version",
            "-v",
            help="Show the Brewery version and exit.",
            callback=_print_version,
            is_eager=True,
            expose_value=False,
        ),
    ] = False,
) -> None:
    """Set up the CLI environment"""
    configure_logging(console_level=os.environ.get("BREWERY_LOG_CONSOLE"))


@contextmanager
def _repository(*, fresh: bool = False) -> Generator[Repository]:
    """Yield a repository instance and close it on exit.

    Populates the catalog first if it is empty, which happens on a first run and
    after a schema-version rebuild.

    Args:
        fresh: Also refresh a catalog older than the refresh interval.

    Yields:
        The repository instance.
    """
    repo = Repository()
    try:
        _ensure_catalog_populated(repo, fresh=fresh)
        yield repo

    finally:
        repo.close()


def _ensure_catalog_populated(repo: Repository, *, fresh: bool = False) -> None:
    """Refresh the catalog in the foreground when it is empty, or stale if `fresh`.

    Args:
        repo: The repository whose catalog to check and populate.
        fresh: Also refresh a catalog older than the refresh interval.
    """
    if repo.catalog.is_empty():
        message = "Building the package catalog..."

    else:
        if not fresh:
            return

        from brewery.daemon.catalog_refresh import is_stale

        if not is_stale(repo.catalog):
            return

        message = "Refreshing the package catalog..."

    from brewery.cli.output import spinner
    from brewery.daemon.catalog_refresh import refresh_catalog

    try:
        with spinner(message):
            run_async(coro=refresh_catalog(catalog=repo.catalog))

    # Best-effort: the command still runs on the catalog it has
    except Exception as e:  # noqa: BLE001
        log.warning(event="catalog_foreground_refresh_failed", error=str(e))


def run_async(coro: Coroutine) -> Any:
    """Run a coroutine to completion.

    Args:
        coro: The coroutine to run.

    Returns:
        The result of the coroutine.
    """
    import asyncio

    return asyncio.run(coro)
