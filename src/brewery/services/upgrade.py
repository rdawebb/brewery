"""Upgrade formulae and casks, reporting what moved and what was already current."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from brewery.core.config import BreweryENV
from brewery.core.decorators import log_operation
from brewery.core.deps import outdated_group, runtime_closure
from brewery.core.host import current_platform, is_intel_mac
from brewery.core.models import Notes, Package, PackageKind, PackageStatus
from brewery.core.repo import Repository
from brewery.core.shell import run_brew
from brewery.providers import brew
from brewery.providers.base import PackageBackend
from brewery.providers.pipeline import run_upgrade
from brewery.services.cask import upgrade_casks
from brewery.services.install import preview_builds
from brewery.services.resolve import deprecated_notes, drop_disabled

if TYPE_CHECKING:
    from collections.abc import Collection

    from brewery.providers.orchestrator import InstallReport, ProgressPort

UpgradeOutcome = tuple[list[Package], list[Package], Notes, Notes]


def _select_outdated(outdated: list[Package]) -> tuple[list[Package], Notes]:
    """Everything outdated, skipping pins without failing.

    Args:
        outdated: Every outdated package, already merged.

    Returns:
        Tuple of (targets, advisories) - one advisory per pin left behind.
    """
    advisories: Notes = [
        (p.name, "pinned - not upgraded")
        for p in outdated
        if PackageStatus.PINNED in p.status
    ]

    return [p for p in outdated if PackageStatus.PINNED not in p.status], advisories


def _select_named(
    repo: Repository, installed: list[Package], names: list[str]
) -> tuple[list[Package], list[Package], Notes]:
    """Resolve explicitly named targets, holding back pins and current formulae.

    Args:
        repo: The data facade, for alias resolution.
        installed: Every installed package, already merged.
        names: The names the caller asked for.

    Returns:
        Tuple of (targets, already-current packages, failures).
    """
    by_name: dict[str, Package] = {p.name: p for p in installed}
    resolved: dict[str, str] = {n: repo.catalog.resolve_alias(n) for n in names}
    targets = [by_name[resolved[n]] for n in names if resolved[n] in by_name]
    failures: Notes = [(n, "not found") for n in names if resolved[n] not in by_name]

    targets, pinned = _drop_pinned(targets)
    targets, satisfied = _drop_satisfied(targets)

    return targets, satisfied, failures + pinned


def _drop_pinned(targets: list[Package]) -> tuple[list[Package], Notes]:
    """Hold back pinned targets. Naming one explicitly is a failure, not a skip.

    Args:
        targets: The named packages resolved against installed state.

    Returns:
        The unpinned targets, and a (name, reason) failure for each pin.
    """
    failures: Notes = [
        (p.name, "pinned - skipped")
        for p in targets
        if PackageStatus.PINNED in p.status
    ]

    return [p for p in targets if PackageStatus.PINNED not in p.status], failures


def _drop_satisfied(targets: list[Package]) -> tuple[list[Package], list[Package]]:
    """Hold back packages that are already current, to report rather than re-pour.

    The orchestrator forces requested targets past `is_satisfied`, so a current
    formula would otherwise be re-poured in full; a named cask that updates itself
    still counts as outdated, and one the catalog doesn't know (e.g. from a
    third-party tap) is left for brew to judge.

    Args:
        targets: The named packages still bound for upgrade.

    Returns:
        Tuple of (targets still worth upgrading, already-current packages).
    """
    satisfied = [
        p
        for p in targets
        if PackageStatus.OUTDATED not in p.status
        and not (
            p.kind == PackageKind.CASK and p.metadata.get("latest_version") is None
        )
    ]
    skip = {p.name for p in satisfied}

    return [p for p in targets if p.name not in skip], satisfied


def _with_outdated_links(
    installed: list[Package], targets: list[Package]
) -> tuple[list[Package], Notes]:
    """Add each formula target's outdated links, holding back any that reach a pin.

    A pinned link can't move with the target, and upgrading around it would leave it
    linked against an old version; a held target's whole group stays behind; any group
    containing one of its members reaches the same pin, so the holds are consistent.

    Args:
        installed: Every installed package, already merged.
        targets: The packages selected for upgrade.

    Returns:
        Tuple of (targets plus their outdated links, (name, reason) per held target).
    """
    by_name = {p.name: p for p in installed if p.kind == PackageKind.FORMULA}
    kept: dict[str, Package] = {}
    held: Notes = []

    for target in targets:
        if target.kind != PackageKind.FORMULA:
            kept.setdefault(target.name, target)
            continue

        group, pins = outdated_group(by_name, target)
        if pins:
            held.append(
                (
                    target.name,
                    f"needs pinned {', '.join(pins)} upgraded too - unpin to upgrade",
                )
            )
            continue

        for pkg in group:
            kept.setdefault(pkg.name, pkg)

    return list(kept.values()), held


def _select_targets(
    repo: Repository, installed: list[Package], names: list[str] | None, greedy: bool
) -> tuple[list[Package], list[Package], Notes, Notes]:
    """Resolve the packages to upgrade, and what to say about the ones skipped.

    Args:
        repo: The data facade, for alias resolution and the outdated set.
        installed: Every installed package, already merged.
        names: Explicit targets, or None for "everything outdated".
        greedy: With no names, also upgrade casks that update themselves.

    Returns:
        Tuple of (targets, already-current packages, advisories, failures).
    """
    satisfied: list[Package] = []
    if names is None:
        targets, skipped = _select_outdated(repo.get_outdated(greedy=greedy))

    else:
        targets, satisfied, skipped = _select_named(repo, installed, names)

    # Before the links, so a disabled target moves nothing; after, as a link may be one
    targets, disabled = drop_disabled(repo, targets)
    targets, held = _with_outdated_links(installed, targets)
    targets, links = drop_disabled(repo, targets)
    links = [note for note in links if note not in disabled]
    held = skipped + disabled + held

    # A held target is skipped in a bulk upgrade, like a pin, but fails when named;
    # a disabled link wasn't named, so never fails
    if names is None:
        return targets, [], held + links, []

    return targets, satisfied, links, held


def _filter_kind(
    targets: list[Package], satisfied: list[Package], kind: PackageKind | None
) -> tuple[list[Package], list[Package]]:
    """Restrict the batch to one kind, or pass it through when unfiltered.

    Args:
        targets: The packages selected for upgrade.
        satisfied: The packages already found current.
        kind: The kind to keep, or None for both.

    Returns:
        The two lists, filtered.
    """
    if kind is None:
        return targets, satisfied

    return (
        [p for p in targets if p.kind == kind],
        [p for p in satisfied if p.kind == kind],
    )


def _active_version(pkg: Package) -> str | None:
    """The package's active version, or None when it records none.

    Args:
        pkg: The package to read.

    Returns:
        The first recorded version, or None.
    """
    return pkg.versions[0] if pkg.versions else None


def _old_kegs(targets: list[Package]) -> dict[str, Path]:
    """The keg path each formula target is being upgraded away from.

    Args:
        targets: The packages selected for upgrade.

    Returns:
        Keg path by formula name, skipping targets with no recorded path.
    """
    return {
        p.name: Path(p.path)
        for p in targets
        if p.kind == PackageKind.FORMULA and p.path
    }


def _pipeline_failures(report: InstallReport | None) -> Notes:
    """The per-formula failures the native pipeline recorded.

    Includes dependencies pulled into the closure.

    Args:
        report: The report from `run_upgrade`, or None when no formula ran.

    Returns:
        One (name, reason) failure per failed formula, sorted by name.
    """
    if report is None:
        return []

    errors = report.errors

    return sorted((name, errors.get(name, "upgrade failed")) for name in report.failed)


def _classify_outcome(
    touched: list[str], pre_versions: dict[str, str | None], post: dict[str, Package]
) -> tuple[list[Package], list[Package]]:
    """Split the packages the run touched by whether their version actually moved.

    Args:
        touched: Every name the run handled, including ones found already current.
        pre_versions: The version each was on beforehand, keyed by name.
        post: The re-scanned installed set, keyed by name.

    Returns:
        Tuple of (upgraded, still-current) packages. A name the re-scan no longer
        knows about is dropped from both.
    """
    upgraded: list[Package] = []
    current: list[Package] = []

    for name in touched:
        pkg = post.get(name)
        if pkg is None:
            continue

        if _active_version(pkg) != pre_versions.get(name):
            upgraded.append(pkg)

        else:
            current.append(pkg)

    return upgraded, current


def select_upgrade(
    repo: Repository,
    names: list[str] | None = None,
    kind: PackageKind | None = None,
    greedy: bool = False,
) -> tuple[list[Package], list[Package], Notes, Notes]:
    """Preview what an upgrade would do: shared by the prompt and the run.

    Args:
        repo: The data facade to read installed state and aliases through.
        names: Explicit targets, or None for "everything outdated".
        kind: The kind to keep, or None for both.
        greedy: With no names, also upgrade casks that update themselves.

    Returns:
        Tuple of (targets, already-current packages, advisories, failures); targets
        include the outdated formulae linked to the named ones.
    """
    installed: list[Package] = repo.cache_mgr.installed_packages()
    targets, satisfied, advisories, failures = _select_targets(
        repo, installed, names, greedy
    )
    targets, satisfied = _filter_kind(targets, satisfied, kind)

    return targets, satisfied, advisories, failures


def upgrade_builds(repo: Repository, targets: list[Package]) -> dict[str, list[str]]:
    """Formulae (and deps) that would be built when upgrading `targets`.

    Walks nothing off Intel macOS, the only host that builds.

    Args:
        repo: The data facade, for the catalog and installed state.
        targets: The packages selected for upgrade, from `select_upgrade`.

    Returns:
        Each name that would build, from the targets and the deps they'd add -> its
        missing build deps.
    """
    if not is_intel_mac(current_platform()):
        return {}

    formulae = [p.name for p in targets if p.kind == PackageKind.FORMULA]
    installed = {p.name for p in repo.cache_mgr.installed_packages(PackageKind.FORMULA)}
    deps = runtime_closure(
        formulae,
        repo.catalog.runtime_deps,
        repo.catalog.resolve_alias,
        include_roots=False,
    )

    return preview_builds(repo, [*formulae, *(deps - installed)])


@log_operation(event_prefix="upgrade_packages", log_args=["names", "kind"])
async def upgrade_packages(
    repo: Repository,
    names: list[str] | None = None,
    kind: PackageKind | None = None,
    *,
    greedy: bool = False,
    env: BreweryENV | None = None,
    formula: PackageBackend = brew.formula_backend,
    cask: PackageBackend = brew.cask_backend,
    progress: ProgressPort | None = None,
    caveats: Notes | None = None,
    build: bool | None = None,
    hold: Collection[str] = (),
    selected: tuple[list[Package], list[Package], Notes, Notes] | None = None,
) -> UpgradeOutcome:
    """Upgrade packages and report upgraded, up-to-date, advisories, failures.

    Naming a formula that is already current reports it as up-to-date rather
    than reinstalling it.

    Args:
        repo: The data facade to read installed state and aliases through.
        names: Name(s) of the package(s) to upgrade.
        kind: Kind of the package(s) (formula, cask, auto (default))
        greedy: With no names, also upgrade casks that update themselves.
        env: Brewery environment (paths), resolved by the pipeline if omitted.
        formula: Formula backend for the per-formula brew fallback.
        cask: Cask backend for the casks brewery can't upgrade.
        progress: Optional progress sink for the native pipeline.
        caveats: The list to add (name, text) caveats to: steps left to the user,
            even when the run fails, and upgraded packages Homebrew has deprecated.
        build: Whether the user agreed to build from source under `prompt`, or None
            when nothing asked; declined, those formulae and their dependents fail.
        hold: Formulae not to build, as the bottle repo's bottle is on its way.
        selected: What `select_upgrade` chose for the prompt.

    Returns:
        Tuple of (upgraded packages, already up-to-date packages, (name, reason)
        advisories, (name, reason) failures).

    Raises:
        BrewCommandError: Propagated from provider.
    """
    targets, satisfied, advisories, failures = selected or select_upgrade(
        repo, names, kind, greedy
    )

    formula_names = [p.name for p in targets if p.kind == PackageKind.FORMULA]
    cask_names = [p.name for p in targets if p.kind == PackageKind.CASK]
    pre_versions: dict[str, str | None] = {
        p.name: _active_version(p) for p in (*targets, *satisfied)
    }

    # The formulae upgrade alongside the casks, in one display
    formula_run: asyncio.Task[InstallReport] | None = None
    if formula_names:
        formula_run = asyncio.create_task(
            run_upgrade(
                formula_names,
                _old_kegs(targets),
                catalog=repo.catalog,
                cache_mgr=repo.cache_mgr,
                formula=formula,
                run_brew=run_brew,
                env=env,
                progress=progress,
                build=build,
                hold=hold,
            )
        )

    cask_failures: Notes = []
    caveats = [] if caveats is None else caveats

    try:
        if cask_names:
            cask_failures = await upgrade_casks(
                cask_names,
                repo=repo,
                backend=cask,
                env=env,
                progress=progress,
                formula_run=formula_run,
                caveats=caveats,
            )

        report = await formula_run if formula_run else None

    finally:
        if formula_run:  # Left running only if the casks failed
            formula_run.cancel()
            await asyncio.gather(formula_run, return_exceptions=True)

    # Only invalidate the cache if something actually changed
    if formula_names or cask_names:
        repo.cache_mgr.invalidate()

    post: dict[str, Package] = {p.name: p for p in repo.cache_mgr.installed_packages()}

    # A failed upgrade keeps its old version, so by version alone it would look
    # "already current": exclude pipeline failures before classifying
    pipeline_failures = [*_pipeline_failures(report), *cask_failures]
    failed = {name for name, _ in pipeline_failures}
    touched = [
        n
        for n in (*formula_names, *cask_names, *(p.name for p in satisfied))
        if n not in failed
    ]
    upgraded, current = _classify_outcome(touched, pre_versions, post)
    caveats += deprecated_notes(repo, upgraded)

    return upgraded, current, advisories, failures + pipeline_failures
