"""Unit tests for the install/upgrade pipeline assembly functions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from _mocks import MockHTTPClient, patch_httpx2

import brewery.providers.pipeline as svc
from brewery.core.host import Platform
from brewery.core.settings import BottleSettings, IntelSettings, Settings
from brewery.providers.install_adapters import BrewAdapter, CatalogAdapter
from brewery.providers.orchestrator import InstallConfig, InstallReport, Outcome

pytestmark = pytest.mark.asyncio

_INTEL = Platform("amd64", "macos", macos_major=15)


class MockPorts:
    """The three ports the pipeline needs, as opaque sentinels.

    The pipeline only forwards them, so identity is all a test needs to assert;
    they are `Any` because no method on them is ever called.
    """

    def __init__(self) -> None:
        """Initialise with distinct catalog, cache_mgr, and formula sentinels."""
        self.catalog: Any = object()
        self.cache_mgr: Any = object()
        self.formula: Any = object()


async def _run_brew(args) -> None:
    """No-op brew runner stub used to construct a BrewAdapter in tests."""
    return


class MockDownloader:
    """Downloader stub that records the most-recently constructed instance."""

    last = None

    def __init__(self, cache_dir, client) -> None:
        """Initialise the mock downloader and record this instance.

        Args:
            cache_dir: The cache directory passed by the pipeline.
            client: The HTTP client passed by the pipeline.
        """
        MockDownloader.last = self
        self.cache_dir = cache_dir
        self.client = client


class MockOrchestrator:
    """Orchestrator stub that records construction kwargs and install/upgrade calls."""

    last: MockOrchestrator | None = None

    def __init__(self, **kwargs) -> None:
        """Initialise the mock orchestrator and record this instance.

        Args:
            **kwargs: The keyword arguments passed by the pipeline.
        """
        MockOrchestrator.last = self
        self.kwargs = kwargs
        self.installed_with: list[str] | None = None
        self.upgraded_with: tuple | None = None
        self.report: InstallReport | None = None

    async def install(self, names, old_kegs=None, deps=()) -> InstallReport:
        """Record the names and return a sentinel report.

        Args:
            names: The list of formula names to install.
            old_kegs: Installed formulae upgraded in the same run.
            deps: Formulae installed as dependencies.

        Returns:
            A report marking every name natively installed.
        """
        self.installed_with = names
        self.report = InstallReport(outcomes={n: Outcome.NATIVE for n in names})

        return self.report

    async def upgrade(self, names, old_kegs) -> InstallReport:
        """Record the upgrade call and return a sentinel report.

        Args:
            names: The names of the formulae to upgrade.
            old_kegs: The old kegs to upgrade from.

        Returns:
            A report marking every name natively upgraded.
        """
        self.upgraded_with = (names, old_kegs)
        self.report = InstallReport(outcomes={n: Outcome.NATIVE for n in names})

        return self.report


@pytest.fixture
def patched(monkeypatch) -> MockHTTPClient:
    """Patch httpx2.AsyncClient, Downloader, and Orchestrator with stubs.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        The MockHTTPClient the patched AsyncClient constructor returns.
    """
    client = patch_httpx2(monkeypatch)

    monkeypatch.setattr(svc, "Downloader", MockDownloader)
    monkeypatch.setattr(svc, "Orchestrator", MockOrchestrator)

    return client


@pytest.fixture
def ports() -> MockPorts:
    """The catalog/cache_mgr/formula sentinels every pipeline call needs.

    Returns:
        A fresh MockPorts instance.
    """
    return MockPorts()


def _install(names, ports, **kwargs):
    """Call run_install with the sentinel ports spread out.

    Args:
        names: Formula names to install.
        ports: The MockPorts sentinels.
        **kwargs: Extra keyword arguments forwarded to run_install.

    Returns:
        The run_install coroutine.
    """
    return svc.run_install(
        names,
        catalog=ports.catalog,
        cache_mgr=ports.cache_mgr,
        formula=ports.formula,
        run_brew=_run_brew,
        **kwargs,
    )


def _upgrade(names, old_kegs, ports, **kwargs):
    """Call run_upgrade with the sentinel ports spread out.

    Args:
        names: Formula names to upgrade.
        old_kegs: The current active kegs, keyed by name.
        ports: The MockPorts sentinels.
        **kwargs: Extra keyword arguments forwarded to run_upgrade.

    Returns:
        The run_upgrade coroutine.
    """
    return svc.run_upgrade(
        names,
        old_kegs,
        catalog=ports.catalog,
        cache_mgr=ports.cache_mgr,
        formula=ports.formula,
        run_brew=_run_brew,
        **kwargs,
    )


class TestRunInstall:
    """Tests for run_install."""

    async def test_returns_orchestrator_report(self, patched, ports, mock_env) -> None:
        """Test that run_install returns the report produced by the orchestrator."""
        report = await _install(["wget", "curl"], ports, env=mock_env)
        assert MockOrchestrator.last is not None
        assert MockOrchestrator.last.installed_with == ["wget", "curl"]
        assert report is MockOrchestrator.last.report  # Passed through untouched

    async def test_client_is_closed(self, patched, ports, mock_env) -> None:
        """Test that the HTTP client is closed after run_install completes."""
        await _install(["wget"], ports, env=mock_env)
        assert patched.closed is True

    async def test_client_gets_the_streaming_timeout(
        self, patched, ports, mock_env
    ) -> None:
        """Test the client is built with the pipeline timeout, not httpx2's 5s default."""
        await _install(["wget"], ports, env=mock_env)
        assert patched.kwargs["timeout"] is svc.PIPELINE_TIMEOUT

        # Pinned: a bottle body is streamed, so the read budget is a stall budget
        assert svc.PIPELINE_TIMEOUT.read == 30.0
        assert svc.PIPELINE_TIMEOUT.connect == 10.0

    async def test_downloader_built_with_env_cache_and_client(
        self, patched, ports, mock_env
    ) -> None:
        """Test the Downloader is built with the env bottle_cache and the live client."""
        await _install(["wget"], ports, env=mock_env)
        assert MockDownloader.last is not None
        dl = MockDownloader.last
        assert dl.cache_dir == mock_env.bottle_cache
        assert dl.client is patched

    async def test_orchestrator_wired_with_adapters_and_config(
        self, patched, ports, mock_env
    ) -> None:
        """Test the Orchestrator receives wired adapters and an env-derived config."""
        await _install(["wget"], ports, env=mock_env)
        assert MockOrchestrator.last is not None
        kw = MockOrchestrator.last.kwargs

        # Catalog port is the adapter over the catalog + installed-state cache
        assert isinstance(kw["catalog"], CatalogAdapter)
        assert kw["catalog"]._catalog is ports.catalog
        assert kw["catalog"]._cache_mgr is ports.cache_mgr

        # Brew port wraps the formula backend + the injected runner
        assert isinstance(kw["brew"], BrewAdapter)
        assert kw["brew"]._backend is ports.formula
        assert kw["brew"]._run_brew is _run_brew

        # Downloader forwarded; concurrency left to the Orchestrator's default
        assert kw["downloader"] is MockDownloader.last
        assert "install_concurrency" not in kw

        # Config derived from env
        cfg = kw["config"]
        assert isinstance(cfg, InstallConfig)
        assert cfg.prefix == mock_env.prefix
        assert cfg.repository == mock_env.repository
        assert cfg.api_path == str(mock_env.api_path)
        assert cfg.staging_root == mock_env.prefix / "var" / "homebrew" / ".staging"

    async def test_env_resolved_when_omitted(
        self, patched, ports, mock_env, monkeypatch
    ) -> None:
        """Test that omitting env= falls back to get_brewery_env() automatically."""
        monkeypatch.setattr(svc, "get_brewery_env", lambda: mock_env)
        await _install(["wget"], ports)  # no env=
        assert MockOrchestrator.last is not None
        cfg = MockOrchestrator.last.kwargs["config"]
        assert cfg.prefix == mock_env.prefix

    async def test_core_bottle_tab_is_fetched_on_the_live_client(
        self, patched, ports, mock_env, monkeypatch
    ) -> None:
        """Test that a bottle the repo didn't supply gets its tab from GHCR."""
        calls: list = []

        async def fetch(client, **kw) -> str:
            """Record the client and digest the tab was fetched with.

            Args:
                client: The HTTP client.
                **kw: The tab fetcher's keywords.

            Returns:
                A sentinel tab.
            """
            calls.append((client, kw["bottle_sha256"]))
            return "tab"

        monkeypatch.setattr(svc, "fetch_bottle_tab", fetch)
        await _install(["wget"], ports, env=mock_env)

        assert MockOrchestrator.last is not None
        tf = MockOrchestrator.last.kwargs["tab_fetcher"]
        tab = await tf(
            name="wget", version="1", bottle_sha256="s", revision=0, rebuild=0
        )
        assert tab == "tab"
        assert calls == [(patched, "s")]


