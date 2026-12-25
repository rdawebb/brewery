"""Assemble and run the native bottle pipeline for a set of formulae."""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path

import httpx2

from brewery.core.catalog.parser import candidate_tags
from brewery.core.config import BreweryENV, get_brewery_env
from brewery.core.deps import runtime_closure
from brewery.core.host import Platform, current_platform, is_intel_mac
from brewery.core.settings import Settings, load_settings
from brewery.providers.base import PackageBackend
from brewery.providers.downloader import Downloader
from brewery.providers.install_adapters import (
    BrewAdapter,
    CatalogAdapter,
    CatalogSource,
    InstalledSource,
)
from brewery.providers.manifest import BottleTabInfo, fetch_bottle_tab
from brewery.providers.orchestrator import (
    BUILD_CMD,
    InstallConfig,
    InstallReport,
    Orchestrator,
    ProgressPort,
    with_build_deps,
)

RunBrew = Callable[[list[str]], Awaitable[object]]

# httpx2's 5s default is too tight for streaming a bottle body; read/write
# timeouts are per-socket-operation, not whole-request, so 30s bounds a stall
# without capping how long a large bottle may take
PIPELINE_TIMEOUT = httpx2.Timeout(30.0, connect=10.0)


def _catalog_adapter(
    catalog: CatalogSource,
    cache_mgr: InstalledSource,
    plat: Platform | None,
    settings: Settings,
) -> CatalogAdapter:
    """The catalog adapter, with the bottle repo's tags if set (Intel Mac only).

    Args:
        catalog: The catalog backing formula/alias/dependency lookups.
        cache_mgr: Installed-state cache, used to answer `is_satisfied`.
        plat: This host's platform, or None when unknown.
        settings: The loaded settings.

    Returns:
        The adapter.
    """
    repo_on = is_intel_mac(plat) and bool(settings.bottles.repo_url)

    return CatalogAdapter(
        catalog=catalog,
        cache_mgr=cache_mgr,
        repo_tags=candidate_tags(plat) if plat is not None and repo_on else (),
    )


def asks_to_build() -> bool:
    """Whether a run asks before building.

    Returns:
        True if host is Intel Mac and `build_from_source` set to `prompt`.
    """
    return (
        is_intel_mac(current_platform())
        and load_settings().intel.build_from_source == "prompt"
    )


def source_builds(
    names: Iterable[str], *, catalog: CatalogSource, cache_mgr: InstalledSource
) -> dict[str, list[str]]:
    """Formulae that would be built from source on Intel macOS.

    Returns an empty dictionary on other platforms; unknown formulae are ignored.

    Args:
        names: Canonical names of the formulae to check.
        catalog: Catalog used to look up formulae and their dependencies.
        cache_mgr: Installed-state cache used by the catalog adapter.

    Returns:
        Dict mapping each formula that would build, sorted -> a sorted list of its
        build deps and their runtime closure not yet installed; a build dep with no
        usable bottle builds too, so it gets an entry of its own.
    """
    plat = current_platform()
    if not is_intel_mac(plat):
        return {}

    adapter = _catalog_adapter(catalog, cache_mgr, plat, load_settings())

    # Unknown formulae go to brew, so not counted
    _, builds = with_build_deps(names, adapter)

    return {
        n: sorted(
            d
            for d in runtime_closure(
                adapter.build_deps(n),
                adapter.runtime_deps,
                adapter.resolve_alias,
                include_roots=True,
            )
            if not adapter.is_satisfied(d)
        )
        for n in sorted(builds)
    }


def pending_bottles(names: Iterable[str], *, catalog: CatalogSource) -> dict[str, str]:
    """Return matching repository bottle versions for formulae that would build.

    Only returns entries when running on an Intel Mac with repository URL configured;
    a formula is included if the catalog has a repository bottle for it whose tag is
    valid for the current platform.

    Args:
        names: Canonical names of formulae that would otherwise build.
        catalog: Catalog used to look up repository bottles.

    Returns:
        A mapping of formula names -> versions of their matching repo bottles;
        empty when the platform or settings are unsupported.
    """
    plat, settings = current_platform(), load_settings()
    if plat is None or not (is_intel_mac(plat) and settings.bottles.repo_url):
        return {}

    tags = candidate_tags(plat)

    return {
        n: rb.version
        for n in names
        if (rb := catalog.get_repo_bottle(n)) is not None and rb.tag in tags
    }


