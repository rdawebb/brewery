"""Unit tests for the install orchestrator."""

from __future__ import annotations

import asyncio
import dataclasses
import threading
from pathlib import Path

import pytest
from _locks import held_rack
from _mocks import _NullSink, _RecordingProgress

import brewery.providers.orchestrator as orch_mod
from brewery.core.errors import CellarError, DownloadError, LinkError, ManifestError
from brewery.providers.downloader import BottleRef
from brewery.providers.linker import link_keg
from brewery.providers.manifest import BottleTabInfo
from brewery.providers.orchestrator import (
    InstallConfig,
    InstallReport,
    Orchestrator,
    Outcome,
    _NativeResult,
)

pytestmark = pytest.mark.asyncio

CFG = InstallConfig(prefix=Path("/opt/hb"), repository=Path("/opt/hb"), api_path="/api")


@pytest.fixture(autouse=True)
def runtime_setups(monkeypatch) -> list[Path]:
    """Keep the Linux runtime set-up off `CFG`'s prefix, recording each call.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        The prefixes it was called with.
    """
    calls: list[Path] = []
    monkeypatch.setattr(orch_mod, "set_up_linux_runtime", calls.append)

    return calls


def _tab(name: str = "x") -> BottleTabInfo:
    """Create a mock BottleTabInfo for testing.

    Args:
        name: The name of the formula (unused).

    Returns:
        The bottle tab information.
    """
    return BottleTabInfo(
        homebrew_version="5.1",
        changed_files=[],
        source_modified_time=1,
        compiler="clang",
        runtime_dependencies=[],
        built_on={"os": "Macintosh"},
        path_exec_files=[],
        installed_size=None,
    )


class MockFormula:
    """Mock formula class for testing."""

    def __init__(
        self, name, keg_only=False, post_install=False, has_bottle=True
    ) -> None:
        """Initialises a mock formula.

        Args:
            name: The name of the formula.
            keg_only: Whether the formula is keg-only.
            post_install: Whether the formula has post-install steps.
            has_bottle: Whether the formula has a bottle.
        """
        self.name = name
        self.tap: str | None = "homebrew/core"
        self.version = "1.0"
        self.revision = 0
        self.version_scheme = 0
        self.keg_only = keg_only
        self.post_install = post_install
        self.post_install_steps: list | None = None
        self.bottle_url = f"https://ghcr.io/{name}" if has_bottle else ""
        self.bottle_sha256 = f"sha_{name}" if has_bottle else ""
        self.bottle_cellar: str | None = ":any"
        self.bottle_rebuild = 0
        self.repo_bottle = False


class MockCatalogPort:
    """Mock of Orchestrator's CatalogPort for testing."""

    def __init__(
        self, formulae, deps, satisfied=(), aliases=None, build_deps=None
    ) -> None:
        """Initialises a mock CatalogPort.

        Args:
            formulae: The formulae to include in the catalog.
            deps: The dependencies for each formula.
            satisfied: The formulae that are already satisfied.
            aliases: The aliases for each formula.
            build_deps: The build dependencies for each formula.
        """
        self._f = formulae
        self._deps = deps
        self._build = build_deps or {}
        self._sat = set(satisfied)
        self._al = aliases or {}

    def get_formula(self, name: str) -> MockFormula | None:
        """Gets a formula by name.

        Args:
            name: The name of the formula.

        Returns:
            The mock formula.
        """
        return self._f.get(name)

    def resolve_alias(self, name: str) -> str:
        """Resolves an alias to a formula name.

        Args:
            name: The name of the formula.

        Returns:
            The resolved formula name.
        """
        return name

    def runtime_deps(self, name: str) -> list[str]:
        """Gets the runtime dependencies for a formula.

        Args:
            name: The name of the formula.

        Returns:
            The runtime dependencies for the formula.
        """
        return list(self._deps.get(name, []))

    def build_deps(self, name: str) -> list[str]:
        """Gets the build dependencies for a formula.

        Args:
            name: The name of the formula.

        Returns:
            The build dependencies for the formula.
        """
        return list(self._build.get(name, []))

    def aliases_of(self, name: str) -> list[str]:
        """Gets the aliases for a formula.

        Args:
            name: The name of the formula.

        Returns:
            The aliases for the formula.
        """
        return self._al.get(name, [])

    def is_satisfied(self, name: str) -> bool:
        """Checks if a formula is satisfied.

        Args:
            name: The name of the formula.

        Returns:
            True if the formula is satisfied, False otherwise.
        """
        return name in self._sat


class MockDownloader:
    """Mock downloader class for testing."""

    def __init__(self, delays=None) -> None:
        """Initialises the mock downloader.

        Args:
            delays: A dictionary mapping formula names to download delays.
        """
        self.delays = delays or {}
        self.done_order = []

    async def fetch(self, ref: BottleRef, *, on_progress=None) -> Path:
        """Fetches a bottle file.

        Args:
            ref: The bottle reference.
            on_progress: Optional (downloaded, total) progress callback.

        Returns:
            The path to the downloaded bottle file.
        """
        await asyncio.sleep(self.delays.get(ref.name, 0))
        self.done_order.append(ref.name)
        if on_progress is not None:
            on_progress(1, 1)

        return Path(f"/Mock/{ref.name}.tar.gz")


class FailingDownloader:
    """Mock downloader class that always fails."""

    async def fetch(self, ref: BottleRef, *, on_progress=None) -> Path:
        """Fetch function that always fails.

        Args:
            ref: The bottle reference.
            on_progress: Optional (downloaded, total) progress callback (unused).

        Raises:
            DownloadError: Mocked download error.
        """
        raise DownloadError("boom", name=ref.name, url=ref.url)


class MockTab:
    """Mock tab class for testing."""

    def __init__(self, fail=()) -> None:
        """Initialises the mock tab.

        Args:
            fail: A list of formula names that should fail.
        """
        self.fail = set(fail)

    async def __call__(
        self, *, name, version, bottle_sha256, revision, rebuild
    ) -> BottleTabInfo:
        """Calls the mock tab.

        Args:
            name: The name of the formula.
            version: The version of the formula.
            bottle_sha256: The SHA256 checksum of the bottle.
            revision: The revision of the formula.
            rebuild: The rebuild number of the bottle.

        Returns:
            The tab for the formula.

        Raises:
            ManifestError: The formula is one that should fail.
        """
        if name in self.fail:
            raise ManifestError("no tab")

        return _tab(name)


class MockBrew:
    """Mock brew class for testing."""

    def __init__(
        self,
        install_ok=True,
        link_ok=True,
        build_ok=True,
        build_gate=None,
        fetch_ok=True,
    ) -> None:
        """Initialises the mock brew.

        Args:
            install_ok: Whether the install should succeed.
            link_ok: Whether the link should succeed.
            build_ok: Whether a source build should succeed.
            build_gate: An asyncio.Event a build waits on before finishing.
            fetch_ok: Whether a source fetch should succeed.
        """
        self.fetch_ok = fetch_ok
        self.install_ok = install_ok
        self.link_ok = link_ok
        self.build_ok = build_ok
        self.build_gate = build_gate
        self.calls = []

    async def install(self, name) -> bool:
        """Installs a formula.

        Args:
            name: The name of the formula.

        Returns:
            True if the installation succeeded, False otherwise.
        """
        self.calls.append(("install", name))
        return self.install_ok

    async def upgrade(self, name) -> bool:
        """Upgrades a formula.

        Args:
            name: The name of the formula.

        Returns:
            True if the upgrade succeeded, False otherwise.
        """
        self.calls.append(("upgrade", name))
        return self.install_ok

    async def link(self, name) -> bool:
        """Links a formula.

        Args:
            name: The name of the formula.

        Returns:
            True if the linking succeeded, False otherwise.
        """
        self.calls.append(("link", name))
        return self.link_ok

    async def post_install(self, name) -> bool:
        """Mock post-installation that always succeeds.

        Args:
            name: The name of the formula.

        Returns:
            A boolean indicating success.
        """
        self.calls.append(("postinstall", name))
        return True

    async def fetch_source(self, name) -> bool:
        """Fetches a formula's sources.

        Args:
            name: The name of the formula.

        Returns:
            True if the fetch succeeded, False otherwise.
        """
        self.calls.append(("fetch", name))
        return self.fetch_ok

    async def build(self, name, *, upgrade) -> bool:
        """Builds a formula from source, after `build_gate` if one is set.

        Args:
            name: The name of the formula.
            upgrade: Whether it replaces an installed version.

        Returns:
            True if the build succeeded, False otherwise.
        """
        self.calls.append(("build", name, upgrade))
        if self.build_gate is not None:
            await self.build_gate.wait()

        return self.build_ok