class TestRunUpgrade:
    """Tests for run_upgrade."""

    async def test_returns_orchestrator_report(self, patched, ports, mock_env) -> None:
        """Test run_upgrade returns the orchestrator's report and forwards old_kegs."""
        old = {"wget": Path("/p/Cellar/wget/1.0"), "curl": Path("/p/Cellar/curl/8.0")}
        report = await _upgrade(["wget", "curl"], old, ports, env=mock_env)
        assert MockOrchestrator.last is not None
        assert MockOrchestrator.last.upgraded_with == (["wget", "curl"], old)
        assert report is MockOrchestrator.last.report  # Passed through untouched

    async def test_client_is_closed(self, patched, ports, mock_env) -> None:
        """Test that the HTTP client is closed after run_upgrade completes."""
        await _upgrade(["wget"], {}, ports, env=mock_env)
        assert patched.closed is True

    async def test_client_gets_the_streaming_timeout(
        self, patched, ports, mock_env
    ) -> None:
        """Test that upgrade builds its client with the same timeout install uses."""
        await _upgrade(["wget"], {}, ports, env=mock_env)
        assert patched.kwargs["timeout"] is svc.PIPELINE_TIMEOUT

    async def test_orchestrator_receives_the_same_ports_as_install(
        self, patched, ports, mock_env
    ) -> None:
        """Test that upgrade wires the identical port set install does."""
        await _upgrade(["wget"], {}, ports, env=mock_env)
        assert MockOrchestrator.last is not None
        kw = MockOrchestrator.last.kwargs
        assert kw["catalog"]._catalog is ports.catalog
        assert kw["catalog"]._cache_mgr is ports.cache_mgr
        assert kw["brew"]._backend is ports.formula
        assert kw["downloader"].client is patched

    async def test_env_resolved_when_omitted(
        self, patched, ports, mock_env, monkeypatch
    ) -> None:
        """Test that omitting env= falls back to get_brewery_env()."""
        monkeypatch.setattr(svc, "get_brewery_env", lambda: mock_env)
        await _upgrade(["wget"], {}, ports)  # No env=
        assert MockOrchestrator.last is not None
        cfg = MockOrchestrator.last.kwargs["config"]
        assert cfg.prefix == mock_env.prefix


