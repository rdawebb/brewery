"""Resolve user-supplied names to formulae, and say what Homebrew has disabled."""

from __future__ import annotations

from brewery.core.catalog import CaskRow, FormulaRow
from brewery.core.models import Notes, Package, PackageKind
from brewery.core.repo import Repository

# brew's wording for its reason keys, after "because it"; any other reason is text
_REASONS = {
    "checksum_mismatch": "has a source file that changed since it was first released",
    "deprecated_upstream": "is deprecated upstream",
    "discontinued": "is discontinued upstream",
    "does_not_build": "does not build",
    "fails_gatekeeper_check": "does not pass the macOS Gatekeeper check",
    "moved_to_mas": "is now exclusively distributed on the Mac App Store",
    "no_license": "has no license",
    "no_longer_available": "is no longer available upstream",
    "no_longer_meets_criteria": "no longer meets the criteria for acceptable casks",
    "repo_archived": "has an archived upstream repository",
    "repo_removed": "has a removed upstream repository",
    "unmaintained": "is not maintained upstream",
    "unreachable": "is no longer reliably reachable upstream",
    "unsupported": "is not supported upstream",
    "versioned_formula": "is a versioned formula",
}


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


def disabled_note(row: FormulaRow | CaskRow | None) -> str:
    """Why Homebrew has disabled a formula or cask, and what to install instead.

    Args:
        row: Its catalog row, or None when unknown, which is left for brew to judge.

    Returns:
        The note, or an empty string if it isn't disabled.
    """
    if row is None or not row.disabled:
        return ""

    note = "disabled by Homebrew"

    if row.disable_reason:
        note += f" because it {_REASONS.get(row.disable_reason, row.disable_reason)}"

    if row.replacement:
        note += f" - to replace it: brewery install {row.replacement}"

    return note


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
    notes: Notes = []

    for p in targets:
        row = (
            repo.catalog.get_cask(p.name)
            if p.kind == PackageKind.CASK
            else repo.catalog.get_formula(p.name)
        )

        if note := disabled_note(row):
            notes.append((p.name, f"not upgraded - {note}"))

        else:
            kept.append(p)

    return kept, sorted(notes)