def _make(cat, dl, tabf, brew, native=None, order=None, cfg=CFG, **kw) -> Orchestrator:
    """Create an orchestrator with mocks and optional native install tracking.

    Args:
        cat: The formula catalog.
        dl: The downloader.
        tabf: The tab fetcher.
        brew: The brew manager.
        native: Optional native install tracking.
        order: Optional list to track installation order.
        cfg: The install config.
        **kw: The rest of the Orchestrator's keywords.

    Returns:
        An instance of the orchestrator.
    """
    o = Orchestrator(
        catalog=cat, downloader=dl, tab_fetcher=tabf, brew=brew, config=cfg, **kw
    )
    if native is not None:

        def mock_native(
            name, fr, bottle_path, tab, on_request, aliases, rt_deps, old_keg
        ) -> _NativeResult:
            """Mock native installation function.

            Args:
                name: The name of the formula.
                fr: The formula reference.
                bottle_path: The path to the bottle.
                tab: The tab for the formula.
                on_request: Whether the user asked for the formula.
                aliases: Aliases for the formula.
                rt_deps: Runtime dependencies for the formula.
                old_keg: Optional path of the old keg to be removed.

            Returns:
                The result of the native installation.
            """
            if order is not None:
                order.append(name)

            return native.get(
                name, _NativeResult(stage=None, dest=Path(f"/opt/hb/Cellar/{name}/1.0"))
            )

        o._native_install = mock_native  # ty: ignore[invalid-assignment]

    return o


def _graph(deps) -> dict[str, MockFormula]:
    """Create a graph of formula dependencies.

    Args:
        deps: A dictionary mapping formula names to their dependencies.

    Returns:
        A dictionary mapping formula names to their mock formula objects.
    """
    return {n: MockFormula(n) for n in deps}


class TestSchedulingOrdering:
    """Tests for scheduling and ordering of installations."""

    async def test_installs_in_dependency_order(self) -> None:
        """Tests that installations occur in the order dictated by their dependencies."""
        deps = {"app": ["libA", "libB"], "libA": ["libC"], "libB": [], "libC": []}
        cat = MockCatalogPort(_graph(deps), deps)
        order = []
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(), native={}, order=order)
        report = await o.install(["app"])
        assert all(v is Outcome.NATIVE for v in report.outcomes.values())
        assert order.index("libC") < order.index("libA") < order.index("app")
        assert order.index("libB") < order.index("app")

    async def test_leaf_dep_installs_while_large_keg_downloads(self) -> None:
        """Tests that leaf dependencies are installed while large keg downloads are in progress."""
        deps = {"big": ["small"], "small": []}
        cat = MockCatalogPort(_graph(deps), deps)
        dl = MockDownloader(delays={"big": 0.2, "small": 0.0})
        order = []
        o = _make(cat, dl, MockTab(), MockBrew(), native={}, order=order)
        await o.install(["big"])

        # Small downloads + installs before big's download finishes
        assert order == ["small", "big"]
        assert dl.done_order == ["small", "big"]

    async def test_satisfied_deps_are_dropped(self) -> None:
        """Tests that satisfied dependencies are dropped from the installation plan."""
        deps = {"app": ["dep"], "dep": []}
        cat = MockCatalogPort(_graph(deps), deps, satisfied={"dep"})
        order = []
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(), native={}, order=order)
        report = await o.install(["app"])
        assert "dep" not in report.outcomes
        assert order == ["app"]

    async def test_old_kegs_upgrade_in_the_install_run(self) -> None:
        """Tests that installed formulae handed in as old kegs are re-poured in order.

        dep is outdated under app, and user is dep's dependent: both are satisfied,
        so only the old kegs bring them into the run.
        """
        deps = {"app": ["dep"], "dep": [], "user": ["dep"]}
        cat = MockCatalogPort(_graph(deps), deps, satisfied={"dep", "user"})
        order = []
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(), native={}, order=order)
        old = {"dep": Path("/hb/Cellar/dep/1.0"), "user": Path("/hb/Cellar/user/1.0")}
        report = await o.install(["app"], old)

        assert set(report.outcomes) == {"app", "dep", "user"}
        assert order.index("dep") < order.index("app")
        assert order.index("dep") < order.index("user")

    async def test_nothing_to_do_when_all_satisfied(self) -> None:
        """Tests that nothing is done when all dependencies are satisfied."""
        deps = {"x": []}
        cat = MockCatalogPort(_graph(deps), deps, satisfied={"x"})
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(), native={})
        report = await o.install(["x"])
        assert report.outcomes == {}


