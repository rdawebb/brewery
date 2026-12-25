"""Install + upgrade orchestration: resolve the runtime closure, fetch bottles + manifests
concurrently, and run the native pipeline in dependency order with per-formula brew fallback.
"""

from __future__ import annotations

import asyncio
import functools
import shutil
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any, Protocol

from brewery.core.catalog.parser import platform_tag
from brewery.core.deps import runtime_closure
from brewery.core.errors import (
    CellarError,
    DownloadError,
    ExtractionError,
    LinkError,
    ManifestError,
    OperationInProgressError,
    RelocationError,
)
from brewery.core.host import current_platform
from brewery.core.locks import formula_lock
from brewery.core.logging import BreweryLogger, get_logger
from brewery.core.version import PkgVersion
from brewery.providers import steps as install_steps
from brewery.providers.bottle_config import install_etc_var
from brewery.providers.cellar import install_to_cellar, rmtree
from brewery.providers.downloader import BottleRef, ProgressCb
from brewery.providers.extractor import extract_bottle
from brewery.providers.linker import link_keg, unlink_keg
from brewery.providers.linux_runtime import RUNTIME_FORMULAE, set_up_linux_runtime
from brewery.providers.manifest import BottleTabInfo
from brewery.providers.receipt import (
    RuntimeDependency,
    Source,
    build_receipt,
    read_receipt,
    write_receipt,
)
from brewery.providers.relocator import StreamRelocator, formula_tokens
from brewery.providers.retention import mark_replaced

log: BreweryLogger = get_logger(__name__)


class FormulaRowP(Protocol):
    """Protocol for interacting with formula rows.

    Declared as read-only properties rather than plain attributes: a protocol's
    mutable attributes are invariant and require a writable target, which the
    frozen `catalog.store.FormulaRow` is not. Nothing here ever writes to a row.
    """

    @property
    def name(self) -> str:
        """The canonical formula name."""
        ...

    @property
    def tap(self) -> str | None:
        """The tap the formula came from, if recorded."""
        ...

    @property
    def version(self) -> str:
        """The upstream version string."""
        ...

    @property
    def revision(self) -> int:
        """Homebrew's packaging revision."""
        ...

    @property
    def version_scheme(self) -> int:
        """The formula's version-comparison scheme."""
        ...

    @property
    def keg_only(self) -> bool:
        """Whether the formula is keg-only (never linked into the prefix)."""
        ...

    @property
    def post_install(self) -> bool:
        """Whether the formula defines a post-install step."""
        ...

    @property
    def post_install_steps(self) -> Any | None:
        """The formula's declarative post-install steps, if any."""
        ...

    @property
    def bottle_url(self) -> str | None:
        """The bottle download URL, or None when no bottle exists here."""
        ...

    @property
    def bottle_sha256(self) -> str | None:
        """The bottle's sha256, or None when no bottle exists here."""
        ...

    @property
    def bottle_cellar(self) -> str | None:
        """The cellar path the bottle was built for, if recorded."""
        ...

    @property
    def bottle_rebuild(self) -> int:
        """The bottle's rebuild counter."""
        ...

    @property
    def repo_bottle(self) -> bool:
        """Whether the bottle is the bottle repo's, as core has none for this host."""
        ...


class CatalogPort(Protocol):
    """Protocol for interacting with the formula catalog."""

    def get_formula(self, name: str) -> FormulaRowP | None:
        """Get a formula by name.

        Args:
            name: The name of the formula to retrieve.

        Returns:
            The formula row if found, else None.
        """
        ...

    def resolve_alias(self, name: str) -> str:
        """Resolve a formula alias to its canonical name.

        Args:
            name: The name of the formula to resolve.

        Returns:
            The canonical name of the formula.
        """
        ...

    def runtime_deps(self, name: str) -> list[str]:
        """Direct *runtime* dependency names (deps WHERE kind='runtime').

        Args:
            name: The name of the formula to retrieve.

        Returns:
            The formula row if found, else None.
        """
        ...

    def build_deps(self, name: str) -> list[str]:
        """Direct *build* dependency names (deps WHERE kind='build').

        Args:
            name: The canonical formula name.

        Returns:
            The names of its direct build dependencies.
        """
        ...

    def aliases_of(self, name: str) -> list[str]:
        """Aliases that resolve to this formula (reverse of the alias table).

        Args:
            name: The name of the formula to retrieve.

        Returns:
            The formula row if found, else None.
        """
        ...

    def is_satisfied(self, name: str) -> bool:
        """True if already installed at (at least) the catalog version.

        Args:
            name: The name of the formula to check.

        Returns:
            True if the formula is satisfied, False otherwise.
        """
        ...


