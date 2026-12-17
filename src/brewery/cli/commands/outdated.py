"""Outdated command: list outdated packages."""

from __future__ import annotations

import sys

from brewery.cli.context import _repository, app, console, run_async
from brewery.cli.error_formatting import command_error
from brewery.cli.output import print_result, spinner
from brewery.core.models import Package


@app.command(aliases=["o", "out"])
@command_error()
def outdated(
    check: bool = app.Option(
        False,
        "--check",
        "-c",
        help="Refetch the catalog, then re-scan installed packages",
    ),
    greedy: bool = app.Option(
        False, "--greedy", "-g", help="Include casks that update themselves"
    ),
) -> None:
    """List outdated packages.

    By default, refreshes the catalog only if it is older than the refresh
    interval; pass --check to refresh it and re-scan installed packages now.

    Args:
        check: If True, refetches the upstream catalog and re-scans installed
            packages before filtering.
        greedy: If True, includes casks that update themselves.
    """
    with _repository(fresh=not check) as repo:
        pkgs: list[Package]

        sys.stdout.write("\n")
        if check:
            with spinner("Checking for updates..."):
                from brewery.daemon.catalog_refresh import refresh_catalog

                run_async(coro=refresh_catalog(catalog=repo.catalog))
                repo.cache_mgr.invalidate()
                pkgs = repo.get_outdated(greedy=greedy)

        else:
            pkgs = repo.get_outdated(greedy=greedy)

        if not pkgs:
            console.print("✓ All packages are up to date!\n", style="bold green")
            return

        print_result(
            f"• {len(pkgs)} outdated package(s)\n",
            (f"{pkg.name} → {pkg.metadata.get('latest_version')}" for pkg in pkgs),
            style="bold yellow",
        )

        console.print(
            "\n  Run [bold]brewery upgrade[/bold] to update all outdated packages, "
            "\n  or [bold]brewery upgrade <packages>[/bold] to update specific packages\n",
            style="dim",
        )