class TestFallbackPaths:
    """Tests for fallback paths when installation fails."""

    async def test_download_failure_falls_back_to_brew_install(self) -> None:
        """Tests that download failures fall back to brew install."""
        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        brew = MockBrew()
        o = _make(cat, FailingDownloader(), MockTab(), brew, native={})
        report = await o.install(["x"])
        assert report.outcomes["x"] is Outcome.BREW_INSTALL
        assert ("install", "x") in brew.calls

    async def test_missing_tab_falls_back_to_brew_install(self) -> None:
        """Tests that missing tabs fall back to brew install."""
        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        brew = MockBrew()
        o = _make(cat, MockDownloader(), MockTab(fail={"x"}), brew, native={})
        report = await o.install(["x"])
        assert report.outcomes["x"] is Outcome.BREW_INSTALL

    async def test_install_stage_failure_falls_back_to_brew_install(self) -> None:
        """Tests that install stage failures fall back to brew install."""
        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        brew = MockBrew()
        o = _make(
            cat,
            MockDownloader(),
            MockTab(),
            brew,
            native={"x": _NativeResult(stage="install", error="extract boom")},
        )
        report = await o.install(["x"])
        assert report.outcomes["x"] is Outcome.BREW_INSTALL
        assert ("install", "x") in brew.calls

    async def test_link_failure_falls_back_to_brew_link(self) -> None:
        """Tests that link failures fall back to brew link."""
        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        brew = MockBrew(link_ok=True)
        o = _make(
            cat,
            MockDownloader(),
            MockTab(),
            brew,
            native={
                "x": _NativeResult(stage="link", dest=Path("/d"), error="conflict")
            },
        )
        report = await o.install(["x"])
        assert report.outcomes["x"] is Outcome.BREW_LINK
        assert ("link", "x") in brew.calls

    async def test_link_failure_then_brew_link_fails_leaves_unlinked(self) -> None:
        """Tests that link failures followed by brew link failures leave the formula unlinked."""
        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        brew = MockBrew(link_ok=False)
        o = _make(
            cat,
            MockDownloader(),
            MockTab(),
            brew,
            native={"x": _NativeResult(stage="link", dest=Path("/d"))},
        )
        report = await o.install(["x"])
        assert report.outcomes["x"] is Outcome.INSTALLED_UNLINKED

    async def test_brew_install_failure_marks_failed(self) -> None:
        """Tests that brew install failures are marked as failed."""
        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        brew = MockBrew(install_ok=False)
        o = _make(cat, FailingDownloader(), MockTab(), brew, native={})
        report = await o.install(["x"])
        assert report.outcomes["x"] is Outcome.FAILED
        assert "x" in report.failed

    async def test_unbottled_formula_fails_without_calling_brew(self) -> None:
        """Tests that a formula with no bottle here fails instead of reaching brew.

        brew would answer a missing bottle with a source build: hours of work
        behind captured output, indistinguishable from a hang. The pipeline
        stops at the catalog and says what to run instead.
        """
        cat = MockCatalogPort({"x": MockFormula("x", has_bottle=False)}, {"x": []})
        brew = MockBrew()
        o = _make(cat, MockDownloader(), MockTab(), brew, native={})
        report = await o.install(["x"])

        assert report.outcomes["x"] is Outcome.FAILED
        assert brew.calls == []
        assert "no bottle for" in report.errors["x"]
        assert "intel.build_from_source prompt/always" in report.errors["x"]

    async def test_unbottled_note_takes_the_configured_hint(self) -> None:
        """Tests that an unbottled formula's note ends with the config's build hint."""
        cat = MockCatalogPort({"x": MockFormula("x", has_bottle=False)}, {"x": []})
        cfg = dataclasses.replace(CFG, build_hint="build declined")
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(), native={}, cfg=cfg)
        report = await o.install(["x"])

        assert report.outcomes["x"] is Outcome.FAILED
        assert report.errors["x"].endswith(" - build declined")

    async def test_unbottled_dependency_skips_its_dependent(self) -> None:
        """Tests that an unbottled dependency stops its dependents, undownloaded."""
        deps = {"top": ["app"], "app": ["nobottle"], "nobottle": []}
        cat = MockCatalogPort(
            {
                "top": MockFormula("top"),
                "app": MockFormula("app"),
                "nobottle": MockFormula("nobottle", has_bottle=False),
            },
            deps,
        )
        dl = MockDownloader()
        o = _make(cat, dl, MockTab(), MockBrew(), native={})
        report = await o.install(["top"])

        assert report.outcomes["nobottle"] is Outcome.FAILED
        assert report.outcomes["app"] is Outcome.SKIPPED_DEP_FAILED
        assert report.outcomes["top"] is Outcome.SKIPPED_DEP_FAILED
        assert dl.done_order == []  # Doomed dependents never download

    async def test_unbottled_upgrade_target_fails_without_brew_upgrade(self) -> None:
        """Tests that the upgrade path does not hand an unbottled target to brew."""
        cat = MockCatalogPort(
            {"wget": MockFormula("wget", has_bottle=False)},
            {"wget": []},
            satisfied={"wget"},
        )
        brew = MockBrew()
        o = _make(cat, MockDownloader(), MockTab(), brew, native={})
        report = await o.upgrade(["wget"], {"wget": Path("/hb/Cellar/wget/1.0")})

        assert report.outcomes["wget"] is Outcome.FAILED
        assert ("upgrade", "wget") not in brew.calls

    async def test_dependent_skipped_when_dependency_fails(self) -> None:
        """Tests that dependent formulas are skipped when a dependency fails."""
        deps = {"app": ["badlib"], "badlib": []}
        cat = MockCatalogPort(_graph(deps), deps)
        brew = MockBrew(install_ok=False)  # badlib's brew fallback also fails
        o = _make(
            cat,
            MockDownloader(),
            MockTab(),
            brew,
            native={"badlib": _NativeResult(stage="install", error="boom")},
        )
        report = await o.install(["app"])
        assert report.outcomes["badlib"] is Outcome.FAILED
        assert report.outcomes["app"] is Outcome.SKIPPED_DEP_FAILED


BUILD_CFG = InstallConfig(
    prefix=Path("/opt/hb"),
    repository=Path("/opt/hb"),
    api_path="/api",
    build_from_source=True,
)


def _repo_formula(name: str) -> MockFormula:
    """A formula whose bottle is the bottle repo's.

    Args:
        name: The name of the formula.

    Returns:
        The formula.
    """
    fr = MockFormula(name)
    fr.repo_bottle = True

    return fr


class TestBuildFromSource:
    """Tests for the source-build rung, after every bottle rung."""

    @pytest.mark.parametrize(("ok", "want"), [(True, "BREW_BUILD"), (False, "FAILED")])
    async def test_unbottled_formula_is_built(self, ok, want) -> None:
        """Test that the build runs when allowed, and its note names brew's log."""
        cat = MockCatalogPort({"x": MockFormula("x", has_bottle=False)}, {"x": []})
        brew = MockBrew(build_ok=ok)
        progress = _RecordingProgress()
        o = _make(
            cat, MockDownloader(), MockTab(), brew, {}, cfg=BUILD_CFG, progress=progress
        )
        report = await o.install(["x"])

        assert report.outcomes["x"] is Outcome[want]
        assert brew.calls == [("fetch", "x"), ("build", "x", False)]
        assert ("update", "x", "build") in progress.events
        assert "~/Library/Logs/Homebrew/x/" in report.notes["x"][0]

    async def test_upgrade_target_is_built_as_an_upgrade(self) -> None:
        """Test that an upgrade builds with `brew upgrade`, not `brew install`."""
        cat = MockCatalogPort(
            {"wget": MockFormula("wget", has_bottle=False)},
            {"wget": []},
            satisfied={"wget"},
        )
        brew = MockBrew()
        o = _make(cat, MockDownloader(), MockTab(), brew, {}, cfg=BUILD_CFG)
        report = await o.upgrade(["wget"], {"wget": Path("/hb/Cellar/wget/1.0")})

        assert report.outcomes["wget"] is Outcome.BREW_BUILD
        assert brew.calls == [("fetch", "wget"), ("build", "wget", True)]

    @pytest.mark.parametrize(
        ("dl", "native"),
        [
            (FailingDownloader(), {}),
            (MockDownloader(), {"x": _NativeResult(stage="install", error="bad")}),
        ],
        ids=["download", "install_stage"],
    )
    @pytest.mark.parametrize("build", [False, True])
    async def test_failed_repo_bottle_never_reaches_plain_brew(
        self, dl, native, build
    ) -> None:
        """Test that a repo bottle that won't pour builds or fails, per the setting.

        brew has no bottle of its own for it, so `brew install` would build it
        unasked.
        """
        cat = MockCatalogPort({"x": _repo_formula("x")}, {"x": []})
        brew = MockBrew()
        o = _make(cat, dl, MockTab(), brew, native, cfg=BUILD_CFG if build else CFG)
        report = await o.install(["x"])

        if build:
            assert report.outcomes["x"] is Outcome.BREW_BUILD
            assert brew.calls == [("fetch", "x"), ("build", "x", False)]

        else:
            assert report.outcomes["x"] is Outcome.FAILED
            assert brew.calls == []
            assert "intel.build_from_source always" in report.errors["x"]

    async def test_a_build_does_not_hold_up_a_pour(self) -> None:
        """Test that a build in flight leaves the only install slot to a pour.

        The build finishes only once the pour has: if it held `_install_sem`,
        the pour could never start.
        """
        cat = MockCatalogPort(
            {
                "slow": MockFormula("slow", has_bottle=False),
                "fast": MockFormula("fast"),
            },
            {"slow": [], "fast": []},
        )
        poured = asyncio.Event()

        class Progress(_RecordingProgress):
            """Opens the build's gate when the pour finishes."""

            def finish(self, name, outcome) -> None:
                """Record the finish, and release the build after the pour.

                Args:
                    name: The formula name.
                    outcome: The outcome value.
                """
                super().finish(name, outcome)
                if name == "fast":
                    poured.set()

        brew = MockBrew(build_gate=poured)
        o = _make(
            cat,
            MockDownloader(),
            MockTab(),
            brew,
            {},
            cfg=BUILD_CFG,
            install_concurrency=1,
            progress=Progress(),
        )
        report = await asyncio.wait_for(o.install(["slow", "fast"]), timeout=5)

        assert report.outcomes == {"fast": Outcome.NATIVE, "slow": Outcome.BREW_BUILD}