class DownloadPort(Protocol):
    """Protocol for interacting with the bottle downloader."""

    async def fetch(
        self, ref: BottleRef, *, on_progress: ProgressCb | None = None
    ) -> Path:
        """Fetch a bottle by its reference.

        Args:
            ref (BottleRef): The reference to the bottle to fetch.
            on_progress: Optional callback fed (downloaded_bytes, total_or_None).

        Returns:
            Path: The path to the downloaded bottle.
        """
        ...


class TabFetcher(Protocol):
    """Protocol for interacting with the bottle tab fetcher."""

    async def __call__(
        self,
        *,
        name: str,
        version: str,
        bottle_sha256: str,
        revision: int,
        rebuild: int,
    ) -> BottleTabInfo:
        """Fetch the bottle tab information for a given formula.

        Args:
            name: The name of the formula.
            version: The version of the formula.
            bottle_sha256: The SHA256 checksum of the bottle.
            revision: The revision number of the formula.
            rebuild: The bottle rebuild counter.

        Returns:
            BottleTabInfo: The bottle tab information.
        """
        ...


class BrewPort(Protocol):
    """Protocol for interacting with Homebrew."""

    async def install(self, name: str) -> bool:
        """Install a formula.

        Args:
            name: The name of the formula to install.

        Returns:
            True if the installation was successful, False otherwise.
        """
        ...

    async def upgrade(self, name: str) -> bool:
        """Upgrade a formula.

        Args:
            name: The name of the formula to upgrade.

        Returns:
            True if the upgrade was successful, False otherwise.
        """
        ...

    async def link(self, name: str) -> bool:
        """Link a formula.

        Args:
            name: The name of the formula to link.

        Returns:
            True if the linking was successful, False otherwise.
        """
        ...

    async def post_install(self, name: str) -> bool:
        """Run post-install steps for a formula.

        Args:
            name: The name of the formula to run post-install steps for.

        Returns:
            True if the post-install steps were successful, False otherwise.
        """
        ...

    async def fetch_source(self, name: str) -> bool:
        """Download a formula's sources, ready for a build.

        Args:
            name: The name of the formula to fetch.

        Returns:
            True if the fetch was successful, False otherwise.
        """
        ...

    async def build(self, name: str, *, upgrade: bool) -> bool:
        """Build a formula from source.

        Args:
            name: The name of the formula to build.
            upgrade: Whether this replaces an installed version.

        Returns:
            True if the build was successful, False otherwise.
        """
        ...


class ProgressPort(Protocol):
    """Sink for install/upgrade progress events (UI-agnostic).

    Every call happens on the event-loop thread, a no-op default keeps the pipeline
    silent when no reporter is bound.
    """

    def begin(self, total: int) -> None:
        """Signal the start of a transaction installing `total` packages."""
        ...

    def update(
        self,
        name: str,
        stage: str,
        done: int | None = None,
        total: int | None = None,
    ) -> None:
        """Report progress for `name` at `stage`.

        Stages are "download", "install" (the native pour), "brew" (handed to
        the brew fallback) and "build" (brew building from source); for the
        download stage, `done`/`total` are byte counts (total may be None when
        the server sent no Content-Length).
        """
        ...

    def finish(self, name: str, outcome: str) -> None:
        """Signal that `name` reached a terminal `Outcome` (by value)."""
        ...

    def end(self) -> None:
        """Tear the reporter down and hand the terminal back."""
        ...


class _NullProgress:
    """No-op ProgressPort; the default when no reporter is bound."""

    def begin(self, total: int) -> None:
        """Ignore the transaction start."""

    def update(
        self,
        name: str,
        stage: str,
        done: int | None = None,
        total: int | None = None,
    ) -> None:
        """Ignore a progress update."""

    def finish(self, name: str, outcome: str) -> None:
        """Ignore a package completion."""

    def end(self) -> None:
        """Ignore teardown."""


NULL_PROGRESS: ProgressPort = _NullProgress()

BUILD_CMD = "brewery config set intel.build_from_source"


@dataclass(frozen=True)
class InstallConfig:
    """Configuration for installing a formula."""

    prefix: Path
    repository: Path
    api_path: str  # source.path in the receipt, e.g. <cache>/api/formula.jws.json
    staging_root: Path | None = None  # Defaults to <prefix>/var/homebrew/.staging
    build_from_source: bool = False  # Build when no bottle can be poured
    # The note's hint for an unbottled formula when building is off
    build_hint: str = f"to build from source: {BUILD_CMD} prompt/always"
    # Unbottled formulae to defer, as the bottle repo will likely provide it soon
    hold: frozenset[str] = frozenset()

    @property
    def cellar(self) -> Path:
        """The Cellar directory for the formula.

        Returns:
            Path: The Cellar directory for the formula.
        """
        return self.prefix / "Cellar"

    def staging(self) -> Path:
        """The staging directory for the formula.

        Returns:
            Path: The staging directory for the formula.
        """
        return self.staging_root or (self.prefix / "var" / "homebrew" / ".staging")


