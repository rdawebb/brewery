"""Unit tests for upgrade target selection."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from _rows import cask_row, formula_row

from brewery.core.models import Dependency, Package, PackageKind, PackageStatus
from brewery.services import upgrade
from brewery.services.resolve import deprecated_notes
from brewery.services.upgrade import (
    _with_outdated_links,
    select_upgrade,
    upgrade_builds,
)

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
    )


def test_outdated_deps_and_dependents_join_a_named_upgrade() -> None:
    """Test that a named upgrade pulls in the outdated formulae linked to it.

    rust's llvm is outdated, and so is llvm's own dep zstd, reached only through
    llvm; z3's dependent llvm is found from z3 alone; current links stay.
    """
    rust = _formula("rust", OUTDATED, deps=("llvm", "z3", "pkgconf"))
    z3 = _formula("z3", OUTDATED, used_by=("llvm", "rust"))
    llvm = _formula("llvm", OUTDATED, deps=("z3", "zstd"), used_by=("rust",))
    zstd = _formula("zstd", OUTDATED, used_by=("llvm",))
    pkgconf = _formula("pkgconf", used_by=("rust",))
    installed = [rust, z3, llvm, zstd, pkgconf]

    targets, advisories = _with_outdated_links(installed, [rust])
    assert {p.name for p in targets} == {"rust", "llvm", "z3", "zstd"}
    assert advisories == []

    targets, _ = _with_outdated_links(installed, [z3])
    assert {p.name for p in targets} == {"z3", "llvm", "rust", "zstd"}


def test_target_linked_to_a_pin_is_held_back() -> None:
    """Test that a target whose links reach a pinned outdated formula is held back.

    Pinned llvm depends on z3 and is a dep of rust, so both are held, with nothing
    of their groups upgraded; an unrelated target still goes ahead.
    """
    rust = _formula("rust", OUTDATED, deps=("llvm", "z3"))
    z3 = _formula("z3", OUTDATED, used_by=("llvm", "rust"))
    llvm = _formula(
        "llvm", OUTDATED | PackageStatus.PINNED, deps=("z3",), used_by=("rust",)
    )
    wget = _formula("wget", OUTDATED)
    installed = [rust, z3, llvm, wget]

    targets, held = _with_outdated_links(installed, [z3, wget])
    assert [p.name for p in targets] == ["wget"]
    assert held == [("z3", "needs pinned llvm upgraded too - unpin to upgrade")]

    targets, held = _with_outdated_links(installed, [rust])
    assert targets == []
    assert [name for name, _ in held] == ["rust"]


def test_a_disabled_formula_is_not_upgraded() -> None:
    """Test that a disabled formula stays behind, without holding back its links.

    old is disabled and needs z3, both outdated: naming old moves nothing and fails;
    naming z3, or upgrading everything, moves z3 alone, with an advisory for old.
    """
    z3 = _formula("z3", OUTDATED, used_by=("old",))
    old = _formula("old", OUTDATED, deps=("z3",))
    repo = SimpleNamespace(
        catalog=SimpleNamespace(
            resolve_alias=lambda n: n,
            get_formula=lambda n: formula_row(n, disabled=n == "old"),
        ),
        cache_mgr=SimpleNamespace(installed_packages=lambda: [z3, old]),
        get_outdated=lambda greedy: [z3, old],
    )
    note = [("old", "not upgraded - disabled by Homebrew")]

    assert select_upgrade(repo, ["old"]) == ([], [], [], note)  # ty: ignore[invalid-argument-type]
    assert select_upgrade(repo, ["z3"]) == ([z3], [], note, [])  # ty: ignore[invalid-argument-type]
    assert select_upgrade(repo, ["z3", "old"]) == ([z3], [], [], note)  # ty: ignore[invalid-argument-type]
    assert select_upgrade(repo) == ([z3], [], note, [])  # ty: ignore[invalid-argument-type]


def test_a_disabled_cask_is_not_upgraded() -> None:
    """Test that a disabled cask stays behind: a failure if named, else an advisory.

    A formula of the same name isn't disabled, so it still upgrades.
    """
    cask = Package(name="app", kind=PackageKind.CASK, status=OUTDATED)
    formula = _formula("app", OUTDATED)
    outdated = [cask]
    repo = SimpleNamespace(
        catalog=SimpleNamespace(
            resolve_alias=lambda n: n,
            get_cask=lambda n: cask_row(n, disabled=True),
            get_formula=lambda n: formula_row(n),
        ),
        cache_mgr=SimpleNamespace(installed_packages=lambda: outdated),
        get_outdated=lambda greedy: outdated,
    )
    note = [("app", "not upgraded - disabled by Homebrew")]

    assert select_upgrade(repo, ["app"]) == ([], [], [], note)  # ty: ignore[invalid-argument-type]
    outdated.append(formula)
    assert select_upgrade(repo) == ([formula], [], note, [])  # ty: ignore[invalid-argument-type]


def test_deprecated_packages_are_warned_about() -> None:
    """Test that a warning gives the reason, disable date and replacement it has.

    A current, unknown or already disabled package gets none.
    """
    rows = {
        "bare": formula_row("bare", deprecated=True),
        "full": formula_row(
            "full",
            deprecated=True,
            status_reason="repo_archived",
            disable_date="2027-01-05",
            replacement="new",
        ),
        "gone": formula_row("gone", deprecated=True, disabled=True),
        "app": formula_row("app"),
    }
    repo = SimpleNamespace(
        catalog=SimpleNamespace(
            get_formula=rows.get,
            get_cask=lambda n: cask_row(n, deprecated=True, status_reason="is old"),
        )
    )
    packages = [_formula(n) for n in (*rows, "unknown")]
    packages.append(Package(name="app", kind=PackageKind.CASK))

    full = (
        "is deprecated by Homebrew because it has an archived upstream repository,"
        " and will be disabled on 2027-01-05 - to replace it: brewery install new"
    )
    assert deprecated_notes(repo, packages) == [  # ty: ignore[invalid-argument-type]
        ("bare", "is deprecated by Homebrew"),
        ("full", full),
        ("app", "is deprecated by Homebrew because it is old"),
    ]


def test_build_preview_selects_nothing_off_intel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that a host that never builds skips the dependency walk."""
    monkeypatch.setattr(upgrade, "is_intel_mac", lambda _: False)
    wget = _formula("wget", OUTDATED)

    assert upgrade_builds(object(), [wget]) == {}  # ty: ignore[invalid-argument-type]