def _build_cat(*unbottled: str, bottled=("x", "cmake", "zlib")) -> MockCatalogPort:
    """A catalog where x needs cmake to build, and cmake needs zlib at runtime.

    Args:
        *unbottled: The formulae with no bottle.
        bottled: The formulae, bottled unless named in `unbottled`.

    Returns:
        The catalog.
    """
    names = {*bottled, *unbottled}
    return MockCatalogPort(
        {n: MockFormula(n, has_bottle=n not in unbottled) for n in names},
        {"cmake": ["zlib"]},
        build_deps={n: ["cmake"] for n in ("x", "y")},
    )


class TestBuildDeps:
    """Tests for pouring a source build's build deps before it builds."""

    async def test_build_deps_pour_before_the_build(self) -> None:
        """Test that cmake, and zlib it needs, are poured before x starts building."""
        progress = _RecordingProgress()
        o = _make(
            _build_cat("x"),
            MockDownloader(),
            MockTab(),
            MockBrew(),
            {},
            cfg=BUILD_CFG,
            progress=progress,
        )
        report = await o.install(["x"])

        assert report.outcomes == {
            "zlib": Outcome.NATIVE,
            "cmake": Outcome.NATIVE,
            "x": Outcome.BREW_BUILD,
        }
        ev = progress.events
        assert ev.index(("update", "x", "build")) > max(
            i for i, e in enumerate(ev) if e[0] == "finish" and e[1] == "cmake"
        )

    @pytest.mark.parametrize(
        ("cfg", "unbottled"),
        [(CFG, ("x",)), (BUILD_CFG, ())],
        ids=["declined", "pours"],
    )
    async def test_no_build_adds_no_build_deps(self, cfg, unbottled) -> None:
        """Test that a declined build, or a formula that pours, adds nothing."""
        o = _make(
            _build_cat(*unbottled), MockDownloader(), MockTab(), MockBrew(), {}, cfg=cfg
        )
        report = await o.install(["x"])

        assert set(report.outcomes) == {"x"}

    async def test_a_shared_build_dep_is_poured_once(self) -> None:
        """Test that two builds needing cmake pour it once, then both build."""
        order: list[str] = []
        brew = MockBrew()
        o = _make(
            _build_cat("x", "y"),
            MockDownloader(),
            MockTab(),
            brew,
            {},
            order,
            cfg=BUILD_CFG,
        )
        report = await o.install(["x", "y"])

        assert sorted(order) == ["cmake", "zlib"]
        assert sorted(c[1] for c in brew.calls if c[0] == "build") == ["x", "y"]
        assert report.outcomes["y"] is Outcome.BREW_BUILD

    async def test_an_unbottled_build_dep_builds_first(self) -> None:
        """Test that a build dep with no bottle is built itself, before x."""
        brew = MockBrew()
        o = _make(
            _build_cat("x", "cmake"),
            MockDownloader(),
            MockTab(),
            brew,
            {},
            cfg=BUILD_CFG,
        )
        report = await o.install(["x"])

        assert brew.calls == [
            ("fetch", "cmake"),
            ("build", "cmake", False),
            ("fetch", "x"),
            ("build", "x", False),
        ]
        assert report.outcomes["x"] is Outcome.BREW_BUILD

    async def test_a_failed_build_dep_skips_the_build(self) -> None:
        """Test that x isn't built once cmake has failed."""
        brew = MockBrew(build_ok=False)
        o = _make(
            _build_cat("x", "cmake"),
            MockDownloader(),
            MockTab(),
            brew,
            {},
            cfg=BUILD_CFG,
        )
        report = await o.install(["x"])

        assert brew.calls == [("fetch", "cmake"), ("build", "cmake", False)]
        assert report.outcomes["x"] is Outcome.SKIPPED_DEP_FAILED
        assert report.errors["x"] == "dependency failed: cmake"

    async def test_a_held_build_waits_for_the_repo(self) -> None:
        """Test that a held formula neither builds nor pulls its build deps in.

        What needs it is skipped, and its note says to come back later.
        """
        names = ("x", "cmake", "zlib", "app")
        cat = MockCatalogPort(
            {n: MockFormula(n, has_bottle=n != "x") for n in names},
            {"cmake": ["zlib"], "app": ["x"]},
            build_deps={"x": ["cmake"]},
        )
        brew = MockBrew()
        cfg = dataclasses.replace(BUILD_CFG, hold=frozenset({"x"}))
        o = _make(cat, MockDownloader(), MockTab(), brew, {}, cfg=cfg)
        report = await o.install(["app"])

        assert brew.calls == []
        assert report.outcomes == {
            "x": Outcome.FAILED,
            "app": Outcome.SKIPPED_DEP_FAILED,
        }
        assert "bottle repo's is on its way" in report.errors["x"]

    async def test_a_build_dep_cycle_falls_back_to_runtime_order(self) -> None:
        """Test that a build dep needing x at runtime drops the build edge, not the run."""
        cat = MockCatalogPort(
            {
                "x": MockFormula("x", has_bottle=False),
                "cmake": MockFormula("cmake", has_bottle=True),
            },
            {"cmake": ["x"]},
            build_deps={"x": ["cmake"]},
        )
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(), {}, cfg=BUILD_CFG)
        report = await o.install(["x"])

        assert report.outcomes == {"x": Outcome.BREW_BUILD, "cmake": Outcome.NATIVE}


class TestSourceFetch:
    """Tests for fetching a build's sources before it takes the build slot."""

    @pytest.mark.parametrize("ok", [True, False])
    async def test_sources_are_fetched_before_the_build(self, ok) -> None:
        """Test that the fetch comes first, on the download stage, and a failed one still builds."""
        cat = MockCatalogPort({"x": MockFormula("x", has_bottle=False)}, {"x": []})
        brew = MockBrew(fetch_ok=ok)
        progress = _RecordingProgress()
        o = _make(
            cat, MockDownloader(), MockTab(), brew, {}, cfg=BUILD_CFG, progress=progress
        )
        report = await o.install(["x"])

        assert brew.calls == [("fetch", "x"), ("build", "x", False)]
        assert progress.events.index(
            ("update", "x", "download")
        ) < progress.events.index(("update", "x", "build"))
        assert report.outcomes["x"] is Outcome.BREW_BUILD

    async def test_a_fetch_overlaps_the_build_holding_the_slot(self) -> None:
        """Test that y's sources are fetched while x's build holds the slot.

        x's build, in the slot, finishes only once y's fetch has started, so the
        run completing at all shows the overlap.
        """
        cat = MockCatalogPort(
            {n: MockFormula(n, has_bottle=False) for n in ("x", "y")},
            {"x": [], "y": []},
        )
        fetching = asyncio.Event()

        class Brew(MockBrew):
            """Releases the build once a second fetch has started."""

            async def fetch_source(self, name) -> bool:
                """Record the fetch, and open the gate on the second.

                Args:
                    name: The name of the formula.

                Returns:
                    True.
                """
                if sum(c[0] == "fetch" for c in self.calls) == 1:
                    fetching.set()

                return await super().fetch_source(name)

        brew = Brew(build_gate=fetching)
        o = _make(cat, MockDownloader(), MockTab(), brew, {}, cfg=BUILD_CFG)
        report = await asyncio.wait_for(o.install(["x", "y"]), timeout=5)

        assert [c[0] for c in brew.calls] == ["fetch", "build", "fetch", "build"]
        assert set(report.outcomes.values()) == {Outcome.BREW_BUILD}