class TestRepoGate:
    """Tests for turning the bottle repo rung on only where it applies."""

    @pytest.mark.parametrize(
        ("platform", "repo_url", "on"),
        [
            (Platform("amd64", "macos", macos_major=15), "https://x", True),
            (Platform("amd64", "macos", macos_major=15), "", False),
            (Platform("arm64", "macos", macos_major=15), "https://x", False),
            (Platform("amd64", "linux"), "https://x", False),
            (None, "https://x", False),
        ],
    )
    async def test_repo_tags_follow_platform_and_setting(
        self, patched, ports, mock_env, monkeypatch, platform, repo_url, on
    ) -> None:
        """Test that only Intel macOS with a repo URL hands the adapter repo tags."""
        monkeypatch.setattr(svc, "current_platform", lambda: platform)
        monkeypatch.setattr(
            svc,
            "load_settings",
            lambda: Settings(bottles=BottleSettings(repo_url=repo_url)),
        )

        await _install(["wget"], ports, env=mock_env)

        assert MockOrchestrator.last is not None
        tags = MockOrchestrator.last.kwargs["catalog"]._repo_tags
        assert ("sequoia" in tags) is on

    @pytest.mark.parametrize(
        ("platform", "choice", "build", "on", "hint"),
        [
            (_INTEL, "always", False, True, "prompt/always"),
            (_INTEL, "never", True, False, "prompt/always"),
            (_INTEL, "prompt", False, False, "declined"),
            (_INTEL, "prompt", True, True, "always"),
            (_INTEL, "prompt", None, False, "always"),
            (
                Platform("arm64", "macos", macos_major=15),
                "always",
                True,
                False,
                "prompt/always",
            ),
            (Platform("amd64", "linux"), "always", True, False, "prompt/always"),
        ],
    )
    async def test_source_builds_follow_platform_and_setting(
        self, patched, ports, mock_env, monkeypatch, platform, choice, build, on, hint
    ) -> None:
        """Test that Intel macOS builds on `always`, or on `prompt` once agreed.

        Only a `prompt` answered no counts as declined; nothing asked does not.
        """
        monkeypatch.setattr(svc, "current_platform", lambda: platform)
        monkeypatch.setattr(
            svc,
            "load_settings",
            lambda: Settings(intel=IntelSettings(build_from_source=choice)),
        )

        await _install(["wget"], ports, env=mock_env, build=build)

        assert MockOrchestrator.last is not None
        config = MockOrchestrator.last.kwargs["config"]
        assert config.build_from_source is on
        if hint == "declined":
            assert config.build_hint.startswith("build declined")
        else:
            assert config.build_hint.endswith(f"intel.build_from_source {hint}")