class Outcome(Enum):
    """Possible outcomes of the installation process."""

    NATIVE = "native"  # Installed + linked natively
    NATIVE_KEG_ONLY = "native_keg_only"  # Installed natively, keg-only (not linked)
    BREW_INSTALL = "brew_install"  # Native failed -> brew installed
    BREW_LINK = "brew_link"  # Installed natively, brew did the linking
    BREW_UPGRADE = "brew_upgrade"  # Upgraded via brew
    BREW_BUILD = "brew_build"  # No bottle to pour -> brew built from source
    INSTALLED_UNLINKED = (
        "installed_unlinked"  # Installed, neither we nor brew could link
    )
    SKIPPED_DEP_FAILED = "skipped_dep_failed"
    FAILED = "failed"  # Native and brew both failed


_INSTALLED = {
    Outcome.NATIVE,
    Outcome.NATIVE_KEG_ONLY,
    Outcome.BREW_INSTALL,
    Outcome.BREW_LINK,
    Outcome.BREW_BUILD,
    Outcome.INSTALLED_UNLINKED,
}


@dataclass
class InstallReport:
    """Report on the outcome of the installation process.

    `notes` is diagnostic: a formula that fell back to brew successfully still
    records why it fell back; `outcomes` is the sole source of truth for whether
    a formula installed, `errors` is derived from it.
    """

    outcomes: dict[str, Outcome] = field(default_factory=dict)
    notes: dict[str, list[str]] = field(default_factory=dict)

    def add_note(self, name: str, msg: str) -> None:
        """Record a diagnostic for `name`, keeping any earlier ones.

        Args:
            name: The formula the note is about.
            msg: The diagnostic message.
        """
        self.notes.setdefault(name, []).append(msg)

    @property
    def installed(self) -> list[str]:
        """List of all installed formulae.

        Returns:
            The list of all installed formulae.
        """
        return [n for n, o in self.outcomes.items() if o in _INSTALLED]

    @property
    def failed(self) -> list[str]:
        """List of all failed formulae.

        Returns:
            The list of all failed formulae.
        """
        return [
            n
            for n, o in self.outcomes.items()
            if o in (Outcome.FAILED, Outcome.SKIPPED_DEP_FAILED)
        ]

    @property
    def errors(self) -> dict[str, str]:
        """Notes for the formulae that actually failed.

        Returns:
            Failed formula name -> its notes, joined.
        """
        failed = set(self.failed)

        return {n: "; ".join(m) for n, m in self.notes.items() if n in failed}


def _host_tag() -> str:
    """The bottle tag naming this host, for "no bottle here" diagnostics.

    Returns:
        The host's bottle tag (e.g. `sequoia`), or `"this platform"` when the
        host is not one brew publishes bottles for.
    """
    plat = current_platform()

    return platform_tag(platform=plat) if plat is not None else "this platform"


def _bottle_ref(name: str, fr: FormulaRowP | None) -> BottleRef | None:
    """The bottle `fr` publishes for this host, or None when it publishes none.

    `catalog.parser.resolve_bottle` leaves url and digest empty when no bottle
    matches any tag this host accepts.

    Args:
        name: The canonical formula name, carried on the reference.
        fr: The formula row, or None when the catalog does not know the formula.

    Returns:
        A `BottleRef` to fetch, or None when there is nothing bottled to fetch.
    """
    if fr is None or not fr.bottle_url or not fr.bottle_sha256:
        return None

    return BottleRef(name, fr.bottle_url, fr.bottle_sha256)


def with_build_deps(
    names: Iterable[str], catalog: CatalogPort
) -> tuple[set[str], set[str]]:
    """`names` plus what their source builds need poured first.

    A formula with no bottle builds, so its missing build deps and their runtime
    closure join; any of those with no bottle builds too, so the walk repeats.

    Args:
        names: Canonical names of the formulae a run would pour or build.
        catalog: The catalog, for bottles, deps and installed state.

    Returns:
        Tuple of (`names` and the build deps they add, the names that build).
    """
    todo, builds = set(names), set[str]()
    while new := {
        n
        for n in todo - builds
        if (fr := catalog.get_formula(n)) and not _bottle_ref(n, fr)
    }:
        builds |= new
        needs = runtime_closure(
            (d for n in new for d in catalog.build_deps(n)),
            catalog.runtime_deps,
            catalog.resolve_alias,
            include_roots=True,
        )
        todo |= {d for d in needs if not catalog.is_satisfied(d)}

    return todo, builds


@dataclass
class _NativeResult:
    """Result of the in-thread native pipeline for one formula."""

    stage: str | None  # None = success; else 'lock' | 'install' | 'link'
    dest: Path | None = None
    error: str | None = None
    config_error: str | None = None  # Bottled etc/var config that would not copy