class TestReport:
    """Tests for what the worker is handed and what the report records."""

    async def test_aliases_resolved_on_loop_thread_not_worker(self) -> None:
        """Tests that aliases are resolved on the loop thread, not the worker thread."""
        import threading

        cat = MockCatalogPort(
            {"x": MockFormula("x")}, {"x": []}, aliases={"x": ["x-alias"]}
        )
        main_ident = threading.get_ident()
        seen: dict = {}

        orig = cat.aliases_of

        def recording(n: str) -> list[str]:
            """Records the thread identity and calls the original aliases_of method.

            Args:
                n: The name of the formula.

            Returns:
                The aliases for the formula.
            """
            seen["aliases_thread"] = threading.get_ident()
            return orig(n)

        cat.aliases_of = recording  # ty: ignore[invalid-assignment]

        o = Orchestrator(
            catalog=cat,
            downloader=MockDownloader(),
            tab_fetcher=MockTab(),
            brew=MockBrew(),
            config=CFG,
        )

        def mock_native(
            name, fr, bottle_path, tab, on_request, aliases, rt_deps, old_keg
        ):
            seen["native_thread"] = threading.get_ident()
            seen["aliases_arg"] = aliases
            seen["rt_deps_arg"] = rt_deps

            return _NativeResult(stage=None, dest=Path("/opt/hb/Cellar/x/1.0"))

        o._native_install = mock_native  # ty: ignore[invalid-assignment]

        await o.install(["x"])
        assert seen["aliases_thread"] == main_ident  # Resolved on the loop thread
        assert seen["native_thread"] != main_ident  # Worker ran elsewhere
        assert seen["aliases_arg"] == ["x-alias"]
        assert isinstance(seen["rt_deps_arg"], list)

    async def test_report_records_failure_reasons(self) -> None:
        """Tests that failure reasons are recorded in the report."""
        deps = {"app": ["badlib"], "badlib": []}
        cat = MockCatalogPort(_graph(deps), deps)
        brew = MockBrew(install_ok=False)
        o = _make(
            cat,
            MockDownloader(),
            MockTab(),
            brew,
            native={"badlib": _NativeResult(stage="install", error="extract boom")},
        )
        report = await o.install(["app"])
        assert "extract boom" in report.errors["badlib"]
        assert (
            "badlib" in report.errors["app"]
            and "dependency failed" in report.errors["app"]
        )

    async def test_successful_brew_fallback_is_a_note_not_an_error(self) -> None:
        """Test that a formula brew poured successfully is diagnosed but not an error."""
        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        o = _make(
            cat,
            MockDownloader(),
            MockTab(),
            MockBrew(),  # install_ok=True: the fallback succeeds
            native={"x": _NativeResult(stage="install", error="relocate boom")},
        )
        report = await o.install(["x"])

        assert report.outcomes["x"] is Outcome.BREW_INSTALL
        assert report.installed == ["x"]
        assert "relocate boom" in report.notes["x"][0]  # Why it fell back is kept
        assert report.errors == {}  # ...but it did not fail

    async def test_locked_rack_fails_without_a_brew_fallback(self) -> None:
        """Test that brew locks the same rack, so retrying through brew would fail too."""
        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        brew = MockBrew()
        o = _make(
            cat,
            MockDownloader(),
            MockTab(),
            brew,
            native={"x": _NativeResult(stage="lock", error="already locked /Cellar/x")},
        )
        report = await o.install(["x"])

        assert report.outcomes["x"] is Outcome.FAILED
        assert "already locked" in report.errors["x"]
        assert brew.calls == []  # No pointless fallback onto the same lock

    async def test_notes_accumulate_rather_than_clobber(self) -> None:
        """Test that a second diagnostic for one formula does not overwrite the first."""
        report = InstallReport()
        report.add_note("x", "first")
        report.add_note("x", "second")

        assert report.notes["x"] == ["first", "second"]

        report.outcomes["x"] = Outcome.FAILED
        assert report.errors["x"] == "first; second"

    async def test_unexpected_error_fails_one_formula_not_the_run(self) -> None:
        """Test that an uncaught exception degrades to FAILED instead of losing the report."""
        deps = {"app": ["lib"], "lib": [], "other": []}
        cat = MockCatalogPort(_graph(deps), deps)
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(install_ok=False))

        def mock_native(
            name, fr, bottle_path, tab, on_request, aliases, rt_deps, old_keg
        ):
            """Raises a RuntimeError for 'lib' to simulate an uncaught exception."""
            if name == "lib":
                raise RuntimeError("kaboom")  # Not in the caught error types

            return _NativeResult(stage=None, dest=Path(f"/opt/hb/Cellar/{name}/1.0"))

        o._native_install = mock_native  # ty: ignore[invalid-assignment]

        report = await o.install(["app", "other"])

        assert report.outcomes["lib"] is Outcome.FAILED
        assert "kaboom" in report.errors["lib"]
        assert report.outcomes["other"] is Outcome.NATIVE  # Sibling unaffected
        assert report.outcomes["app"] is Outcome.SKIPPED_DEP_FAILED  # Dependent skipped


class TestKegOnlyPostInstall:
    """Tests for keg-only formulas and their post-install behavior."""

    async def test_keg_only_reports_native_keg_only(self) -> None:
        """Tests that keg-only formulas are reported as native keg-only."""
        cat = MockCatalogPort({"ko": MockFormula("ko", keg_only=True)}, {"ko": []})
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(), native={})
        report = await o.install(["ko"])
        assert report.outcomes["ko"] is Outcome.NATIVE_KEG_ONLY

    async def test_post_install_hook_invoked(self) -> None:
        """Tests that post-install hooks are invoked."""
        cat = MockCatalogPort({"p": MockFormula("p", post_install=True)}, {"p": []})
        brew = MockBrew()
        o = _make(cat, MockDownloader(), MockTab(), brew, native={})
        await o.install(["p"])
        assert ("postinstall", "p") in brew.calls

    @pytest.mark.parametrize(
        ("step", "note", "to_brew"),
        [
            (
                {"type": "warn", "message": "{{formula_name}} said hi"},
                "p said hi",
                False,
            ),
            (
                {
                    "type": "inreplace",
                    "path": {"path": "{{prefix}}/missing"},
                    "before": "a",
                    "after": "b",
                },
                "post_install: `inreplace` step failed",
                False,
            ),
            ({"type": "bootstrap_pypy"}, None, True),
        ],
        ids=["native", "failed_step", "unknown_type"],
    )
    async def test_post_install_steps_run_natively_when_known(
        self, step, note, to_brew
    ) -> None:
        """Tests that known steps run without brew, a failure only noted.

        An unknown step type sends the whole hook to `brew postinstall`.
        """
        fr = MockFormula("p", post_install=True)
        fr.post_install_steps = [step]
        brew = MockBrew()
        o = _make(
            MockCatalogPort({"p": fr}, {"p": []}),
            MockDownloader(),
            MockTab(),
            brew,
            native={},
        )
        report = await o.install(["p"])

        assert report.outcomes["p"] is Outcome.NATIVE
        assert (("postinstall", "p") in brew.calls) is to_brew
        if note is not None:
            assert report.notes["p"][0].startswith(note)


