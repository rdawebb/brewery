"""Unit tests for the orchestrator port adapters."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from _rows import formula_dict

from brewery.core.catalog import Catalog
from brewery.core.catalog.parser import load_repo_bottles
from brewery.core.errors import (
    AlreadyInstalledWarning,
    BrewCommandError,
    PinnedPackageWarning,
)
from brewery.core.host import Platform
from brewery.core.models import Package, PackageKind
from brewery.core.settings import BottleSettings, IntelSettings, Settings
from brewery.providers import pipeline
from brewery.providers.install_adapters import BrewAdapter, CatalogAdapter

pytestmark = pytest.mark.asyncio


class MockCatalog:
    """Minimal catalog stub that records calls and returns predictable values."""

    def __init__(self) -> None:
        """Initialise the mock catalog with an empty call log."""
        self.calls = []

    def get_formula(self, name: str) -> Any:
        """Record the call and return a row sentinel string.

        The adapter forwards the row untouched, so a marker stands in for one.

        Args:
            name: The formula name to look up.

        Returns:
            A sentinel string `"row:<name>"`.
        """
        self.calls.append(("get_formula", name))

        return f"row:{name}"

    def resolve_alias(self, name: str) -> str:
        """Record the call and return a canonical name sentinel string.

        Args:
            name: The alias to resolve.

        Returns:
            A sentinel string `"canon:<name>"`.
        """
        self.calls.append(("resolve_alias", name))

        return f"canon:{name}"

    def runtime_deps(self, name: str) -> list[str]:
        """Record the call and return a single predictable dependency.

        Args:
            name: The formula name.

        Returns:
            A list containing `"<name>-dep"`.
        """
        self.calls.append(("runtime_deps", name))

        return [f"{name}-dep"]

    def build_deps(self, name: str) -> list[str]:
        """Record the call and return a single predictable build dependency.

        Args:
            name: The formula name.

        Returns:
            A list containing `"<name>-build-dep"`.
        """
        self.calls.append(("build_deps", name))

        return [f"{name}-build-dep"]

    def aliases_of(self, name: str) -> list[str]:
        """Record the call and return a single predictable alias.

        Args:
            name: The formula name.

        Returns:
            A list containing `"<name>-alias"`.
        """
        self.calls.append(("aliases_of", name))

        return [f"{name}-alias"]

    def get_repo_bottle(self, name: str) -> None:
        """Record the call; the stub's repo holds nothing.

        Args:
            name: The formula name.
        """
        self.calls.append(("get_repo_bottle", name))


class MockCacheMgr:
    """Minimal cache manager stub that reports a fixed set of installed packages."""

    def __init__(self, installed: dict[str, str | None] | None = None) -> None:
        """Initialise the mock cache manager.

        Args:
            installed: Mapping of package name -> keg path (or None for no path).
        """
        self._installed: dict[str, str | None] = installed or {}
        self.calls: list = []

    def find_installed(
        self, name: str, kind: PackageKind | None = None
    ) -> Package | None:
        """Return a Package if *name* is in the installed set, else None.

        Args:
            name: The package name to look up.
            kind: The package kind.

        Returns:
            A Package with path if installed, else None.
        """
        self.calls.append((name, kind))
        if name not in self._installed:
            return None

        return Package(name, kind or PackageKind.FORMULA, path=self._installed[name])


def _adapter(
    installed: dict[str, str | None] | None = None,
) -> tuple[CatalogAdapter, MockCatalog, MockCacheMgr]:
    """Build a CatalogAdapter over fresh catalog and cache-manager stubs.

    Args:
        installed: Mapping of package name -> keg path passed to MockCacheMgr.

    Returns:
        The adapter under test and the two stubs behind it, so a test can read
        their call logs without reaching through the adapter's private fields.
    """
    catalog = MockCatalog()
    cache_mgr = MockCacheMgr(installed)

    return CatalogAdapter(catalog, cache_mgr), catalog, cache_mgr


async def test_catalog_methods_delegate_to_the_catalog() -> None:
    """Test that each CatalogPort method delegates to the injected catalog."""
    adapter, catalog, _ = _adapter(installed={})
    assert adapter.get_formula("wget") == "row:wget"
    assert adapter.resolve_alias("py") == "canon:py"
    assert adapter.runtime_deps("wget") == ["wget-dep"]
    assert adapter.build_deps("wget") == ["wget-build-dep"]
    assert adapter.aliases_of("openssl@3") == ["openssl@3-alias"]
    assert ("get_formula", "wget") in catalog.calls
    assert ("aliases_of", "openssl@3") in catalog.calls


async def test_is_satisfied_true_when_installed_with_receipt(
    tmp_path: Path,
) -> None:
    """Test that is_satisfied returns True when the keg has a valid receipt."""
    keg = tmp_path / "wget" / "1.21.4"
    keg.mkdir(parents=True)
    (keg / "INSTALL_RECEIPT.json").write_text(json.dumps({}))

    adapter, _, cache_mgr = _adapter(installed={"wget": str(keg)})
    assert adapter.is_satisfied("wget") is True
    assert cache_mgr.calls == [("wget", PackageKind.FORMULA)]


async def test_is_satisfied_false_when_absent() -> None:
    """Test that is_satisfied returns False when the package is absent from the cache."""
    adapter, _, _ = _adapter(installed={})
    assert adapter.is_satisfied("wget") is False


async def test_is_satisfied_false_when_keg_has_no_receipt(tmp_path: Path) -> None:
    """Test that is_satisfied returns False for a keg with no INSTALL_RECEIPT.json.

    This is the interrupted-install case: the keg directory exists in the Cellar
    but the install pipeline never completed, so there is no receipt.
    """
    keg = tmp_path / "wget" / "1.21.4"
    keg.mkdir(parents=True)

    adapter, _, _ = _adapter(installed={"wget": str(keg)})
    assert adapter.is_satisfied("wget") is False


async def test_is_satisfied_false_when_pkg_has_no_path() -> None:
    """Test that is_satisfied returns False when find_installed returns a Package with no path."""
    adapter, _, _ = _adapter(installed={"wget": None})
    assert adapter.is_satisfied("wget") is False


class MockBackend:
    """Minimal formula backend stub with configurable install failure."""

    def __init__(self, exc=None) -> None:
        """Initialise the mock backend.

        Args:
            exc: An exception to raise from install(), or None to succeed.
        """
        self.exc = exc
        self.calls = []

    async def install(self, names) -> list[str]:
        """Record the call and optionally raise the configured exception.

        Args:
            names: The list of package names to install.

        Returns:
            The names list on success.
        """
        self.calls.append(names)
        if self.exc is not None:
            raise self.exc

        return names

    async def upgrade(self, names) -> list[str]:
        """Record the call and optionally raise the configured exception.

        Args:
            names: The list of package names to upgrade.

        Returns:
            The names list on success.
        """
        self.calls.append(names)
        if self.exc is not None:
            raise self.exc

        return names


class MockRunBrew:
    """Minimal brew runner stub that fails on a configured set of subcommands."""

    def __init__(self, fail_on=()) -> None:
        """Initialise the mock runner.

        Args:
            fail_on: Subcommand names (e.g. `"link"`) that should raise BrewCommandError.
        """
        self.fail_on = set(fail_on)  # Subcommands that should raise
        self.calls = []

    async def __call__(self, args) -> None:
        """Record the call and raise BrewCommandError if the subcommand is in fail_on.

        Args:
            args: The argument list passed to the runner.

        Raises:
            BrewCommandError: If the subcommand is in fail_on.
        """
        self.calls.append(args)
        if args and args[0] in self.fail_on:
            raise BrewCommandError(command="brew " + " ".join(args), returncode=1)


async def test_install_success_returns_true() -> None:
    """Test that a successful backend install returns True."""
    backend = MockBackend()
    adapter = BrewAdapter(backend, MockRunBrew())
    assert await adapter.install("wget") is True
    assert backend.calls == [["wget"]]


async def test_install_already_installed_is_success() -> None:
    """Test that AlreadyInstalledWarning from the backend is treated as success."""
    backend = MockBackend(exc=AlreadyInstalledWarning(package="wget"))
    adapter = BrewAdapter(backend, MockRunBrew())
    assert await adapter.install("wget") is True


async def test_install_command_error_is_failure() -> None:
    """Test that a BrewCommandError from the backend returns False."""
    backend = MockBackend(
        exc=BrewCommandError(command="brew install wget", returncode=1)
    )
    adapter = BrewAdapter(backend, MockRunBrew())
    assert await adapter.install("wget") is False


async def test_link_success_and_failure() -> None:
    """Test that link returns True on success and False when the runner raises."""
    run = MockRunBrew()
    adapter = BrewAdapter(MockBackend(), run)
    assert await adapter.link("wget") is True
    assert run.calls[-1] == ["link", "wget"]

    run_fail = MockRunBrew(fail_on={"link"})
    adapter = BrewAdapter(MockBackend(), run_fail)
    assert await adapter.link("wget") is False


async def test_post_install_success_and_failure() -> None:
    """Test that post_install returns True on success and False when the runner raises."""
    run = MockRunBrew()
    adapter = BrewAdapter(MockBackend(), run)
    assert await adapter.post_install("openssl@3") is True
    assert run.calls[-1] == ["postinstall", "openssl@3"]

    run_fail = MockRunBrew(fail_on={"postinstall"})
    adapter = BrewAdapter(MockBackend(), run_fail)
    assert await adapter.post_install("openssl@3") is False


@pytest.mark.parametrize(("upgrade", "verb"), [(False, "install"), (True, "upgrade")])
async def test_build_runs_brew_from_source(upgrade, verb) -> None:
    """Test that build asks brew for a source build, and False when brew fails."""
    run = MockRunBrew()
    adapter = BrewAdapter(MockBackend(), run)
    assert await adapter.build("wget", upgrade=upgrade) is True
    assert run.calls[-1] == [verb, "--build-from-source", "wget"]

    adapter = BrewAdapter(MockBackend(), MockRunBrew(fail_on={verb}))
    assert await adapter.build("wget", upgrade=upgrade) is False


async def test_fetch_source_runs_brew_fetch() -> None:
    """Test that fetch_source asks brew for the sources, and False when brew fails."""
    run = MockRunBrew()
    assert await BrewAdapter(MockBackend(), run).fetch_source("wget") is True
    assert run.calls == [["fetch", "--build-from-source", "wget"]]

    adapter = BrewAdapter(MockBackend(), MockRunBrew(fail_on={"fetch"}))
    assert await adapter.fetch_source("wget") is False


async def test_pinned_warning_from_backend_propagates() -> None:
    """Test that PinnedPackageWarning is not swallowed and propagates to the caller."""
    backend = MockBackend(exc=PinnedPackageWarning(package="wget"))
    adapter = BrewAdapter(backend, MockRunBrew())
    with pytest.raises(PinnedPackageWarning):
        await adapter.install("wget")


_CMAKE_SHA = "bce1d620fdce1d5aebe92ff9ae70d308165dc9d43984e6dd462760c9903295cf"
_SEQUOIA_TAGS = ("sequoia", "sonoma", "all")


class TestRepoBottle:
    """Tests for the bottle repo rung behind `get_formula`."""

    @pytest.fixture
    def catalog(self, tmp_path, fixture_text):
        """A catalog holding the fixture index, with cmake at 4.5.1 and no bottle.

        Args:
            tmp_path: Pytest-provided temporary directory.
            fixture_text: The fixture text data.

        Yields:
            The open catalog.
        """
        with Catalog(db_path=tmp_path / "c.db") as cat:
            load_repo_bottles(cat, fixture_text["index"].encode())
            yield cat

    @staticmethod
    def _formula(catalog, **overrides) -> None:
        """Write a single cmake formula row.

        Args:
            catalog: The catalog to write into.
            **overrides: Fields to override on the row.
        """
        row = formula_dict("cmake", version="4.5.1") | overrides
        catalog.write_formulae([row], [], [])

    async def test_repo_bottle_fills_a_formula_core_has_no_bottle_for(
        self, catalog
    ) -> None:
        """Test that a matching repo bottle becomes the row's bottle, with its tab."""
        self._formula(catalog)
        adapter = CatalogAdapter(catalog, MockCacheMgr(), repo_tags=_SEQUOIA_TAGS)

        fr = adapter.get_formula("cmake")

        assert fr is not None
        assert fr.bottle_url == (
            "https://ghcr.io/v2/rdawebb/brewery-bottles/cmake/blobs/sha256:"
            + _CMAKE_SHA
        )
        assert fr.bottle_sha256 == _CMAKE_SHA
        assert fr.bottle_cellar == ":any_skip_relocation"
        assert fr.repo_bottle  # So a failed pour builds or fails, never plain brew
        tab = adapter.repo_tab(_CMAKE_SHA)
        assert tab is not None
        assert tab.homebrew_version.startswith("7.0")

    @pytest.mark.parametrize(
        ("overrides", "tags"),
        [
            pytest.param({"version": "4.6.0"}, _SEQUOIA_TAGS, id="repo_lags"),
            pytest.param({"revision": 1}, _SEQUOIA_TAGS, id="revision_differs"),
            pytest.param({}, ("sonoma", "all"), id="host_older_than_tag"),
            pytest.param({}, (), id="repo_off"),
        ],
    )
    async def test_falls_through_without_a_usable_repo_bottle(
        self, catalog, overrides, tags
    ) -> None:
        """Test that the row keeps no bottle unless the repo has this exact build."""
        self._formula(catalog, **overrides)
        adapter = CatalogAdapter(catalog, MockCacheMgr(), repo_tags=tags)

        fr = adapter.get_formula("cmake")

        assert fr is not None
        assert fr.bottle_url is None
        assert not fr.repo_bottle
        assert adapter.repo_tab(_CMAKE_SHA) is None

    async def test_official_bottle_is_preferred(self, catalog) -> None:
        """Test that core's own bottle wins over the repo's."""
        official = "https://ghcr.io/v2/homebrew/core/cmake/blobs/sha256:abc"
        self._formula(catalog, bottle_url=official, bottle_sha256="abc")
        adapter = CatalogAdapter(catalog, MockCacheMgr(), repo_tags=_SEQUOIA_TAGS)

        fr = adapter.get_formula("cmake")

        assert fr is not None
        assert fr.bottle_url == official
        assert adapter.repo_tab(_CMAKE_SHA) is None

    @pytest.mark.parametrize(
        ("platform", "pending"),
        [
            (Platform("amd64", "macos", macos_major=15), {"cmake": "4.5.1"}),
            (Platform("arm64", "macos", macos_major=15), {}),
        ],
    )
    async def test_pending_bottles_are_what_the_repo_holds_another_version_of(
        self, catalog, monkeypatch, platform, pending
    ) -> None:
        """Test that a repo formula core has moved past is pending, on Intel only."""
        monkeypatch.setattr(pipeline, "current_platform", lambda: platform)
        settings = Settings(bottles=BottleSettings(repo_url="https://x"))
        monkeypatch.setattr(pipeline, "load_settings", lambda: settings)

        names = ["cmake", "zlib"]

        assert pipeline.pending_bottles(names, catalog=catalog) == pending

    @pytest.mark.parametrize(
        ("platform", "choice", "builds"),
        [
            (
                Platform("amd64", "macos", macos_major=15),
                "prompt",
                {"ninja": [], "zlib": ["libpc", "ninja", "re2c"]},
            ),
            (
                Platform("amd64", "macos", macos_major=15),
                "never",
                {"ninja": [], "zlib": ["libpc", "ninja", "re2c"]},
            ),
            (Platform("arm64", "macos", macos_major=15), "prompt", {}),
        ],
    )
    async def test_source_builds_lists_what_no_bottle_covers(
        self, catalog, monkeypatch, tmp_path, platform, choice, builds
    ) -> None:
        """Test that an Intel Mac lists builds whatever its setting, a repo bottle aside.

        Each comes with everything its build would pour: zlib's missing build dep ninja
        and ninja's runtime dep re2c, and installed pkgconf's missing libpc; ninja, with
        no bottle either, builds too.
        """
        (tmp_path / "INSTALL_RECEIPT.json").write_text("{}")
        catalog.write_formulae(
            [
                formula_dict("cmake", version="4.5.1"),  # Poured from the repo
                formula_dict("zlib"),
                formula_dict("ninja"),
                formula_dict("wget", bottle_url="https://x", bottle_sha256="abc"),
            ],
            [
                {"pkg": "zlib", "dep": "ninja", "kind": "build"},
                {"pkg": "zlib", "dep": "pkgconf", "kind": "build"},
                {"pkg": "ninja", "dep": "re2c", "kind": "runtime"},
                {"pkg": "pkgconf", "dep": "libpc", "kind": "runtime"},
            ],
            [],
        )
        monkeypatch.setattr(pipeline, "current_platform", lambda: platform)
        settings = Settings(
            bottles=BottleSettings(repo_url="https://x"),
            intel=IntelSettings(build_from_source=choice),
        )
        monkeypatch.setattr(pipeline, "load_settings", lambda: settings)

        names = ["cmake", "zlib", "wget", "unknown"]

        assert (
            pipeline.source_builds(
                names,
                catalog=catalog,
                cache_mgr=MockCacheMgr({"pkgconf": str(tmp_path)}),
            )
            == builds
        )
