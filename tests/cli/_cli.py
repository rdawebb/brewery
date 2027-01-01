"""Helpers shared by the CLI tests."""

from __future__ import annotations

from brewery.core.models import Package, PackageKind

# cli/commands/ modules that legitimately never open a repository
REPO_FREE_MODULES = frozenset({"config", "daemon"})


def _pkg(name: str, version: str = "1.0", latest: str | None = None) -> Package:
    """An installed Package, optionally carrying the latest version metadata.

    Args:
        name: The package name.
        version: The installed version.
        latest: The upstream version, as `get_outdated` reports it.

    Returns:
        A Package the commands' renderers can format.
    """
    return Package(
        name=name,
        kind=PackageKind.FORMULA,
        versions=[version],
        metadata={"latest_version": latest} if latest else {},
    )
