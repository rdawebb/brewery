"""Unit tests for the installed formulae an install upgrades."""

from __future__ import annotations

from types import SimpleNamespace

from brewery.core.models import Dependency, Package, PackageKind, PackageStatus
from brewery.services.install import _dep_upgrades

OUTDATED = PackageStatus.OUTDATED


def _formula(
    name: str,
    status: PackageStatus = PackageStatus.NONE,
    deps: tuple[str, ...] = (),
    used_by: tuple[str, ...] = (),
) -> Package:
    """Helper: an installed formula with the given links.

    Args:
        name: The formula name.
        status: Its status flags.
        deps: Its (transitive) runtime deps.
        used_by: Its installed dependents.

    Returns:
        The package.
    """
    return Package(
        name=name,
        kind=PackageKind.FORMULA,
        status=status,
        deps=[Dependency(name=d) for d in deps],
        used_by=list(used_by),
        path=f"/hb/Cellar/{name}/1.0",
    )


def _repo(catalog_deps: dict[str, list[str]], installed: list[Package]):
    """Helper: a repo stand-in with a catalog dep graph and an installed set.

    Args:
        catalog_deps: Each formula's direct runtime deps in the catalog.
        installed: The installed formulae.

    Returns:
        An object with the `catalog` and `cache_mgr` reads `_dep_upgrades` makes.
    """
    return SimpleNamespace(
        catalog=SimpleNamespace(
            resolve_alias=lambda n: n,
            runtime_deps=lambda n: catalog_deps.get(n, []),
        ),
        cache_mgr=SimpleNamespace(installed_packages=lambda kind=None: installed),
    )


def test_installing_upgrades_outdated_deps_and_their_links() -> None:
    """Test that a new formula's outdated deps upgrade, with their outdated links.

    rust needs z3; z3 is outdated, and so is its dependent llvm, which rust doesn't
    need; current pkgconf stays; an already-installed name moves nothing.
    """
    catalog = {"rust": ["z3", "pkgconf"], "wget": ["z3"]}
    z3 = _formula("z3", OUTDATED, used_by=("llvm", "wget"))
    llvm = _formula("llvm", OUTDATED, deps=("z3",))
    installed = [z3, llvm, _formula("pkgconf"), _formula("wget", deps=("z3",))]

    upgrades, held = _dep_upgrades(_repo(catalog, installed), ["rust", "wget"])
    assert {p.name for p in upgrades} == {"z3", "llvm"}
    assert held == []

    llvm.status |= PackageStatus.PINNED
    upgrades, held = _dep_upgrades(_repo(catalog, installed), ["rust"])
    assert upgrades == []
    assert held == [("rust", "needs pinned llvm upgraded too - unpin to install")]