class TestLinuxRuntime:
    """Tests for when the Linux runtime set-up runs."""

    async def test_runs_first_and_again_before_gccs_dependents(
        self, monkeypatch
    ) -> None:
        """Test that it runs before any pour, then after gcc but before its dependent.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
        """
        deps = {"app": ["gcc"], "gcc": ["gmp"], "gmp": []}
        order: list[str] = []
        monkeypatch.setattr(
            orch_mod, "set_up_linux_runtime", lambda _: order.append("setup")
        )
        o = _make(
            MockCatalogPort(_graph(deps), deps),
            MockDownloader(),
            MockTab(),
            MockBrew(),
            native={},
            order=order,
        )
        await o.install(["app"])

        assert order == ["setup", "gmp", "gcc", "setup", "app"]

    async def test_an_unwritable_prefix_does_not_stop_the_run(
        self, monkeypatch
    ) -> None:
        """Test that an `OSError` is left for the pours to report.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
        """

        def fail(_) -> None:
            raise PermissionError("no")

        monkeypatch.setattr(orch_mod, "set_up_linux_runtime", fail)
        o = _make(
            MockCatalogPort(_graph({"p": []}), {"p": []}),
            MockDownloader(),
            MockTab(),
            MockBrew(),
            native={},
        )
        report = await o.install(["p"])

        assert report.outcomes["p"] is Outcome.NATIVE

    async def test_losing_the_linker_mid_run_fails_only_that_formula(
        self, monkeypatch
    ) -> None:
        """Test that a `CellarError` after gcc's pour still leaves a full report.

        Args:
            monkeypatch: The pytest monkeypatch fixture.
        """
        calls: list[Path] = []

        def fail_second(prefix: Path) -> None:
            calls.append(prefix)
            if len(calls) == 2:
                raise CellarError("no dynamic linker", path=prefix)

        monkeypatch.setattr(orch_mod, "set_up_linux_runtime", fail_second)
        deps = {"gcc": [], "p": []}
        o = _make(
            MockCatalogPort(_graph(deps), deps),
            MockDownloader(),
            MockTab(),
            MockBrew(),
            native={},
        )
        report = await o.install(["gcc", "p"])

        assert report.outcomes == {"gcc": Outcome.FAILED, "p": Outcome.NATIVE}
        assert "no dynamic linker" in report.notes["gcc"][0]

    async def test_nothing_to_install_sets_nothing_up(self, runtime_setups) -> None:
        """Test that a run with nothing to pour leaves the prefix alone.

        Args:
            runtime_setups: The recorded set-up calls.
        """
        cat = MockCatalogPort(_graph({"p": []}), {"p": []}, satisfied=["p"])
        await _make(cat, MockDownloader(), MockTab(), MockBrew()).install(["p"])

        assert runtime_setups == []


class TestRuntimeDeps:
    """Test for runtime dependency resolution."""

    async def test_runtime_deps_sourced_from_closure_not_tab(self) -> None:
        """Tests runtime dependencies resolved from catalog during closure."""
        deps = {"app": ["lib"], "lib": ["sub"], "sub": []}
        formulae = {n: MockFormula(n) for n in deps}
        formulae["lib"].revision = 2  # -> pkg_version 1.0_2
        formulae["sub"].bottle_rebuild = 3
        cat = MockCatalogPort(formulae, deps)
        o = Orchestrator(
            catalog=cat,
            downloader=MockDownloader(),
            tab_fetcher=MockTab(),
            brew=MockBrew(),
            config=CFG,
        )

        entries = {d.full_name: d for d in o._runtime_dep_entries("app")}
        assert set(entries) == {"lib", "sub"}  # Full transitive closure, excl. self
        assert entries["lib"].declared_directly is True  # Direct dep of app
        assert entries["sub"].declared_directly is False  # Transitive only
        assert entries["lib"].pkg_version == "1.0_2"  # version_revision
        assert entries["sub"].bottle_rebuild == 3  # Carried from the catalog row


class TestPartialCleanup:
    """Tests for partial cleanup of installations."""

    async def test_cleanup_partial_removes_keg_and_dangling_opt(self, tmp_path) -> None:
        """Tests that partial cleanup removes the keg and dangling opt."""
        cfg = InstallConfig(prefix=tmp_path, repository=tmp_path, api_path="/api")
        o = Orchestrator(
            catalog=MockCatalogPort({}, {}),
            downloader=MockDownloader(),
            tab_fetcher=MockTab(),
            brew=MockBrew(),
            config=cfg,
        )
        keg = tmp_path / "Cellar" / "foo" / "1.0"
        (keg / "bin").mkdir(parents=True)
        f = keg / "bin" / "foo"
        f.write_text("x")
        f.chmod(0o444)  # Read-only, like a real keg
        opt = tmp_path / "opt" / "foo"
        opt.parent.mkdir(parents=True)
        opt.symlink_to(Path("..") / "Cellar" / "foo" / "1.0")

        o._cleanup_partial(keg, "foo")
        assert not keg.exists()
        assert not opt.is_symlink()  # Dangling opt removed

    async def test_cleanup_partial_keeps_opt_pointing_at_other_version(
        self, tmp_path
    ) -> None:
        """Tests that partial cleanup keeps the opt symlink pointing at another version."""
        cfg = InstallConfig(prefix=tmp_path, repository=tmp_path, api_path="/api")
        o = Orchestrator(
            catalog=MockCatalogPort({}, {}),
            downloader=MockDownloader(),
            tab_fetcher=MockTab(),
            brew=MockBrew(),
            config=cfg,
        )

        # opt points at a *different, valid* version (an upgrade scenario)
        other = tmp_path / "Cellar" / "foo" / "0.9"
        other.mkdir(parents=True)
        failed = tmp_path / "Cellar" / "foo" / "1.0"
        failed.mkdir(parents=True)
        opt = tmp_path / "opt" / "foo"
        opt.parent.mkdir(parents=True)
        opt.symlink_to(Path("..") / "Cellar" / "foo" / "0.9")

        o._cleanup_partial(failed, "foo")
        assert not failed.exists()
        assert opt.is_symlink() and opt.exists()  # Still valid -> kept


class TestUpgradeForceGate:
    """Test the upgrade force gate."""

    async def test_satisfied_target_forced_dep_skipped(self) -> None:
        """Test that a satisfied target with a forced dep is skipped."""
        cat = MockCatalogPort(
            {"wget": MockFormula("wget"), "openssl": MockFormula("openssl")},
            {"wget": ["openssl"]},
            satisfied={"wget", "openssl"},
        )
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(), native={})
        report = await o.upgrade(["wget"], {})  # No old keg -> plain forced pour

        assert report.outcomes["wget"] is Outcome.NATIVE  # Forced despite satisfied
        assert "openssl" not in report.outcomes  # Satisfied dep skipped