def build_orchestrator(
    *,
    catalog: CatalogSource,
    cache_mgr: InstalledSource,
    formula: PackageBackend,
    client: httpx2.AsyncClient,
    env: BreweryENV,
    run_brew: RunBrew,
    progress: ProgressPort | None = None,
    build: bool | None = None,
    hold: Iterable[str] = (),
) -> Orchestrator:
    """Assemble an Orchestrator bound to an open client and the given ports.

    Shared by `run_install` and `run_upgrade`.

    Args:
        catalog: The catalog backing formula/alias/dependency lookups.
        cache_mgr: Installed-state cache, used to answer `is_satisfied`.
        formula: Formula backend for the per-formula brew fallback.
        client: An open httpx2.AsyncClient.
        env: Brewery environment (paths).
        run_brew: Async `brew <args>` runner for link/postinstall fallback.
        progress: Optional progress sink forwarded to the Orchestrator.
        build: Whether the user agreed to build from source under `prompt`, or
            None when nothing asked.
        hold: Formulae not to build, as the bottle repo's bottle is on its way.

    Returns:
        A configured Orchestrator.
    """
    plat, settings = current_platform(), load_settings()
    choice = settings.intel.build_from_source if is_intel_mac(plat) else "never"
    suggest = "always" if choice == "prompt" else "prompt/always"
    hint = f"to build from source: {BUILD_CMD} {suggest}"

    if choice == "prompt" and build is False:
        hint = f"build declined - accept the prompt next time, or {BUILD_CMD} always"

    config = InstallConfig(
        prefix=env.prefix,
        repository=env.repository,
        api_path=str(env.api_path),  # <cache>/api/formula.jws.json
        staging_root=env.prefix / "var" / "homebrew" / ".staging",
        build_from_source=choice == "always" or (choice == "prompt" and build is True),
        build_hint=hint,
        hold=frozenset(hold),
    )

    adapter = _catalog_adapter(catalog, cache_mgr, plat, settings)
    fetch_tab = functools.partial(fetch_bottle_tab, client)

    async def tab_fetcher(*, bottle_sha256: str, **kw) -> BottleTabInfo:
        """A repo bottle's tab from the index, else the tab from core's manifest.

        Args:
            bottle_sha256: The bottle's digest.
            **kw: The rest of `fetch_bottle_tab`'s keywords.

        Returns:
            The bottle's tab.
        """
        tab = adapter.repo_tab(bottle_sha256)

        return tab or await fetch_tab(bottle_sha256=bottle_sha256, **kw)

    return Orchestrator(
        catalog=adapter,
        downloader=Downloader(cache_dir=env.bottle_cache, client=client),
        tab_fetcher=tab_fetcher,
        brew=BrewAdapter(formula, run_brew),
        config=config,
        progress=progress,
    )


async def run_install(
    names: list[str],
    *,
    deps: list[str] | None = None,
    old_kegs: dict[str, Path] | None = None,
    catalog: CatalogSource,
    cache_mgr: InstalledSource,
    formula: PackageBackend,
    run_brew: RunBrew,
    env: BreweryENV | None = None,
    progress: ProgressPort | None = None,
    build: bool | None = None,
    hold: Iterable[str] = (),
) -> InstallReport:
    """Install `names` via the native pipeline, brew-falling-back per formula.

    Args:
        names: Formula names to install (deps resolved from the catalog).
        deps: Formulae to install as dependencies, not on request.
        old_kegs: Installed formulae to upgrade in the same run -> current keg.
        catalog: The catalog backing formula/alias/dependency lookups.
        cache_mgr: Installed-state cache, used to answer `is_satisfied`.
        formula: Formula backend for the per-formula brew fallback.
        run_brew: Async `brew <args>` runner for link/postinstall fallback.
        env: Brewery environment, resolved if omitted.
        progress: Optional progress sink forwarded to the Orchestrator.
        build: Whether the user agreed to build from source under `prompt`, or
            None when nothing asked.
        hold: Formulae not to build, as the bottle repo's bottle is on its way.

    Returns:
        The InstallReport (per-formula outcomes).
    """
    env = env or get_brewery_env()

    async with httpx2.AsyncClient(timeout=PIPELINE_TIMEOUT) as client:
        orchestrator = build_orchestrator(
            catalog=catalog,
            cache_mgr=cache_mgr,
            formula=formula,
            client=client,
            env=env,
            run_brew=run_brew,
            progress=progress,
            build=build,
            hold=hold,
        )

        return await orchestrator.install(names, old_kegs, deps or ())


async def run_upgrade(
    names: list[str],
    old_kegs: dict[str, Path],
    *,
    catalog: CatalogSource,
    cache_mgr: InstalledSource,
    formula: PackageBackend,
    run_brew: RunBrew,
    env: BreweryENV | None = None,
    progress: ProgressPort | None = None,
    build: bool | None = None,
    hold: Iterable[str] = (),
) -> InstallReport:
    """Upgrade `names` via the native pipeline, brew-falling-back per formula.

    Args:
        names: Formula names to upgrade (already resolved to outdated targets).
        old_kegs: Each target's current active keg, to unlink and stamp as replaced.
        catalog: The catalog backing formula/alias/dependency lookups.
        cache_mgr: Installed-state cache, used to answer `is_satisfied`.
        formula: Formula backend for the per-formula brew fallback.
        run_brew: Async `brew <args>` runner for link/postinstall fallback.
        env: Brewery environment, resolved if omitted.
        progress: Optional progress sink forwarded to the Orchestrator.
        build: Whether the user agreed to build from source under `prompt`, or
            None when nothing asked.
        hold: Formulae not to build, as the bottle repo's bottle is on its way.

    Returns:
        The InstallReport (per-formula outcomes).
    """
    env = env or get_brewery_env()

    async with httpx2.AsyncClient(timeout=PIPELINE_TIMEOUT) as client:
        orch = build_orchestrator(
            catalog=catalog,
            cache_mgr=cache_mgr,
            formula=formula,
            client=client,
            env=env,
            run_brew=run_brew,
            progress=progress,
            build=build,
            hold=hold,
        )

        return await orch.upgrade(names, old_kegs)