class Orchestrator:
    """Orchestrates the installation of formulae."""

    def __init__(
        self,
        *,
        catalog: CatalogPort,
        downloader: DownloadPort,
        tab_fetcher: TabFetcher,
        brew: BrewPort,
        config: InstallConfig,
        install_concurrency: int = 8,
        tab_concurrency: int = 8,
        progress: ProgressPort | None = None,
    ) -> None:
        """Initialises the orchestrator.

        Args:
            catalog: The catalog port.
            downloader: The downloader port.
            tab_fetcher: The tab fetcher.
            brew: The brew port.
            config: The installation configuration.
            install_concurrency: The number of concurrent installations. Defaults to 4.
            tab_concurrency: Maximum concurrent manifest tab fetches. Defaults to 8.
            progress: Optional progress sink; defaults to a no-op reporter.
        """
        self.catalog = catalog
        self.downloader = downloader
        self.tab_fetcher = tab_fetcher
        self.brew = brew
        self.cfg = config
        self.progress = progress or NULL_PROGRESS
        self._install_sem = asyncio.Semaphore(install_concurrency)
        self._tab_sem = asyncio.Semaphore(tab_concurrency)
        # Apart from `_install_sem`, so an hours-long build never holds a pour's
        # slot; one at a time, as each build already runs make on every core
        self._build_sem = asyncio.Semaphore(1)

    async def install(
        self,
        requested: list[str],
        old_kegs: dict[str, Path] | None = None,
        deps: Iterable[str] = (),
    ) -> InstallReport:
        """Installs the requested formulae.

        Args:
            requested: The list of requested formulae.
            old_kegs: Installed formulae to upgrade in the same run (outdated deps
                of the requested ones, and their outdated links) -> current keg.
            deps: Formulae to install as dependencies, not on request: a cask's
                `depends_on formula`.

        Returns:
            InstallReport: The report on the installation outcome.
        """
        req = {self.catalog.resolve_alias(n) for n in requested}
        old_kegs = old_kegs or {}
        closure = self._closure([*req, *deps, *old_kegs], include_roots=True)
        to_install = {
            n for n in closure if n in old_kegs or not self.catalog.is_satisfied(n)
        }

        return await self._run_pipeline(to_install, req, old_kegs)

    async def upgrade(
        self, requested: list[str], old_kegs: dict[str, Path]
    ) -> InstallReport:
        """Upgrade installed formulae by re-pouring and swapping each keg.

        The requested targets are forced past is_satisfied, but deps keep normal
        skip-if-present semantics, so only new or missing deps are poured.

        Args:
            requested: Canonical names of the formulae to upgrade.
            old_kegs: Target name -> its current active keg path.

        Returns:
            The InstallReport (per-formula outcomes).
        """
        req = {self.catalog.resolve_alias(n) for n in requested}
        to_install = {
            n
            for n in self._closure(req, include_roots=True)
            if n in req or not self.catalog.is_satisfied(n)
        }

        return await self._run_pipeline(to_install, req, old_kegs)

    async def _run_pipeline(
        self,
        to_install: set[str],
        req: set[str],
        old_kegs: dict[str, Path] | None = None,
    ) -> InstallReport:
        """Fetch concurrently and run the pipeline in dependency order.

        Shared by install and upgrade; old_kegs is empty for install.

        Args:
            to_install: The resolved set of formulae to pour.
            req: The explicitly requested names (sets installed_on_request).
            old_kegs: For upgrades, target -> old keg to unlink and mark.

        Returns:
            The InstallReport.

        Raises:
            CellarError: If a Linux host has no dynamic linker for the prefix to use.
        """
        report = InstallReport()
        if not to_install:
            return report

        await self._set_up_runtime()  # First, as post-install steps run poured tools

        # Each build waits for its build deps, poured first; with building off/declined,
        # or the formula held, an unbottled formula is doomed, so nothing joins
        hold = self.cfg.hold
        builds: set[str] = set()

        if self.cfg.build_from_source:
            todo, builds = with_build_deps(to_install - hold, self.catalog)
            to_install = todo | (to_install & hold)

        self.progress.begin(len(to_install))

        runtime = {
            n: {d for d in self.catalog.runtime_deps(n) if d in to_install}
            for n in to_install
        }
        graph = {
            n: runtime[n] | {d for d in self.catalog.build_deps(n) if d in to_install}
            if n in builds
            else runtime[n]
            for n in to_install
        }

        # A build dep needing what it builds can't go first; brew installs build
        # deps itself, so drop the build edges rather than fail the run
        ts: TopologicalSorter = TopologicalSorter(graph)
        try:
            ts.prepare()

        except CycleError as exc:
            log.warning(event="build_dep_cycle", cycle=exc.args[1])
            graph = runtime
            ts = TopologicalSorter(graph)
            ts.prepare()

        formulae = {n: self.catalog.get_formula(n) for n in to_install}

        # Skip everything depending, directly or not, on an unbottled formula that
        # won't be built (held, or source builds off)
        dependents = {n: [m for m in graph if n in graph[m]] for n in graph}
        doomed = runtime_closure(
            (
                n
                for n, fr in formulae.items()
                if fr
                and not _bottle_ref(n, fr)
                and (n in hold or not self.cfg.build_from_source)
            ),
            dependents.__getitem__,
            str,
            include_roots=False,
        )

        # Start every download up front; installs gate on each one individually
        fetch: dict[str, asyncio.Task] = {
            n: asyncio.create_task(self._fetch(n, formulae[n]))
            for n in to_install - doomed
        }

        pending: dict[asyncio.Task, str] = {}

        try:
            while ts.is_active():
                for name in ts.get_ready():
                    task = asyncio.create_task(
                        self._install_one(
                            name,
                            formulae[name],
                            graph[name],
                            fetch,
                            req,
                            report,
                            old_kegs,
                        )
                    )
                    pending[task] = name

                if not pending:
                    break

                done, _ = await asyncio.wait(
                    set(pending), return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    name = pending.pop(task)

                    # An unexpected error degrades this formula to FAILED
                    try:
                        outcome = task.result()
                        if name in RUNTIME_FORMULAE:
                            await self._set_up_runtime()

                    except asyncio.CancelledError:
                        raise

                    except Exception as exc:
                        log.exception(
                            event="install_task_crashed",
                            formula=name,
                            error=str(exc),
                        )
                        report.add_note(name, f"unexpected error: {exc}")
                        outcome = Outcome.FAILED

                    report.outcomes[name] = outcome
                    self.progress.finish(name, outcome.value)
                    ts.done(name)

        finally:
            for t in fetch.values():
                t.cancel()

            # Cancel rather than drain: cancelling is what tears down an in-flight
            # `brew` subprocess; a native pour runs in a thread and finishes anyway
            for t in pending:
                t.cancel()

            await asyncio.gather(*fetch.values(), *pending, return_exceptions=True)

            self.progress.end()

        return report

    async def _set_up_runtime(self) -> None:
        """Set up the prefix's Linux runtime, continuing without if unwritable.

        Raises:
            CellarError: If the prefix has no dynamic linker to use.
        """
        try:
            await asyncio.to_thread(set_up_linux_runtime, self.cfg.prefix)

        except OSError as exc:  # The pours fail on it too, and fall back to brew
            log.warning(event="linux_runtime_failed", error=str(exc))

    def _closure(self, names: Iterable[str], *, include_roots: bool) -> set[str]:
        """The transitive runtime-dependency closure of `names`; see `runtime_closure`.

        Args:
            names: The formula names to walk from; aliases are resolved.
            include_roots: Whether `names` themselves are part of the result.

        Returns:
            The set of canonical names in the closure.
        """
        return runtime_closure(
            names,
            self.catalog.runtime_deps,
            self.catalog.resolve_alias,
            include_roots=include_roots,
        )

    def _runtime_dep_entries(self, name: str) -> list[RuntimeDependency]:
        """Receipt `runtime_dependencies` built from the installed closure.

        Args:
            name: The canonical formula name whose receipt entries to build.

        Returns:
            A list of `RuntimeDependency` entries for every transitive runtime
            dependency, sorted by name, with `declared_directly` set for
            direct deps.
        """
        direct = set(self.catalog.runtime_deps(name))
        entries: list[RuntimeDependency] = []
        for dep in sorted(self._closure([name], include_roots=False)):
            dfr = self.catalog.get_formula(dep)
            if dfr is None:
                continue

            pkg_version = str(PkgVersion(version=dfr.version, revision=dfr.revision))

            entries.append(
                RuntimeDependency(
                    full_name=dep,
                    version=dfr.version,
                    revision=dfr.revision,
                    bottle_rebuild=dfr.bottle_rebuild,
                    pkg_version=pkg_version,
                    declared_directly=dep in direct,
                )
            )

        return entries

    async def _fetch(
        self, name: str, fr: FormulaRowP | None
    ) -> tuple[Path | None, BottleTabInfo | None, str | None, str | None]:
        """Download bottle + manifest concurrently. Returns (bottle_path, tab).

        bottle_path is None if the formula has no bottle (forces brew fallback);
        tab is None if the manifest is unavailable (also forces brew fallback,
        since a faithful receipt needs it).

        Args:
            name: The name of the formula.
            fr: The formula row information.

        Returns:
            A tuple containing bottle path, tab, bottle error, and tab error information.
        """
        ref = _bottle_ref(name, fr)
        if fr is None or ref is None:
            return None, None, "no bottle in catalog", "no bottle in catalog"

        tab_error: str | None = None
        bottle_error: str | None = None

        async def _tab() -> BottleTabInfo | None:
            """Fetch the bottle tab information.

            Returns:
                The bottle tab information, or None if not available.
            """
            nonlocal tab_error
            try:
                async with self._tab_sem:
                    return await self.tab_fetcher(
                        name=name,
                        version=fr.version,
                        bottle_sha256=ref.sha256,
                        revision=fr.revision,
                        rebuild=fr.bottle_rebuild,
                    )

            except ManifestError as e:
                tab_error = str(e)
                return None

        async def _bottle() -> Path | None:
            """Fetch the bottle information.

            Returns:
                The bottle information, or None if not available.
            """
            nonlocal bottle_error
            try:
                return await self.downloader.fetch(
                    ref,
                    on_progress=functools.partial(
                        self.progress.update, name, "download"
                    ),
                )

            except DownloadError as e:
                bottle_error = str(e)
                return None

        bottle_path, tab = await asyncio.gather(_bottle(), _tab())

        return bottle_path, tab, bottle_error, tab_error

    async def _install_one(
        self,
        name: str,
        fr: FormulaRowP | None,
        deps: set[str],
        fetch: dict[str, asyncio.Task],
        requested: set[str],
        report: InstallReport,
        old_kegs: dict[str, Path] | None = None,
    ) -> Outcome:
        """Install a single formula.

        Args:
            name: The name of the formula.
            fr: The formula row information.
            deps: Its deps in this run: runtime, and build ones if it builds.
            fetch: The fetch tasks for the formula.
            requested: The set of requested formulae.
            report: The InstallReport.
            old_kegs: Optional paths of the old kegs to be removed.

        Returns:
            The outcome of the installation.
        """
        outcomes = report.outcomes
        old = (old_kegs or {}).get(name)

        # Skip if any dep failed outright
        failed_deps = [
            d
            for d in deps
            if outcomes.get(d) in (Outcome.FAILED, Outcome.SKIPPED_DEP_FAILED)
        ]

        if failed_deps:
            if (task := fetch.get(name)) is not None:  # Never started if doomed
                task.cancel()
            report.add_note(
                name, f"dependency failed: {', '.join(sorted(failed_deps))}"
            )

            return Outcome.SKIPPED_DEP_FAILED

        bottle_path, tab, bottle_error, tab_error = await fetch[name]

        # Nothing is bottled for this host, so only a source build can install it
        if fr is not None and _bottle_ref(name, fr) is None:
            return await self._build(
                name,
                f"no bottle for {_host_tag()}",
                report,
                upgrade=old is not None,
                prompted=True,
            )

        # No bottle file, no tab, or unknown formula -> brew owns this one
        if fr is None or bottle_path is None or tab is None:
            reason = (
                "unknown formula"
                if fr is None
                else f"bottle download failed: {bottle_error}"
                if bottle_path is None
                else f"manifest tab unavailable: {tab_error}"
            )

            # brew has no bottle of its own to pour for a repo bottle
            if fr is not None and fr.repo_bottle:
                return await self._build(name, reason, report, upgrade=old is not None)

            report.add_note(name, f"{reason} -> brew")

            return await self._brew_pour(name, upgrade=old is not None)

        on_request = name in requested
        if old is not None:
            prev = read_receipt(old)
            if prev is not None:
                on_request = bool(prev.get("installed_on_request", on_request))

        aliases = self.catalog.aliases_of(name)
        rt_deps = self._runtime_dep_entries(name)

        async with self._install_sem:
            self.progress.update(name, "install")
            pour = asyncio.ensure_future(
                asyncio.to_thread(
                    self._native_install,
                    name,
                    fr,
                    bottle_path,
                    tab,
                    on_request,
                    aliases,
                    rt_deps,
                    old,
                )
            )
            try:
                result = await asyncio.shield(pour)

            # The thread pours on regardless, so finishes the keg off before
            # stopping; a second Ctrl+C still interrupts this
            except asyncio.CancelledError:
                result = await pour
                if result.stage is None and fr.post_install:
                    await self._post_install(name, fr, result.dest, report)

                elif result.stage == "link":
                    await self.brew.link(name)

                raise

        if result.stage == "lock":
            # brew would contend on the same rack lock, so there is no fallback
            report.add_note(name, f"lock: {result.error}")

            return Outcome.FAILED

        if result.config_error is not None:
            report.add_note(name, f"config: {result.config_error}")

        if result.stage is None:
            if fr.post_install:
                await self._post_install(name, fr, result.dest, report)

            return Outcome.NATIVE_KEG_ONLY if fr.keg_only else Outcome.NATIVE

        if result.stage == "link":
            report.add_note(name, f"link stage: {result.error}")

            # Native install succeeded but linking didn't: try brew link, then
            # leave installed-but-unlinked (brew's own behaviour)
            if await self.brew.link(name):
                return Outcome.BREW_LINK

            return Outcome.INSTALLED_UNLINKED

        # An install-stage failure -> brew pours this formula
        reason = f"install stage: {result.error}"
        if fr.repo_bottle:
            return await self._build(name, reason, report, upgrade=old is not None)

        report.add_note(name, reason)

        return await self._brew_pour(name, upgrade=old is not None)

    async def _post_install(
        self, name: str, fr: FormulaRowP, keg: Path | None, report: InstallReport
    ) -> None:
        """Natively run a formula's post-install hook when every step is known.

        Best effort, same as brew: a step that fails is a note, not a failed install;
        anything the interpreter can't run falls back to `brew postinstall`.

        Args:
            name: The name of the formula.
            fr: The formula row information.
            keg: The keg just poured.
            report: The InstallReport notes go to.
        """
        steps = fr.post_install_steps
        if keg is None or not steps:
            await self.brew.post_install(name)
            return

        with tempfile.TemporaryDirectory(
            prefix=f"{name}-postinstall-", ignore_cleanup_errors=True
        ) as home:
            ctx = install_steps.formula_context(
                name, fr.version, keg, self.cfg.prefix, self.cfg.cellar, home=Path(home)
            )
            if reason := install_steps.formula_unsupported(steps, ctx):
                log.info(event="post_install_to_brew", formula=name, reason=reason)
                await self.brew.post_install(name)
                return

            try:
                await asyncio.to_thread(install_steps.run_steps, steps, ctx)

            except CellarError as exc:
                report.add_note(name, f"post_install: {exc}")

        for note in ctx.notes:
            report.add_note(name, note)

    async def _build(
        self,
        name: str,
        reason: str,
        report: InstallReport,
        *,
        upgrade: bool,
        prompted: bool = False,
    ) -> Outcome:
        """Build from source when `build_from_source` allows, else fail.

        Args:
            name: The name of the formula.
            reason: Why no bottle can be poured.
            report: The InstallReport the note goes to.
            upgrade: Whether this is an upgrade operation.
            prompted: Whether this operation was prompted up front, and so the note
                takes `build_hint`.

        Returns:
            BREW_BUILD, or FAILED when the build is off, held or fails.
        """
        if name in self.cfg.hold:
            report.add_note(
                name,
                f"{reason} - the bottle repo's is on its way: run this again later, "
                "or without --yes to build it now",
            )

            return Outcome.FAILED

        if not self.cfg.build_from_source:
            hint = (
                self.cfg.build_hint
                if prompted
                else f"to build from source: {BUILD_CMD} always"
            )
            report.add_note(name, f"{reason} - {hint}")

            return Outcome.FAILED

        report.add_note(
            name,
            f"{reason} -> building from source (log: ~/Library/Logs/Homebrew/{name}/)",
        )

        # Overlaps build slot; best effort, since the build fetches anything still missing
        self.progress.update(name, "download")
        if not await self.brew.fetch_source(name):
            log.warning(event="source_fetch_failed", formula=name)

        async with self._build_sem:
            self.progress.update(name, "build")
            ok = await self.brew.build(name, upgrade=upgrade)

        return Outcome.BREW_BUILD if ok else Outcome.FAILED

    async def _brew_pour(self, name: str, *, upgrade: bool) -> Outcome:
        """Brew fallback: `brew upgrade` for an upgrade target, else `brew install`.

        Args:
            name: The name of the formula.
            upgrade: Whether this is an upgrade operation.

        Returns:
            The outcome of the installation.
        """
        # brew's output is captured, so without a row this formula shows nothing
        self.progress.update(name, "brew")

        ok = await (self.brew.upgrade(name) if upgrade else self.brew.install(name))
        if not ok:
            return Outcome.FAILED

        return Outcome.BREW_UPGRADE if upgrade else Outcome.BREW_INSTALL

    def _native_install(
        self,
        name: str,
        fr: FormulaRowP,
        bottle_path: Path,
        tab: BottleTabInfo,
        on_request: bool,
        aliases: list[str],
        rt_deps: list[RuntimeDependency],
        old_keg: Path | None = None,
    ) -> _NativeResult:
        """Run the native install while holding the formula's rack lock.

        The lock excludes both peer brewery processes and `brew` itself, and is
        released before the caller's `brew` fallback runs.

        Args:
            name: The name of the formula.
            fr: The formula row information.
            bottle_path: The path to the bottle file.
            tab: The bottle tab information.
            on_request: Whether the installation was triggered by a user request.
            aliases: Known aliases for the formula, written into the receipt.
            rt_deps: Pre-built runtime dependency entries for the receipt.
            old_keg: Optional path of the old keg to be removed.

        Returns:
            The result of the installation, with `stage='lock'` if the rack is
            already locked by another process.
        """
        try:
            with formula_lock(name, prefix=self.cfg.prefix):
                return self._pour_bottle(
                    name,
                    fr,
                    bottle_path,
                    tab,
                    on_request,
                    aliases,
                    rt_deps,
                    old_keg,
                )

        except OperationInProgressError as exc:
            log.warning(event="rack_locked", formula=name, error=str(exc))

            return _NativeResult(stage="lock", error=str(exc))

        except OSError as exc:
            # The prefix itself is unusable (an unwritable lock directory or
            # staging root), so hand the formula to brew rather than crashing
            return _NativeResult(stage="install", error=str(exc))

    def _pour_bottle(
        self,
        name: str,
        fr: FormulaRowP,
        bottle_path: Path,
        tab: BottleTabInfo,
        on_request: bool,
        aliases: list[str],
        rt_deps: list[RuntimeDependency],
        old_keg: Path | None = None,
    ) -> _NativeResult:
        """Pour a bottle: extract, relocate, install to the Cellar, and link it.

        Args:
            name: The name of the formula.
            fr: The formula row information.
            bottle_path: The path to the bottle file.
            tab: The bottle tab information.
            on_request: Whether the installation was triggered by a user request.
            aliases: Known aliases for the formula, written into the receipt.
            rt_deps: Pre-built runtime dependency entries for the receipt.
            old_keg: Optional path of the old keg to be removed.

        Returns:
            The result of the installation.
        """
        pkg_version = str(PkgVersion(version=fr.version, revision=fr.revision))
        staging_root = self.cfg.staging()
        staging_root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=staging_root))

        dest: Path | None = None
        try:
            # Relocation runs inside extraction: text members are substituted
            # before they are written and symlink targets are resolved before
            # links are created
            sink = StreamRelocator(
                prefix=self.cfg.prefix,
                cellar=self.cfg.cellar,
                repository=self.cfg.repository,
                skip_relocation=(fr.bottle_cellar == ":any_skip_relocation"),
                extra_tokens=formula_tokens(
                    self.cfg.prefix,
                    name=name,
                    runtime_deps=rt_deps,
                    built_on=tab.built_on,
                ),
                text_files=tab.changed_files,
            )
            keg = extract_bottle(bottle_path, staging, sink=sink)
            sink.finish(keg)

            dest = install_to_cellar(
                keg, prefix=self.cfg.prefix, name=name, version=pkg_version
            )
            write_receipt(
                dest, self._build_receipt(name, fr, tab, on_request, aliases, rt_deps)
            )

        except (ExtractionError, RelocationError, CellarError, OSError) as exc:
            if dest is not None:
                self._cleanup_partial(dest, name)

            return _NativeResult(stage="install", error=str(exc))

        finally:
            shutil.rmtree(staging, ignore_errors=True)

        result = _NativeResult(stage=None, dest=dest)
        if old_keg is not None and old_keg != dest:
            try:
                mark_replaced(old_keg, by=fr.version)

            except OSError as exc:
                log.warning(event="mark_replaced_failed", formula=name, error=str(exc))

        try:
            if old_keg is not None and old_keg != dest:
                unlink_keg(old_keg, prefix=self.cfg.prefix, name=name)

            link_keg(dest, prefix=self.cfg.prefix, name=name, keg_only=fr.keg_only)

        # A contended structure lock is a link failure, not an install failure
        except (LinkError, OperationInProgressError, OSError) as exc:
            result = _NativeResult(stage="link", dest=dest, error=str(exc))

        # After linking, so the keg's own `etc` links land first and the copy
        # arbitrates on top, even if that linking failed (as in `brew`)
        try:
            install_etc_var(dest, prefix=self.cfg.prefix)

        except OSError as exc:
            log.warning(event="etc_var_failed", formula=name, error=str(exc))
            result.config_error = str(exc)

        return result

    def _cleanup_partial(self, dest: Path, name: str) -> None:
        """Remove a keg left in the Cellar by a receipt-stage failure, so brew can re-try.

        Args:
            dest: The destination path of the keg.
            name: The name of the formula.
        """
        if dest.exists():
            rmtree(dest)

        # Resolves relative to actual Cellar location
        opt: Path = dest.parents[2] / "opt" / name

        # Only remove opt if it dangles
        if opt.is_symlink() and not opt.exists():
            opt.unlink()

    def _build_receipt(
        self,
        name: str,
        fr: FormulaRowP,
        tab: BottleTabInfo,
        on_request: bool,
        aliases: list[str],
        rt_deps: list[RuntimeDependency],
    ) -> dict:
        """Build a receipt for the installed formula.

        Args:
            name: The name of the formula.
            fr: The formula row information.
            tab: The bottle tab information.
            on_request: Whether the installation was triggered by a user request.
            aliases: Known aliases for the formula.
            rt_deps: Pre-built runtime dependency entries.

        Returns:
            A dictionary representing the receipt.
        """
        return build_receipt(
            homebrew_version=tab.homebrew_version,
            changed_files=tab.changed_files,
            source_modified_time=tab.source_modified_time,
            compiler=tab.compiler,
            runtime_dependencies=rt_deps,
            built_on=tab.built_on,
            installed_on_request=on_request,
            time=int(time.time()),
            source=Source(
                stable_version=fr.version,
                api_path=self.cfg.api_path,
                version_scheme=fr.version_scheme,
                tap=fr.tap or "homebrew/core",
            ),
            aliases=aliases,
        )