class TestUpgradeOnRequest:
    """installed_on_request is inherited from the superseded keg's receipt."""

    def _capture_orch(self, monkeypatch, captured, satisfied=("wget",)) -> Orchestrator:
        """Capture the on_request value and return a dummy _NativeResult."""

        def cap_native(
            name, fr, bottle_path, tab, on_request, aliases, rt_deps, old_keg=None
        ) -> _NativeResult:
            """Capture the on_request value and return a dummy _NativeResult.

            Args:
                name: The formula name.
                fr: The formula reference.
                bottle_path: The path to the bottle.
                tab: The tab.
                on_request: The on_request value.
                aliases: The aliases.
                rt_deps: The runtime dependencies.
                old_keg: The old keg.

            Returns:
                A dummy _NativeResult.
            """
            captured["on_request"] = on_request

            return _NativeResult(stage=None, dest=Path("/d"))

        cat = MockCatalogPort(
            {"wget": MockFormula("wget")}, {"wget": []}, satisfied=satisfied
        )
        o = Orchestrator(
            catalog=cat,
            downloader=MockDownloader(),
            tab_fetcher=MockTab(),
            brew=MockBrew(),
            config=CFG,
        )
        o._native_install = cap_native

        return o

    async def test_deps_install_not_on_request(self, monkeypatch) -> None:
        """Test a formula installed as a cask's dependency isn't marked on request."""
        captured: dict = {}
        o = self._capture_orch(monkeypatch, captured, satisfied=())
        await o.install([], deps=["wget"])
        assert captured["on_request"] is False

    async def test_inherits_false_even_when_named(self, monkeypatch) -> None:
        """Test dependency-installed formula upgraded by name stays not-on-request."""
        captured: dict = {}
        o = self._capture_orch(monkeypatch, captured)
        monkeypatch.setattr(
            orch_mod, "read_receipt", lambda keg: {"installed_on_request": False}
        )
        await o.upgrade(["wget"], {"wget": Path("/old")})
        assert captured["on_request"] is False  # Inherited, not flipped by naming

    async def test_falls_back_to_requested_when_no_old_receipt(
        self, monkeypatch
    ) -> None:
        """Test with no readable old receipt, on_request falls back to the request set."""
        captured: dict = {}
        o = self._capture_orch(monkeypatch, captured)
        monkeypatch.setattr(orch_mod, "read_receipt", lambda keg: None)
        await o.upgrade(["wget"], {"wget": Path("/old")})
        assert captured["on_request"] is True  # Named + no old flag -> default


class TestUpgradeSwap:
    """Test upgrade swap behavior."""

    async def test_unlinks_old_before_linking_new(self, tmp_path, monkeypatch) -> None:
        """Test that old version is unlinked before linking new version."""
        prefix = tmp_path / "prefix"
        cellar = prefix / "Cellar"
        cfg = InstallConfig(
            prefix=prefix,
            repository=prefix / "Library",
            api_path="/api",
            staging_root=prefix / "var" / "staging",
        )

        # Existing v1: real keg, opt -> v1, bin/foo -> v1 (real link_keg)
        old = cellar / "wget" / "1.0"
        (old / "bin").mkdir(parents=True)
        (old / "bin" / "foo").write_text("v1")
        (prefix / "opt").mkdir(parents=True)
        (prefix / "opt" / "wget").symlink_to(Path("..") / "Cellar" / "wget" / "1.0")
        link_keg(old, prefix=prefix, name="wget")
        assert (prefix / "bin" / "foo").read_text() == "v1"

        # Staged v2 that extract_bottle would have produced
        staged = tmp_path / "staged"
        (staged / "bin").mkdir(parents=True)
        (staged / "bin" / "foo").write_text("v2")

        # Stub only the bottle-handling stages; install_to_cellar/unlink/link run for real
        monkeypatch.setattr(
            orch_mod, "extract_bottle", lambda bp, st, *, sink=None: staged
        )
        monkeypatch.setattr(orch_mod, "StreamRelocator", lambda **kw: _NullSink())
        monkeypatch.setattr(orch_mod, "write_receipt", lambda d, r: None)

        fr = MockFormula("wget")
        fr.version = "2.0"
        fr.bottle_cellar = ":any_skip_relocation"  # Avoid the relocate path entirely
        tab = _tab("wget")
        o = Orchestrator(
            catalog=MockCatalogPort({}, {}),
            downloader=MockDownloader(),
            tab_fetcher=MockTab(),
            brew=MockBrew(),
            config=cfg,
        )

        res = o._native_install(
            "wget", fr, Path("bottle"), tab, True, [], [], old_keg=old
        )

        new = cellar / "wget" / "2.0"
        assert res.stage is None
        assert (prefix / "bin" / "foo").read_text() == "v2"  # Links swapped
        assert Path((prefix / "bin" / "foo").resolve()) == new / "bin" / "foo"
        assert Path((prefix / "opt" / "wget").resolve()) == new  # opt -> v2
        assert old.exists()  # Retained, no rmtree


class TestBottledConfig:
    """Test that a bottle's `.bottle/etc` and `.bottle/var` reach the prefix."""

    def _pour(self, tmp_path, monkeypatch, *, keg_only: bool = False) -> tuple:
        """Pour a staged keg carrying bottled config into a temp prefix.

        Args:
            tmp_path: The pytest-provided temporary directory.
            monkeypatch: The monkeypatch fixture.
            keg_only: Whether the formula is keg-only, so nothing is linked.

        Returns:
            The prefix and the `_NativeResult` of the pour.
        """
        prefix = tmp_path / "prefix"
        cfg = InstallConfig(
            prefix=prefix,
            repository=prefix / "Library",
            api_path="/api",
            staging_root=prefix / "var" / "staging",
        )

        staged = tmp_path / "staged"
        (staged / "bin").mkdir(parents=True)
        (staged / "bin" / "foo").write_text("v1")
        (staged / ".bottle" / "etc" / "pkg").mkdir(parents=True)
        (staged / ".bottle" / "etc" / "pkg" / "pkg.conf").write_text("default\n")
        (staged / ".bottle" / "var" / "cache" / "pkg").mkdir(parents=True)

        monkeypatch.setattr(
            orch_mod, "extract_bottle", lambda bp, st, *, sink=None: staged
        )
        monkeypatch.setattr(orch_mod, "StreamRelocator", lambda **kw: _NullSink())
        monkeypatch.setattr(orch_mod, "write_receipt", lambda d, r: None)

        fr = MockFormula("pkg", keg_only=keg_only)
        fr.bottle_cellar = ":any_skip_relocation"
        o = Orchestrator(
            catalog=MockCatalogPort({}, {}),
            downloader=MockDownloader(),
            tab_fetcher=MockTab(),
            brew=MockBrew(),
            config=cfg,
        )

        return prefix, o._native_install(
            "pkg", fr, Path("bottle"), _tab("pkg"), True, [], []
        )

    async def test_config_is_copied_into_the_prefix(
        self, tmp_path, monkeypatch
    ) -> None:
        """Test that bottled config lands as a real file, not a link."""
        prefix, res = self._pour(tmp_path, monkeypatch)

        conf = prefix / "etc" / "pkg" / "pkg.conf"
        assert res.stage is None
        assert res.config_error is None
        assert conf.read_text() == "default\n"
        assert not conf.is_symlink()
        assert (prefix / "var" / "cache" / "pkg").is_dir()

    async def test_keg_only_formula_still_gets_its_config(
        self, tmp_path, monkeypatch
    ) -> None:
        """Test that config is restored even though a keg-only formula is not linked.

        Args:
            tmp_path: The pytest-provided temporary directory.
            monkeypatch: The monkeypatch fixture.
        """
        prefix, res = self._pour(tmp_path, monkeypatch, keg_only=True)

        assert res.stage is None
        assert (prefix / "etc" / "pkg" / "pkg.conf").read_text() == "default\n"
        assert not (prefix / "bin" / "foo").exists()  # Keg-only: nothing linked

    async def test_config_is_copied_even_when_linking_failed(
        self, tmp_path, monkeypatch
    ) -> None:
        """Test that a link failure does not cost the formula its config."""

        def boom(*args, **kwargs) -> None:
            """Fail the link stage.

            Args:
                *args: Ignored positional arguments.
                **kwargs: Ignored keyword arguments.

            Raises:
                LinkError: Always.
            """
            raise LinkError([("/prefix/bin/foo", "an existing file")])

        monkeypatch.setattr(orch_mod, "link_keg", boom)
        prefix, res = self._pour(tmp_path, monkeypatch)

        assert res.stage == "link"
        assert (prefix / "etc" / "pkg" / "pkg.conf").read_text() == "default\n"

    async def test_a_failed_copy_is_recorded_on_the_result(
        self, tmp_path, monkeypatch
    ) -> None:
        """Test that a config copy failure is carried back, not raised."""

        def boom(keg, *, prefix) -> None:
            """Fail the config copy.

            Args:
                keg: The keg directory, ignored.
                prefix: The prefix, ignored.

            Raises:
                OSError: Always.
            """
            raise OSError("read-only file system")

        monkeypatch.setattr(orch_mod, "install_etc_var", boom)
        _, res = self._pour(tmp_path, monkeypatch)

        assert res.stage is None  # The keg is installed and linked regardless
        assert res.config_error == "read-only file system"

    async def test_config_failure_notes_but_does_not_change_the_outcome(self) -> None:
        """Test that a failed config copy leaves the formula installed, with a note."""
        cat = MockCatalogPort({"pkg": MockFormula("pkg")}, {"pkg": []})
        native = {
            "pkg": _NativeResult(
                stage=None,
                dest=Path("/opt/hb/Cellar/pkg/1.0"),
                config_error="read-only file system",
            )
        }
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(), native=native)

        report = await o.install(["pkg"])

        assert report.outcomes["pkg"] is Outcome.NATIVE
        assert "config: read-only file system" in report.notes["pkg"]


