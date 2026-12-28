"""Unit tests for what an install pours, upgrades, refuses and builds."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from _rows import formula_row

from brewery.core.host import Platform
from brewery.core.models import Dependency, Package, PackageKind, PackageStatus
from brewery.providers import pipeline
from brewery.services import cask, install
from brewery.services.cask import cask_formulae
from brewery.services.install import _dep_upgrades, install_extras

OUTDATED = PackageStatus.OUTDATED


@pytest.fixture(autouse=True)
def _macos(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the host to arm macOS 14: casks install natively, nothing asks to build."""
    for mod in (cask, pipeline):
        monkeypatch.setattr(
            mod, "current_platform", lambda: Platform("arm64", "macos", 14)
        )
    monkeypatch.delenv("HOMEBREW_CASK_OPTS", raising=False)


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


def _repo(
    catalog_deps: dict[str, list[str]],
    installed: list[Package],
    casks: dict[str, dict] | None = None,
    brew: tuple[str, ...] = (),
    disabled: tuple[str, ...] = (),
    deprecated: tuple[str, ...] = (),
):
    """Helper: a repo stand-in with a catalog dep graph and an installed set.

    Args:
        catalog_deps: Each formula's direct runtime deps in the catalog.
        installed: The installed packages.
        casks: Each catalog cask's `depends_on`.
        brew: The casks with no download, which go to brew.
        disabled: The formulae and casks Homebrew has disabled.
        deprecated: The formulae Homebrew has deprecated.

    Returns:
        An object with the `catalog` and `cache_mgr` reads the helpers make.
    """
    rows = {
        t: SimpleNamespace(
            depends_on=d,
            url=None if t in brew else "https://example.com/a.dmg",
            version="1.0",
            sha256="0" * 64,
            container=None,
            url_specs=None,
            language_variations=None,
            artifacts=[],
            disabled=t in disabled,
            status_reason="discontinued",
            replacement="--cask new",
            disable_date=None,
        )
        for t, d in (casks or {}).items()
    }
    return SimpleNamespace(
        catalog=SimpleNamespace(
            resolve_alias=lambda n: n,
            runtime_deps=lambda n: catalog_deps.get(n, []),
            get_cask=rows.get,
            get_formula=lambda n: formula_row(
                n,
                disabled=n in disabled,
                deprecated=n in deprecated,
                status_reason="unmaintained",
            ),
        ),
        cache_mgr=SimpleNamespace(
            installed_packages=lambda kind=None: [
                p for p in installed if kind is None or p.kind == kind
            ]
        ),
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

    upgrades, held = _dep_upgrades(
        _repo(catalog, installed), {"rust": ["rust"], "wget": ["wget"]}
    )
    assert {p.name for p in upgrades} == {"z3", "llvm"}
    assert held == []

    llvm.status |= PackageStatus.PINNED
    upgrades, held = _dep_upgrades(_repo(catalog, installed), {"rust": ["rust"]})
    assert upgrades == []
    assert held == [("rust", "needs pinned llvm upgraded too - unpin to install")]


def test_a_casks_formula_deps_upgrade_their_outdated_deps() -> None:
    """Test that a cask's formulae, via the casks it depends on, move outdated deps.

    app depends on cask helper, which needs formula tool; tool needs outdated z3,
    so z3 moves; an installed cask, and the formula it needs, move nothing.
    """
    catalog = {"tool": ["z3"], "old": ["z3"]}
    casks = {
        "app": {"cask": ["helper"]},
        "helper": {"formula": ["tool"]},
        "done": {"formula": ["old"]},
    }
    installed = [
        _formula("z3", OUTDATED),
        Package(name="done", kind=PackageKind.CASK),
    ]
    repo = _repo(catalog, installed, casks)

    needs = cask_formulae(repo, ["app", "done"])[0]
    assert needs == {"app": ["tool"], "done": []}

    upgrades, held = _dep_upgrades(repo, needs)
    assert [p.name for p in upgrades] == ["z3"]
    assert held == []


def test_a_cask_failing_a_host_requirement_pours_nothing() -> None:
    """Test that a cask needing a newer macOS, itself or via a cask dep, moves nothing.

    install_casks leaves both alone, so their formulae's outdated deps stay put.
    """
    casks = {
        "new": {"formula": ["tool"], "macos": {">=": ["99"]}},
        "app": {"cask": ["new"], "formula": ["other"]},
    }
    repo = _repo({"tool": ["z3"], "other": ["z3"]}, [_formula("z3", OUTDATED)], casks)

    needs = cask_formulae(repo, ["new", "app"])[0]
    assert needs == {"new": [], "app": []}
    assert _dep_upgrades(repo, needs) == ([], [])


def test_a_disabled_cask_pours_nothing() -> None:
    """Test that a disabled cask, or one depending on it, is refused and pours nothing."""
    casks = {
        "old": {"formula": ["tool"]},
        "app": {"cask": ["old"], "formula": ["other"]},
    }
    repo = _repo({}, [], casks, disabled=("old",))

    needs, (_, _, refused) = cask_formulae(repo, ["old", "app"])
    assert needs == {"old": [], "app": []}
    why = (
        "is disabled by Homebrew because it is discontinued upstream"
        " - to replace it: brewery install --cask new"
    )
    assert refused == {"old": why, "app": f"depends on cask old, which {why}"}


def test_a_native_cask_below_one_failing_a_host_requirement_still_pours() -> None:
    """Test that a cask under one needing a newer macOS still pours its formulae.

    app depends on mid, which needs macOS 99, so neither installs; mid's dependency
    base still installs natively, so its formula tool is poured.
    """
    casks = {
        "app": {"cask": ["mid"], "formula": ["other"]},
        "mid": {"cask": ["base"], "macos": {">=": ["99"]}},
        "base": {"formula": ["tool"]},
    }
    repo = _repo({}, [], casks)

    assert cask_formulae(repo, ["app"])[0] == {"app": ["tool"]}


def test_a_cask_going_to_brew_pours_nothing_itself() -> None:
    """Test that a cask brew installs leaves its formulae to brew, not its cask deps'.

    app has no download, so brew installs it and tool; its native cask dep helper
    still needs other poured.
    """
    casks = {
        "app": {"cask": ["helper"], "formula": ["tool"]},
        "helper": {"formula": ["other"]},
    }
    repo = _repo({}, [], casks, brew=("app",))

    assert cask_formulae(repo, ["app"])[0] == {"app": ["other"]}


def test_preview_leaves_out_what_a_pin_holds_back() -> None:
    """Test that the preview drops the formulae of a cask a pinned dep holds back.

    app needs tool, which needs outdated z3 and missing lib; z3's dependent llvm is
    outdated too, so both would move, until llvm is pinned and app pours nothing.
    """
    z3 = _formula("z3", OUTDATED, used_by=("llvm",))
    llvm = _formula("llvm", OUTDATED, deps=("z3",))
    repo = _repo({"tool": ["z3", "lib"]}, [z3, llvm], {"app": {"formula": ["tool"]}})

    extras, upgrades, _ = install_extras(repo, ["app"], PackageKind.CASK)
    assert extras == ["lib", "tool"]
    assert {p.name for p in upgrades} == {"z3", "llvm"}

    llvm.status |= PackageStatus.PINNED
    assert install_extras(repo, ["app"], PackageKind.CASK) == ([], [], {})


async def test_a_disabled_formula_is_refused_before_anything_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that a disabled formula, or what needs it, installs and upgrades nothing.

    old is disabled and needs outdated z3 and missing lib; app needs old, so neither
    pours, and z3 stays put.
    """

    async def no_run(*args, **kw) -> None:
        raise AssertionError("nothing should pour")

    monkeypatch.setattr(install, "run_install", no_run)
    deps = {"old": ["z3", "lib"], "app": ["old"]}
    repo = _repo(deps, [_formula("z3", OUTDATED)], disabled=("old",))
    repo.cache_mgr.invalidate = lambda: None

    assert install_extras(repo, ["old", "app"], PackageKind.FORMULA) == ([], [], {})

    installed, failures = await install.install_packages(
        repo, ["old", "app"], kind=PackageKind.FORMULA
    )
    assert installed == []
    why = "disabled by Homebrew because it is not maintained upstream"
    assert failures == [("old", why), ("app", f"needs old, {why}")]


async def test_an_installed_disabled_formula_holds_nothing_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that a disabled formula already installed stays behind its outdated dep.

    new needs outdated z3, whose dependent old is outdated and disabled: z3 moves,
    and old gets a caveat rather than failing the install; new, z3 and here are
    deprecated, but here was already installed, so only the others get a warning.
    """
    z3 = _formula("z3", OUTDATED, used_by=("old",))
    old = _formula("old", OUTDATED, deps=("z3",))
    here = _formula("here")
    installed = [z3, old, here]
    repo = _repo(
        {"new": ["z3"]},
        installed,
        disabled=("old",),
        deprecated=("new", "old", "z3", "here"),
    )
    repo.cache_mgr.invalidate = lambda: None
    assert install_extras(repo, ["new"], PackageKind.FORMULA) == ([], [z3], {})

    async def fake_run(names: list[str], *, old_kegs, **kw) -> SimpleNamespace:
        assert (names, [*old_kegs]) == (["here", "new"], ["z3"])
        z3_new = _formula("z3")
        z3_new.versions = ["2.0"]
        installed[:] = [_formula("new"), z3_new, old, here]
        return SimpleNamespace(errors={})

    monkeypatch.setattr(install, "run_install", fake_run)
    caveats: list[tuple[str, str]] = []
    done, failures = await install.install_packages(
        repo, ["here", "new"], kind=PackageKind.FORMULA, caveats=caveats
    )
    assert [p.name for p in done] == ["here", "new"]
    assert failures == []
    why = "by Homebrew because it is not maintained upstream"
    assert caveats == [
        ("old", f"not upgraded - disabled {why}"),
        ("new", f"is deprecated {why}"),
        ("z3", f"is deprecated {why}"),
    ]


async def test_casks_reuse_the_plan_unless_a_pin_holds_one_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that install_casks gets the preview's plan, but not once a cask is held.

    app needs tool, which needs outdated z3, whose dependent llvm is outdated too; a
    pin on llvm holds app back, so the plan, which still has app, is dropped.
    """
    seen: dict = {}

    async def fake_install_casks(names: list[str], **kw) -> list:
        seen.update(names=names, plan=kw["plan"])
        return []

    monkeypatch.setattr(install, "install_casks", fake_install_casks)
    z3 = _formula("z3", OUTDATED, used_by=("llvm",))
    llvm = _formula("llvm", OUTDATED, deps=("z3",))
    repo = _repo({"tool": ["z3"]}, [z3, llvm], {"app": {"formula": ["tool"]}, "ok": {}})
    repo.cache_mgr.invalidate = lambda: None

    await install.install_packages(repo, ["app", "ok"], kind=PackageKind.CASK)
    assert seen["names"] == ["app", "ok"]
    assert seen["plan"] is not None

    llvm.status |= PackageStatus.PINNED
    await install.install_packages(repo, ["app", "ok"], kind=PackageKind.CASK)
    assert seen == {"names": ["ok"], "plan": None}


@pytest.mark.parametrize(
    ("changed", "asks", "want"),
    [(True, True, {}), (False, True, {"node": []}), (True, False, {})],
)
def test_a_build_rechecks_the_repo_first(
    monkeypatch: pytest.MonkeyPatch, changed, asks, want
) -> None:
    """Test that a would-be build re-fetches the repo's index, on any setting.

    A changed index is walked again, and only `prompt` gets builds to ask about.
    """
    walks: list[list[str]] = []
    monkeypatch.setattr(
        install,
        "source_builds",
        lambda names, **k: (
            walks.append(names) or ({} if len(walks) > 1 else {"node": []})
        ),
    )
    monkeypatch.setattr(install, "recheck_repo", lambda catalog: changed)
    monkeypatch.setattr(install, "asks_to_build", lambda: asks)
    repo = SimpleNamespace(catalog=None, cache_mgr=None)

    assert install.preview_builds(repo, ["node"]) == want  # ty: ignore[invalid-argument-type]
    assert len(walks) == (2 if changed else 1)
