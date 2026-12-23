"""Install formulae and casks, verifying what actually landed in the prefix."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from brewery.core.catalog.api import recheck_repo
from brewery.core.config import BreweryENV
from brewery.core.decorators import log_operation
from brewery.core.deps import outdated_group, runtime_closure
from brewery.core.models import Notes, Package, PackageKind, PackageStatus
from brewery.core.repo import Repository
from brewery.core.shell import run_brew
from brewery.providers import brew
from brewery.providers.base import PackageBackend
from brewery.providers.pipeline import asks_to_build, run_install, source_builds
from brewery.services.cask import cask_formulae, install_casks
from brewery.services.resolve import deprecated_notes, disabled_note, drop_disabled

if TYPE_CHECKING:
    from collections.abc import Collection

    from brewery.providers.orchestrator import ProgressPort


def _casks(repo: Repository, names: list[str], kind: PackageKind | None) -> list[str]:
    """The names to install as casks: all with --cask, those without a formula if unset.

    Args:
        repo: The data facade, for catalog lookups.
        names: The names the caller asked for.
        kind: The requested kind, or None to pick per name.

    Returns:
        The cask names, in the order given.
    """
    if kind is None:
        return [
            n
            for n in names
            if repo.catalog.get_formula(repo.catalog.resolve_alias(n)) is None
            and repo.catalog.get_cask(n) is not None
        ]

    return names if kind == PackageKind.CASK else []


def _dep_upgrades(
    repo: Repository, needs: dict[str, list[str]]
) -> tuple[list[Package], Notes]:
    """The installed formulae that pouring each package's new formulae would upgrade.

    A new formula's bottle is built against current deps, so each outdated installed
    dep moves with it, and so do that dep's own outdated links; any pin, or new
    formula Homebrew has disabled, holds the package back; a formula already
    installed pours nothing.

    Args:
        repo: The data facade, for the catalog and installed state.
        needs: Each name asked for -> the formulae it pours: a formula itself, a
            cask its `depends_on formula` names.

    Returns:
        Tuple of (the formulae to upgrade, a (name, reason) failure per held name).
    """
    by_name = {
        p.name: p for p in repo.cache_mgr.installed_packages(PackageKind.FORMULA)
    }
    upgrades: dict[str, Package] = {}
    held: Notes = []

    for name, roots in needs.items():
        new = [r for r in map(repo.catalog.resolve_alias, roots) if r not in by_name]
        if not new:
            continue

        deps = runtime_closure(
            new,
            repo.catalog.runtime_deps,
            repo.catalog.resolve_alias,
            include_roots=False,
        )

        disabled = {
            n: note
            for n in sorted({*new, *deps} - by_name.keys())
            if (note := disabled_note(repo.catalog.get_formula(n)))
        }

        if disabled:
            reason = disabled.get(repo.catalog.resolve_alias(name)) or "; ".join(
                f"needs {n}, {note}" for n, note in disabled.items()
            )
            held.append((name, reason))
            continue

        stale = [
            by_name[d]
            for d in sorted(deps)
            if d in by_name and PackageStatus.OUTDATED in by_name[d].status
        ]

        pins = {p.name for p in stale if PackageStatus.PINNED in p.status}
        moving: list[Package] = []

        for dep in stale:
            if dep.name not in pins:
                group, reached = outdated_group(by_name, dep)
                pins.update(reached)
                moving.extend(group)

        if pins:
            reason = f"needs pinned {', '.join(sorted(pins))} upgraded too - unpin to install"
            held.append((name, reason))
            continue

        upgrades.update((p.name, p) for p in moving if p.path)

    return list(upgrades.values()), held


def preview_builds(repo: Repository, names: list[str]) -> dict[str, list[str]]:
    """Preview which formulae would need to be built from source.

    Rechecks the bottle repo if any source builds are initially needed, then
    recalculates the result in case a bottle has since been published; the result
    is returned only when the current settings ask before a source build.

    Args:
        repo: Repository access for the catalog and cache manager.
        names: Canonical names of the formulae being considered.

    Returns:
        A mapping of formula names -> their build deps and those deps' runtime
        closure not yet installed, or empty when no build confirmation is needed.
    """
    builds = source_builds(names, catalog=repo.catalog, cache_mgr=repo.cache_mgr)
    if builds and recheck_repo(repo.catalog):
        builds = source_builds(names, catalog=repo.catalog, cache_mgr=repo.cache_mgr)

    return builds if asks_to_build() else {}


def install_extras(
    repo: Repository, names: list[str], kind: PackageKind | None = None
) -> tuple[list[str], list[Package], dict[str, list[str]]]:
    """What an install would do beyond the names given.

    Args:
        repo: The data facade, for the catalog and installed state.
        names: The names the caller asked for.
        kind: The requested kind, or None to pick per name.

    Returns:
        Tuple of (sorted names of the missing formulae the named formulae and casks
        need, the installed formulae it would upgrade, each formula it would ask to
        build from source -> its build deps and their runtime closure not yet
        installed).
    """
    casks = _casks(repo, names, kind)
    formulae = [n for n in names if n not in casks]
    needs = {n: [n] for n in formulae} | cask_formulae(repo, casks)[0]
    upgrades, held = _dep_upgrades(repo, needs)
    upgrades, _ = drop_disabled(repo, upgrades)

    for name, _ in held:  # Held back, so it pours nothing
        needs.pop(name, None)

    installed = {p.name for p in repo.cache_mgr.installed_packages(PackageKind.FORMULA)}
    typed = {repo.catalog.resolve_alias(n) for n in formulae}

    deps = runtime_closure(
        [f for roots in needs.values() for f in roots],
        repo.catalog.runtime_deps,
        repo.catalog.resolve_alias,
        include_roots=True,
    )

    builds = preview_builds(repo, [*(deps - installed), *(p.name for p in upgrades)])

    return sorted(deps - installed - typed), upgrades, builds


@log_operation(event_prefix="install_package", log_args=["names", "kind"])
async def install_packages(
    repo: Repository,
    names: list[str],
    kind: PackageKind | None = None,
    *,
    env: BreweryENV | None = None,
    formula: PackageBackend = brew.formula_backend,
    cask: PackageBackend = brew.cask_backend,
    progress: ProgressPort | None = None,
    caveats: Notes | None = None,
    build: bool | None = None,
    hold: Collection[str] = (),
) -> tuple[list[Package], Notes]:
    """Install packages and report what the re-scan found.

    Success is decided by the filesystem, not by the backend's exit status: a
    name that is absent after the re-scan is a failure even if the install
    reported none.

    Args:
        repo: The data facade to read installed state and aliases through.
        names: Name(s) of the package(s) to install.
        kind: Kind of the package(s); None picks per name: a formula when the catalog
            has one, else a cask, else passed to brew as a formula.
        env: Brewery environment (paths), resolved by the pipeline if omitted.
        formula: Formula backend for the per-formula brew fallback.
        cask: Cask backend, for the casks brewery can't install natively.
        progress: Optional progress sink for the native pipeline.
        caveats: The list to add (name, text) caveats to: steps left to the user,
            disabled formulae not upgraded, even when the run fails, and packages
            installed or upgraded that Homebrew has deprecated.
        build: Whether the user agreed to build from source under `prompt`, or None
            when nothing asked; declined, those formulae and their dependents fail.
        hold: Formulae not to build, as the bottle repo's bottle is on its way.

    Returns:
        Tuple of (installed packages, (name, reason) failures).

    Raises:
        BrewCommandError: Propagated from provider.
    """
    casks = _casks(repo, names, kind)
    formulae = [n for n in names if n not in casks]
    caveats = [] if caveats is None else caveats
    before = {
        (p.name, p.kind): p.versions[:1] for p in repo.cache_mgr.installed_packages()
    }

    cask_needs, plan = cask_formulae(repo, casks)
    upgrades, held = _dep_upgrades(repo, {n: [n] for n in formulae} | cask_needs)
    upgrades, left_behind = drop_disabled(repo, upgrades)
    caveats += left_behind
    blocked = {n for n, _ in held}
    names = [n for n in names if n not in blocked]
    formulae = [n for n in formulae if n not in blocked]

    if blocked & {*casks}:
        plan = None  # Planned with a cask now held back, so walked again without it

    casks = [n for n in casks if n not in blocked]
    old_kegs = {p.name: Path(p.path) for p in upgrades if p.path}
    notes: dict[str, str] = {}

    if casks:
        # Any formulae run alongside, in the casks' display
        cask_notes = await install_casks(
            casks,
            repo=repo,
            backend=cask,
            formula=formula,
            env=env,
            progress=progress,
            formulae=formulae,
            old_kegs=old_kegs,
            caveats=caveats,
            plan=plan,
            build=build,
            hold=hold,
        )
        notes = dict(cask_notes)

    elif formulae:
        report = await run_install(
            formulae,
            old_kegs=old_kegs,
            catalog=repo.catalog,
            cache_mgr=repo.cache_mgr,
            formula=formula,
            run_brew=run_brew,
            env=env,
            progress=progress,
            build=build,
            hold=hold,
        )
        notes = report.errors

    repo.cache_mgr.invalidate()
    by_key: dict[tuple[str, PackageKind], Package] = {
        (p.name, p.kind): p for p in repo.cache_mgr.installed_packages()
    }

    keys: dict[str, tuple[str, PackageKind]] = {
        n: (repo.catalog.resolve_alias(n), PackageKind.FORMULA) for n in formulae
    } | {n: (n, PackageKind.CASK) for n in casks}

    installed: list[Package] = [by_key[keys[n]] for n in names if keys[n] in by_key]

    # Only what this run moved: a name already installed isn't warned about again
    ran = {*keys.values(), *((p.name, p.kind) for p in upgrades)}
    moved = [
        p for k, p in by_key.items() if k in ran and p.versions[:1] != before.get(k)
    ]
    caveats += deprecated_notes(repo, moved)

    failures: Notes = [
        (n, notes.get(keys[n][0], notes.get(n, "install failed or not found")))
        for n in names
        if keys[n] not in by_key
    ]

    # An upgrade that kept its old version failed
    failures += [
        (p.name, notes.get(p.name, "upgrade failed"))
        for p in upgrades
        if (post := by_key.get((p.name, PackageKind.FORMULA))) is None
        or post.versions[:1] == p.versions[:1]
    ]

    return installed, failures + held