class TestRackLock:
    """Test that the native pour holds the formula's rack lock while it mutates the Cellar."""

    async def test_locked_rack_stops_the_pour(self, tmp_path) -> None:
        """Test that a peer holding the rack lock aborts before anything is extracted."""
        prefix = tmp_path / "prefix"
        cfg = InstallConfig(
            prefix=prefix,
            repository=prefix / "Library",
            api_path="/api",
            staging_root=prefix / "var" / "staging",
        )
        o = Orchestrator(
            catalog=MockCatalogPort({}, {}),
            downloader=MockDownloader(),
            tab_fetcher=MockTab(),
            brew=MockBrew(),
            config=cfg,
        )

        with held_rack(prefix, "wget"):
            res = o._native_install(
                "wget", MockFormula("wget"), Path("bottle"), _tab("wget"), True, [], []
            )

        assert res.stage == "lock"
        assert not (prefix / "Cellar").exists()  # Nothing was poured


class TestProgressEvents:
    """Test that the orchestrator drives the ProgressPort in the expected order."""

    async def test_single_install_emits_ordered_events(self) -> None:
        """Test a single install emits the expected progress events."""
        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        progress = _RecordingProgress()
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(), native={})
        o.progress = progress

        report = await o.install(["x"])

        assert report.outcomes["x"] is Outcome.NATIVE
        assert progress.events == [
            ("begin", 1),
            ("update", "x", "download"),
            ("update", "x", "install"),
            ("finish", "x", Outcome.NATIVE.value),
            ("end",),
        ]

    async def test_end_emitted_even_when_nothing_to_install(self) -> None:
        """Test begin/end not emitted on already-satisfied request."""
        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []}, satisfied={"x"})
        progress = _RecordingProgress()
        o = _make(cat, MockDownloader(), MockTab(), MockBrew(), native={})
        o.progress = progress

        await o.install(["x"])

        assert progress.events == []  # Empty transaction stays silent

    async def test_brew_fallback_reports_its_own_stage(self) -> None:
        """Test that a formula handed to brew announces itself before it blocks.

        brew's output is captured away, so without this the row would show
        nothing for as long as brew runs.
        """
        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        progress = _RecordingProgress()
        o = _make(cat, FailingDownloader(), MockTab(), MockBrew(), native={})
        o.progress = progress

        report = await o.install(["x"])

        assert report.outcomes["x"] is Outcome.BREW_INSTALL
        assert ("update", "x", "brew") in progress.events


class TestCancellation:
    """Tests for what an interrupted run leaves behind."""

    async def test_pending_installs_are_cancelled_not_drained(self) -> None:
        """Test that an interrupted run cancels in-flight installs.

        Draining them instead would wait out whatever `brew` is doing -- and a
        `brew` detached from the terminal only stops when its caller is
        cancelled, so draining abandons it still running.
        """
        started = asyncio.Event()
        cancelled = asyncio.Event()

        class BlockingBrew(MockBrew):
            """A brew fallback that blocks until it is cancelled."""

            async def install(self, name) -> bool:
                """Block forever, recording that cancellation reached here.

                Args:
                    name: The formula name, unused.

                Returns:
                    Never returns normally.

                Raises:
                    asyncio.CancelledError: When the caller is cancelled.
                """
                started.set()
                try:
                    await asyncio.sleep(60)

                except asyncio.CancelledError:
                    cancelled.set()
                    raise

                return True

        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        o = _make(cat, FailingDownloader(), MockTab(), BlockingBrew(), native={})

        run = asyncio.create_task(o.install(["x"]))
        await asyncio.wait_for(started.wait(), 1)
        run.cancel()

        with pytest.raises(asyncio.CancelledError):
            await run

        assert cancelled.is_set()

    async def test_progress_is_torn_down_on_cancellation(self) -> None:
        """Test that an interrupted run hands the terminal back."""
        started = asyncio.Event()

        class BlockingBrew(MockBrew):
            """A brew fallback that blocks until it is cancelled."""

            async def install(self, name) -> bool:
                """Block forever.

                Args:
                    name: The formula name, unused.

                Returns:
                    Never returns normally.
                """
                started.set()
                await asyncio.sleep(60)

                return True

        cat = MockCatalogPort({"x": MockFormula("x")}, {"x": []})
        progress = _RecordingProgress()
        o = _make(cat, FailingDownloader(), MockTab(), BlockingBrew(), native={})
        o.progress = progress

        run = asyncio.create_task(o.install(["x"]))
        await asyncio.wait_for(started.wait(), 1)
        run.cancel()

        with pytest.raises(asyncio.CancelledError):
            await run

        assert ("end",) in progress.events

    @pytest.mark.parametrize(
        ("result", "call"),
        [
            (_NativeResult(stage=None, dest=Path("/d")), "postinstall"),
            (_NativeResult(stage="link", dest=Path("/d"), error="x"), "link"),
        ],
    )
    async def test_a_pour_under_way_is_finished_off(self, result, call) -> None:
        """Test that a cancel landing mid-pour still runs the step the pour needs.

        The pour's thread finishes regardless, so stopping after it would leave a
        keg without its post-install hook, or never linked.
        """
        pouring, release = threading.Event(), threading.Event()
        brew = MockBrew()
        cat = MockCatalogPort({"x": MockFormula("x", post_install=True)}, {"x": []})
        o = _make(cat, MockDownloader(), MockTab(), brew)

        def slow_native(*args) -> _NativeResult:
            """Pour once the cancel has landed."""
            pouring.set()
            release.wait(5)
            return result

        o._native_install = slow_native  # ty: ignore[invalid-assignment]

        run = asyncio.create_task(o.install(["x"]))
        await asyncio.to_thread(pouring.wait, 5)
        install = next(
            t
            for t in asyncio.all_tasks()
            if getattr(t.get_coro(), "__name__", None) == "_install_one"
        )
        run.cancel()

        # Once the install task's cancel is requested its shield is already
        # cancelled, so the pour returning any later still takes the cancel path
        while not install.cancelling():
            await asyncio.sleep(0)
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await run

        assert brew.calls == [(call, "x")]
