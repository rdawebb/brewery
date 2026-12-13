"""Assemble and run the native bottle pipeline for a set of formulae."""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx2

from brewery.core.catalog.parser import candidate_tags
from brewery.core.config import BreweryENV, get_brewery_env
from brewery.core.host import current_platform, is_intel_mac
from brewery.core.settings import load_settings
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
    InstallConfig,
    InstallReport,
    Orchestrator,
    ProgressPort,
)

RunBrew = Callable[[list[str]], Awaitable[object]]

# httpx2's 5s default is too tight for streaming a bottle body; read/write
# timeouts are per-socket-operation, not whole-request, so 30s bounds a stall
# without capping how long a large bottle may take
PIPELINE_TIMEOUT = httpx2.Timeout(30.0, connect=10.0)


def build_orchestrator(
    *,
    catalog: CatalogSource,
    cache_mgr: InstalledSource,
    formula: PackageBackend,
    client: httpx2.AsyncClient,
    env: BreweryENV,
    run_brew: RunBrew,
    progress: ProgressPort | None = None,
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

    Returns:
        A configured Orchestrator.
    """
    plat = current_platform()
    intel, settings = is_intel_mac(plat), load_settings()
    repo_on = intel and bool(settings.bottles.repo_url)
    config = InstallConfig(
        prefix=env.prefix,
        repository=env.repository,
        api_path=str(env.api_path),  # <cache>/api/formula.jws.json
        staging_root=env.prefix / "var" / "homebrew" / ".staging",
        # "prompt" stays off until the up-front confirmation asks
        build_from_source=intel and settings.intel.build_from_source == "always",
    )

    adapter = CatalogAdapter(
        catalog=catalog,
        cache_mgr=cache_mgr,
        repo_tags=candidate_tags(plat) if plat is not None and repo_on else (),
    )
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
        )

        return await orch.upgrade(names, old_kegs)
