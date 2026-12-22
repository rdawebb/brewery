"""Resolve user-supplied names to formulae, and say what Homebrew has disabled."""

from __future__ import annotations

from brewery.core.models import Notes, Package, PackageKind
from brewery.core.repo import Repository


def installed_formulae(
    repo: Repository, names: list[str]
) -> tuple[list[Package], Notes]:
    """Resolve user-supplied names to installed formulae.

    Args:
        repo: The data facade to read installed state and aliases through.
        names: Name(s) or alias(es) of the formulae.

    Returns:
        The resolved packages, and (name, reason) pairs for those not installed.
    """
    found: list[Package] = []
    failures: Notes = []

    for name in names:
        pkg: Package | None = repo.cache_mgr.find_installed(
            repo.catalog.resolve_alias(name), PackageKind.FORMULA
        )
        if pkg is None:
            failures.append((name, "not installed"))

        else:
            found.append(pkg)

    return found, failures


def is_disabled(
    repo: Repository, name: str, kind: PackageKind = PackageKind.FORMULA
) -> bool:
    """Whether Homebrew has disabled a formula or cask.

    Args:
        repo: The data facade, for the catalog.
        name: The canonical formula name, or cask token.
        kind: Which of the two it is.

    Returns:
        True if it's disabled; unknown is left for brew to judge.
    """
    catalog = repo.catalog
    row = (
        catalog.get_cask(name)
        if kind == PackageKind.CASK
        else catalog.get_formula(name)
    )

    return row is not None and row.disabled


def drop_disabled(
    repo: Repository, targets: list[Package]
) -> tuple[list[Package], Notes]:
    """Hold back the packages Homebrew has disabled from an upgrade.

    Args:
        repo: The data facade, for the catalog.
        targets: The packages bound for upgrade.

    Returns:
        Tuple of (the rest, a (name, reason) note per disabled package).
    """
    kept: list[Package] = []
    disabled: list[str] = []
    for p in targets:
        if is_disabled(repo, p.name, p.kind):
            disabled.append(p.name)

        else:
            kept.append(p)

    return kept, [(n, "disabled by Homebrew - not upgraded") for n in sorted(disabled)]
