"""Upgrade command: upgrade one, list, or all outdated packages."""

from __future__ import annotations

import sys
from typing import Annotated

from brewery.cli.context import (
    CaskFlag,
    FormulaFlag,
    _repository,
    app,
    console,
    kind_from_flags,
    run_async,
)
from brewery.cli.error_formatting import CommandFailed, command_error
from brewery.cli.output import (
    confirm_builds,
    confirm_or_cancel,
    pkg_line,
    print_advisories,
    print_caveats,
    print_failures,
    print_result,
    sudo_prompts,
)
from brewery.cli.progress import make_reporter
from brewery.core.errors import PinnedPackageWarning
from brewery.core.models import Notes, Package, PackageKind
from brewery.providers.pipeline import pending_bottles
from brewery.services.upgrade import (
    select_upgrade,
    upgrade_builds,
    upgrade_packages,
)


@app.command(aliases=["u", "up"])
@command_error(
    warnings=(PinnedPackageWarning,), interrupt_hint="brewery upgrade <name>"
)
def upgrade(
    names: Annotated[
        list[str] | None,
        app.Argument(help="Package(s) to upgrade (leave empty to upgrade all)"),
    ] = None,
    formula: FormulaFlag = False,
    cask: CaskFlag = False,
    greedy: Annotated[
        bool,
        app.Option("--greedy", "-g", help="Also upgrade casks that update themselves"),
    ] = False,
    yes: Annotated[
        bool, app.Option("--yes", "-y", help="Skip confirmation prompt")
    ] = False,
) -> None:
    """Upgrade one, list, or all outdated packages.

    Args:
        names: Name(s) of the package(s) to upgrade (if None, upgrades all outdated).
        formula: Treat the package(s) as formulae.
        cask: Treat the package(s) as casks. With neither flag, auto-detects.
        greedy: Also upgrade casks that update themselves (named ones always are).
        yes: If true, skip confirmation prompt.
    """
    kind: PackageKind | None = kind_from_flags(formula, cask)

    with _repository(fresh=True) as repo:
        if yes:
            sys.stdout.write("\n")
            # Selected now, so the preview re-checks the bottle repo
            selected = select_upgrade(repo, names, kind, greedy)
            builds = upgrade_builds(repo, selected[0])

        elif names:
            # The outdated formulae linked to the named ones go too
            selected = select_upgrade(repo, names, kind, greedy)
            targets = selected[0]
            typed = {repo.catalog.resolve_alias(n) for n in names}
            extras = [p for p in targets if p.name not in typed]

            if extras:
                print_result(
                    f"\n• Would also upgrade {len(extras)} package(s)\n",
                    (f"{p.name} → {p.metadata.get('latest_version')}" for p in extras),
                    style="bold yellow",
                )

            if not confirm_or_cancel(f"Upgrade: {', '.join(names)}?", yes=False):
                return

            builds = upgrade_builds(repo, targets)

        else:
            outdated: list[Package] = repo.get_outdated(greedy=greedy)
            if not outdated:
                console.print("\n✓ All packages are up to date!\n", style="bold green")
                return

            print_result(
                f"\n• {len(outdated)} outdated package(s)\n",
                (
                    f"{pkg.name} → {pkg.metadata.get('latest_version')}"
                    for pkg in outdated
                ),
                style="bold yellow",
            )

            if not confirm_or_cancel(
                f"Upgrade {len(outdated)} outdated package(s)?", yes=False
            ):
                return

            selected = select_upgrade(repo, None, kind, greedy)
            builds = upgrade_builds(repo, selected[0])

        build, hold = confirm_builds(
            builds, pending_bottles(builds, catalog=repo.catalog), yes=yes
        )
        reporter = make_reporter(console)
        caveats: Notes = []

        try:
            with sudo_prompts(reporter):
                upgraded, current, advisories, failures = run_async(
                    coro=upgrade_packages(
                        repo,
                        names,
                        kind,
                        greedy=greedy,
                        progress=reporter,
                        caveats=caveats,
                        build=build,
                        hold=hold,
                        selected=selected,
                    )
                )

        except BaseException:
            print_caveats(caveats)  # A failed run's upgraded casks still need them
            raise

        if not upgraded and not advisories and not failures and not current:
            console.print("✓ All packages are up to date!\n", style="bold green")
            return

        print_advisories(advisories)

        print_result(
            f"✓ Upgraded {len(upgraded)} package(s)\n",
            map(pkg_line, upgraded),
            style="bold green",
            bullet="→",
        )

        if current:
            print_result(
                f"{len(current)} already up-to-date:\n",
                map(pkg_line, current),
                style="dim",
                line_style="dim",
            )

        print_failures(f"✗ {len(failures)} failed:\n", failures)

        print_caveats(caveats)

        sys.stdout.write("\n")
        if failures:
            raise CommandFailed
