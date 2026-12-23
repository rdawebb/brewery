"""Integration tests for the upgrade service over a real prefix."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import sys

import msgspec
import pytest
from _mocks import _NullSink, _RecordingProgress
from _repo_helpers import _provider_calls, zip_app
from _rows import cask_dict

import brewery.providers.cask_directives as directives
from brewery.core.locks import cask_lock
from brewery.core.models import PackageKind
from brewery.core.repo import Repository
from brewery.core.shell import BrewResult
from brewery.providers import brew as brew_mod
from brewery.providers import caskroom
from brewery.providers.downloader import Downloader
from brewery.providers.orchestrator import Outcome
from brewery.services import cask as cask_service
from brewery.services import upgrade as upgrade_service
from brewery.services.install import install_packages
from brewery.services.pin import pin_packages, unpin_packages
from brewery.services.upgrade import upgrade_packages


class TestUpgrade:
    """Tests for the upgrade service."""

    async def test_upgrade_all_targets_outdated(self, repo) -> None:
        """Test that an upgrade with no names targets the outdated set.

        act is the only outdated package, so it is the only one the pipeline reaches.
        """
        _upgraded, _current, _advisories, failures = await upgrade_packages(repo)
        assert [n for n, _ in failures] == ["act"]  # yazi is current, not targeted

    async def test_upgrade_named_package(self, repo) -> None:
        """Test that a named upgrade routes that package to the pipeline."""
        _upgraded, _current, _advisories, failures = await upgrade_packages(
            repo, ["act"]
        )
        assert [n for n, _ in failures] == ["act"]

    async def test_named_up_to_date_formula_is_not_repoured(
        self, repo, mock_brew
    ) -> None:
        """Test that naming a current formula reports it instead of re-pouring it.

        yazi is up to date, so it must never reach the pipeline or the provider.
        """
        upgraded, current, _advisories, failures = await upgrade_packages(
            repo, ["yazi"]
        )
        flat = [arg for call in _provider_calls(mock_brew, "upgrade") for arg in call]
        assert "yazi" not in flat
        assert upgraded == []
        assert failures == []
        assert [p.name for p in current] == ["yazi"]

    async def test_named_outdated_formula_still_upgrades(self, repo) -> None:
        """Test that the up-to-date filter leaves an outdated named target alone.

        The two are reported separately: yazi never reached the pipeline and is
        current, while act did and failed there
        """
        _upgraded, current, _advisories, failures = await upgrade_packages(
            repo, ["act", "yazi"]
        )
        assert [p.name for p in current] == ["yazi"]
        assert [n for n, _ in failures] == ["act"]

    async def test_upgrade_unknown_name_is_failure(self, repo) -> None:
        """Test that upgrading a non-installed name is reported as not found."""
        upgraded, _current, _advisories, failures = await upgrade_packages(
            repo, ["ripgrep"]
        )
        assert upgraded == []
        assert failures == [("ripgrep", "not found")]

    async def test_pinned_package_skipped_on_upgrade_all(self, repo) -> None:
        """Test that a pinned outdated package is skipped, not upgraded.

        Pinning act (which is outdated) should move it to advisories with a
        'pinned' reason and keep it out of the upgrade targets. A bulk upgrade
        skips pins without failing, matching `brew upgrade`.
        """
        assert pin_packages(repo, ["act"])[0] == ["act"]

        upgraded, _current, advisories, failures = await upgrade_packages(repo)
        assert ("act", "pinned - not upgraded") in advisories
        assert failures == []
        assert all(p.name != "act" for p in upgraded)

    async def test_pinned_named_package_skipped_on_upgrade(
        self, repo, mock_brew
    ) -> None:
        """Test that an explicitly named pinned package is refused, not upgraded.

        Naming a pinned package is an error, unlike skipping it in a bulk upgrade.
        """
        assert pin_packages(repo, ["act"])[0] == ["act"]

        upgraded, _current, _advisories, failures = await upgrade_packages(
            repo, ["act"]
        )
        assert ("act", "pinned - skipped") in failures
        assert all(p.name != "act" for p in upgraded)

        flat = [arg for call in _provider_calls(mock_brew, "upgrade") for arg in call]
        assert "act" not in flat

    async def test_unpinned_package_upgrades_again(self, repo) -> None:
        """Test that unpinning restores a package to the upgrade targets."""
        pin_packages(repo, ["act"])
        assert unpin_packages(repo, ["act"])[0] == ["act"]

        upgraded, _current, advisories, _failures = await upgrade_packages(repo)
        assert ("act", "pinned - not upgraded") not in advisories
        assert all(p.name != "act" for p in upgraded)

    async def test_kind_filter_limits_targets(self, repo, mock_brew) -> None:
        """Test that a kind filter restricts which providers are invoked.

        Upgrading with kind=CASK and no outdated casks should invoke no formula
        upgrade for the outdated formula act.
        """
        await upgrade_packages(repo, kind=PackageKind.CASK)
        flat = [arg for call in _provider_calls(mock_brew, "upgrade") for arg in call]
        assert "act" not in flat

    async def test_auto_updating_cask_needs_greedy_or_a_name(
        self, repo, mock_brew
    ) -> None:
        """Test that iina (outdated, auto_updates) is left alone by a bare upgrade.

        brew upgrades it with --greedy, or when named.
        """

        def _iina_upgrades() -> int:
            return sum("iina" in call for call in _provider_calls(mock_brew, "upgrade"))

        await upgrade_packages(repo, kind=PackageKind.CASK)
        assert _iina_upgrades() == 0

        await upgrade_packages(repo, kind=PackageKind.CASK, greedy=True)
        assert _iina_upgrades() == 1

        await upgrade_packages(repo, ["iina"])
        assert _iina_upgrades() == 2

    async def test_named_cask_missing_from_the_catalog_goes_to_brew(
        self, repo, brew, mock_brew
    ) -> None:
        """Test that a named cask the catalog doesn't know is left for brew to judge."""
        brew.cask("tapped", ["1.0"])

        await upgrade_packages(repo, ["tapped"])
        assert any("tapped" in call for call in _provider_calls(mock_brew, "upgrade"))

    async def test_brew_routed_cask_gets_a_row(self, repo, brew) -> None:
        """Test that a cask going straight to brew is shown, inside the display."""
        brew.cask("tapped", ["1.0"])
        progress = _RecordingProgress()

        await upgrade_packages(repo, ["tapped"], progress=progress)

        assert progress.events == [
            ("begin", 1),
            ("update", "tapped", "brew"),
            ("finish", "tapped", Outcome.BREW_UPGRADE.value),
            ("end",),
        ]

    async def test_formulae_upgrade_alongside_casks(
        self, repo, brew, mock_brew, monkeypatch
    ) -> None:
        """Test that a cask upgrades while the formula run is held."""
        brew.cask("tapped", ["1.0"])
        run_upgrade = upgrade_service.run_upgrade

        async def held_run_upgrade(*args, **kwargs):
            async with asyncio.timeout(5):  # Formulae first: tapped never upgrades
                while not _provider_calls(mock_brew, "upgrade"):
                    await asyncio.sleep(0.01)
            return await run_upgrade(*args, **kwargs)

        monkeypatch.setattr(upgrade_service, "run_upgrade", held_run_upgrade)

        await upgrade_packages(repo, ["act", "tapped"])

        assert _provider_calls(mock_brew, "upgrade") == [
            ("brew", "upgrade", "--cask", "tapped")
        ]

    async def test_a_brew_failure_doesnt_stop_the_next_cask(
        self, repo, brew, mock_brew, monkeypatch
    ) -> None:
        """Test that a cask brew fails on is reported, and the next still upgrades."""
        brew.cask("bad", ["1.0"])
        brew.cask("good", ["1.0"])

        async def run_brew(args, *, output, check):
            mock_brew.append(("brew", *args))
            if "bad" in args:
                return BrewResult("", "Error: sudo: a password is required\n", 1)
            return BrewResult("", "", 0)

        monkeypatch.setattr(brew_mod, "run_brew", run_brew)
        progress = _RecordingProgress()

        _, _, _, failures = await upgrade_packages(
            repo, ["bad", "good"], progress=progress
        )

        assert failures == [("bad", "Error: sudo: a password is required")]
        assert ("brew", "upgrade", "--cask", "good") in mock_brew
        assert ("finish", "bad", Outcome.FAILED.value) in progress.events
        assert ("finish", "good", Outcome.BREW_UPGRADE.value) in progress.events

    async def test_native_upgrade_bumps_version_and_retains_old(
        self, brew, empty_catalog, monkeypatch
    ) -> None:
        """Test that a native upgrade links the new version and keeps the old as a stamped stale keg."""
        from pathlib import Path

        import brewery.providers.orchestrator as orch_mod
        import brewery.providers.pipeline as install_svc
        from brewery.core import config
        from brewery.core.shell import BrewResult
        from brewery.providers.manifest import BottleTabInfo

        # Installed state: wget 1.0, opt -> 1.0, minimal receipt
        brew.formula(
            "wget",
            "1.0",
            receipt={
                "source": {"tap": "homebrew/core"},
                "runtime_dependencies": [],
                "installed_on_request": True,
            },
            link_opt=True,
        )
        monkeypatch.setattr(config, "_env_cache", brew.env)

        # Catalog: wget 2.0 WITH bottle fields
        empty_catalog.write_formulae(
            [
                {
                    "name": "wget",
                    "desc": None,
                    "homepage": None,
                    "tap": "homebrew/core",
                    "version": "2.0",
                    "revision": 0,
                    "version_scheme": 0,
                    "keg_only": 0,
                    "has_service": 0,
                    "post_install": 0,
                    "post_install_steps": None,
                    "bottle_url": "https://ghcr.io/v2/homebrew/core/wget/blobs/sha256:dead",
                    "bottle_sha256": "d" * 64,
                    "bottle_cellar": ":any_skip_relocation",
                    "bottle_rebuild": 0,
                    "deprecated": 1,
                    "disabled": 0,
                    "status_reason": None,
                    "replacement": None,
                    "disable_date": None,
                }
            ],
            [],
            [],
        )

        # The keg the mocked download+extract hands back.
        staged = brew.prefix.parent / "staged_wget"
        (staged / "bin").mkdir(parents=True)
        (staged / "bin" / "wget").write_text("v2")

        class MockDownloader:
            def __init__(self, cache_dir, client):  # build_orchestrator's call shape
                """Initialise the mock downloader with a cache directory and client."""

            async def fetch(self, ref, *, on_progress=None) -> Path:
                """Return a mock Path for the wget tarball.

                Args:
                    ref: The reference to fetch (unused).
                    on_progress: Optional progress callback (unused).

                Returns:
                    A Path object pointing to the fake wget tarball.
                """
                return Path("/fake/wget.tar.gz")

        async def mock_tab(
            client, *, name, version, bottle_sha256, revision, rebuild
        ) -> BottleTabInfo:
            """Return a mock BottleTabInfo for the wget package.

            Args:
                name: The package name.
                version: The package version.
                bottle_sha256: The SHA-256 hash of the bottle.
                revision: The revision number.
                rebuild: Whether the bottle needs to be rebuilt.

            Returns:
                A BottleTabInfo object with mock data for the wget package.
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

        monkeypatch.setattr(install_svc, "Downloader", MockDownloader)
        monkeypatch.setattr(install_svc, "fetch_bottle_tab", mock_tab)
        monkeypatch.setattr(
            orch_mod, "extract_bottle", lambda bp, st, *, sink=None: staged
        )
        monkeypatch.setattr(orch_mod, "StreamRelocator", lambda **kw: _NullSink())

        # Defensive: a stray fallback must never reach the real brew binary
        async def no_brew(args, *, output=None, check=None):
            """Raise an exception to ensure no real brew call is made.

            Args:
                args: The command-line arguments for the brew call.
                output: The output file path (unused).
                check: Whether to raise an exception on non-zero return code (unused).

            Returns:
                A BrewResult object with empty stdout/stderr and returncode 0.
            """
            return BrewResult(stdout="", stderr="", returncode=0)

        monkeypatch.setattr("brewery.providers.brew.run_brew", no_brew)

        repo = Repository(catalog=empty_catalog)
        caveats: list[tuple[str, str]] = []
        upgraded, current, _advisories, failures = await upgrade_packages(
            repo, ["wget"], caveats=caveats
        )
        assert caveats == [("wget", "is deprecated by Homebrew")]

        # Version bump reported, and reported once: a keg that moved is upgraded,
        # never also up-to-date
        assert [p.name for p in upgraded] == ["wget"]
        assert upgraded[0].versions[0] == "2.0"
        assert current == []
        assert failures == []

        # New keg linked; opt and the prefix link point at 2.0
        new = brew.cellar / "wget" / "2.0"
        assert new.exists()
        assert Path((brew.prefix / "opt" / "wget").resolve()) == new
        assert Path((brew.prefix / "bin" / "wget").resolve()) == new / "bin" / "wget"

        # Old keg retained as a stale version and stamped for cleanup
        old = brew.cellar / "wget" / "1.0"
        assert old.exists()
        sidecar = msgspec.json.decode((old / ".brewery_replaced.json").read_bytes())
        assert sidecar["replaced_by"] == "2.0"

        # The rescan resolves the active version to 2.0 (1.0 is now a stale version)
        pkg = next(p for p in repo.get_all_installed() if p.name == "wget")
        assert pkg.versions[0] == "2.0"


@pytest.mark.skipif(sys.platform != "darwin", reason="native casks are macOS-only")
class TestUpgradeCasks:
    """Tests for upgrading casks natively, from a native install."""

    @pytest.fixture
    def foo(self, repo, mock_env, tmp_path, monkeypatch):
        """Write `foo` to the catalog: an app and a binary in it, into a temp appdir.

        Args:
            repo: The repository fixture.
            mock_env: The mock environment fixture.
            tmp_path: The pytest tmp_path fixture.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            A callable taking the version, its download's sha256 and extra stanzas.
        """
        monkeypatch.setenv("HOMEBREW_CASK_OPTS", f"--appdir={tmp_path / 'apps'}")
        monkeypatch.setattr(directives, "_running_apps", list)  # Nothing to quit

        def write(version: str, sha: str, *stanzas: dict) -> None:
            artifacts = [
                {"app": ["Foo.app"]},
                {"binary": ["$APPDIR/Foo.app/Contents/MacOS/foo"]},
                *stanzas,
            ]
            repo.catalog.write_casks(
                [
                    cask_dict(
                        "foo",
                        version=version,
                        url="https://example.org/foo.zip",
                        sha256=sha,
                        artifacts=msgspec.json.encode(artifacts),
                    )
                ]
            )

        return write

    @staticmethod
    def _staged(env) -> list[str]:
        """The names in foo's Caskroom dir."""
        return sorted(p.name for p in (env.caskroom / "foo").iterdir())

    @staticmethod
    def _version(env) -> str:
        """The version foo's receipt records."""
        receipt = env.caskroom / "foo" / ".metadata" / "INSTALL_RECEIPT.json"
        data = msgspec.json.decode(receipt.read_bytes())

        return data["source"]["version"]

    async def test_native_upgrade(
        self, repo, mock_brew, mock_env, foo, tmp_path, monkeypatch
    ) -> None:
        """Test that the new version replaces the old in the same app dir, without brew."""
        signalled: list[list[str]] = []
        monkeypatch.setitem(directives._RUNNERS, "signal", signalled.append)
        foo(
            "1.0",
            zip_app(tmp_path, mock_env.bottle_cache, "v1"),
            {"uninstall": [{"signal": ["TERM", "org.example.foo"]}]},
        )
        await install_packages(repo, ["foo"], kind=PackageKind.CASK)
        app = tmp_path / "apps" / "Foo.app"
        inode = app.stat().st_ino
        foo("2.0", zip_app(tmp_path, mock_env.bottle_cache, "v2"))

        upgraded, _current, _advisories, failures = await upgrade_packages(
            repo, ["foo"]
        )

        assert ([p.name for p in upgraded], failures) == (["foo"], [])
        assert _provider_calls(mock_brew, "upgrade") == []
        assert app.stat().st_ino == inode  # Emptied and refilled, not replaced
        assert (app / "Contents" / "MacOS" / "foo").read_text() == "v2"
        link = mock_env.prefix / "bin" / "foo"
        assert link.resolve() == (app / "Contents" / "MacOS" / "foo").resolve()
        assert self._staged(mock_env) == [".metadata", "2.0"]
        assert self._version(mock_env) == "2.0"
        assert signalled == []  # Only `on_upgrade` signals on upgrade

    async def test_unmet_requirement_fails_without_brew(
        self, repo, mock_brew, mock_env, foo, tmp_path
    ) -> None:
        """Test that a new version the host can't run fails at once, leaving the old."""
        foo("1.0", zip_app(tmp_path, mock_env.bottle_cache, "v1"))
        await install_packages(repo, ["foo"], kind=PackageKind.CASK)
        repo.catalog.write_casks(
            [
                cask_dict(
                    "foo",
                    version="2.0",
                    url="https://example.org/foo.zip",
                    depends_on=msgspec.json.encode({"macos": {">=": ["99"]}}),
                    artifacts=msgspec.json.encode([{"app": ["Foo.app"]}]),
                )
            ]
        )

        *_, failures = await upgrade_packages(repo, ["foo"])

        assert failures == [("foo", "needs macOS >= 99")]
        assert _provider_calls(mock_brew, "upgrade") == []
        assert self._version(mock_env) == "1.0"

    @pytest.mark.parametrize("same_signer", [True, False])
    async def test_approval_carries_over_when_the_signer_is_the_same(
        self, repo, mock_env, foo, tmp_path, monkeypatch, same_signer
    ) -> None:
        """Test that an approved app's upgrade is approved too, unless its signer changed."""
        foo("1.0", zip_app(tmp_path, mock_env.bottle_cache, "v1"))
        await install_packages(repo, ["foo"], kind=PackageKind.CASK)
        app = tmp_path / "apps" / "Foo.app"
        caskroom._set_xattr(app, caskroom.QUARANTINE, "01c1;1;Homebrew Cask;")
        monkeypatch.setattr(caskroom, "_signer", lambda app: "identifier foo")
        monkeypatch.setattr(caskroom, "_signed_by", lambda app, req: same_signer)
        foo("2.0", zip_app(tmp_path, mock_env.bottle_cache, "v2"))

        await upgrade_packages(repo, ["foo"])

        for path in (app, app / "Contents" / "MacOS" / "foo"):
            flags = caskroom._get_xattr(path, caskroom.QUARANTINE).split(";")[0]
            assert bool(int(flags, 16) & caskroom.USER_APPROVED) is same_signer

    async def test_failed_upgrade_restores_the_old_version(
        self, repo, mock_brew, mock_env, foo, tmp_path, monkeypatch
    ) -> None:
        """Test that a failed install puts the old version back, reopens it, and hands it to brew."""
        foo("1.0", zip_app(tmp_path, mock_env.bottle_cache, "v1"))
        await install_packages(repo, ["foo"], kind=PackageKind.CASK)
        reopened = []
        monkeypatch.setattr(
            caskroom, "run_directives", lambda *a, **kw: ["org.example.foo"]
        )
        monkeypatch.setattr(
            caskroom, "reopen", lambda ids, apps: reopened.append((ids, apps))
        )
        taken = mock_env.prefix / "bin" / "bar"
        taken.write_text("")
        foo(
            "2.0",
            zip_app(tmp_path, mock_env.bottle_cache, "v2"),
            {"binary": ["$APPDIR/Foo.app/Contents/MacOS/foo", {"target": "bar"}]},
        )

        await upgrade_packages(repo, ["foo"])

        assert ("brew", "upgrade", "--cask", "foo") in mock_brew
        app = tmp_path / "apps" / "Foo.app"
        assert (app / "Contents" / "MacOS" / "foo").read_text() == "v1"
        assert (mock_env.prefix / "bin" / "foo").resolve().is_relative_to(app.resolve())
        assert not taken.is_symlink()
        assert self._staged(mock_env) == [".metadata", "1.0"]
        assert (mock_env.caskroom / "foo" / "1.0" / "Foo.app").is_symlink()
        assert self._version(mock_env) == "1.0"
        assert reopened == [(["org.example.foo"], [app])]

    async def test_failed_native_upgrade_finishes_after_brew(
        self, repo, mock_brew, mock_env, foo, tmp_path, monkeypatch
    ) -> None:
        """Test that a cask whose native upgrade fails is finished by its brew call."""
        foo("1.0", zip_app(tmp_path, mock_env.bottle_cache, "v1"))
        await install_packages(repo, ["foo"], kind=PackageKind.CASK)
        foo("2.0", zip_app(tmp_path, mock_env.bottle_cache, "v2"))

        def fail(*args, **kwargs) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(cask_service, "upgrade_cask", fail)
        progress = _RecordingProgress()
        progress.events = mock_brew  # One log, so the finish's place among brew's calls

        await upgrade_packages(repo, ["foo"], progress=progress)

        upgraded = mock_brew.index(("brew", "upgrade", "--cask", "foo"))
        assert mock_brew.index(("finish", "foo", Outcome.BREW_UPGRADE.value)) > upgraded

    @pytest.mark.parametrize(
        ("stanzas", "calls"), [([{"pkg": ["Foo.pkg"]}], 1), ([], 0)]
    )
    async def test_sudo_is_asked_for_once_up_front(
        self, repo, mock_env, foo, tmp_path, sudo_validations, stanzas, calls
    ) -> None:
        """Test that an upgrade to a pkg asks for sudo once, and an app's not at all."""
        foo("1.0", zip_app(tmp_path, mock_env.bottle_cache, "v1"))
        await install_packages(repo, ["foo"], kind=PackageKind.CASK)
        foo("2.0", zip_app(tmp_path, mock_env.bottle_cache, "v2"), *stanzas)

        await upgrade_packages(repo, ["foo"])

        assert len(sudo_validations) == calls

    async def test_locked_cask_is_reported_not_current(
        self, repo, mock_brew, mock_env, foo, tmp_path
    ) -> None:
        """Test that a locked cask is left on its version, reported as locked."""
        foo("1.0", zip_app(tmp_path, mock_env.bottle_cache, "v1"))
        await install_packages(repo, ["foo"], kind=PackageKind.CASK)
        foo("2.0", zip_app(tmp_path, mock_env.bottle_cache, "v2"))

        with cask_lock("foo", prefix=mock_env.prefix):
            upgraded, current, _, failures = await upgrade_packages(repo, ["foo"])

        assert (upgraded, current) == ([], [])
        assert [(n, "locked" in why) for n, why in failures] == [("foo", True)]
        assert _provider_calls(mock_brew, "upgrade") == []
        assert self._version(mock_env) == "1.0"

    async def test_no_check_download_is_fetched_again(
        self, repo, mock_env, foo, tmp_path, monkeypatch
    ) -> None:
        """Test that a cached `no_check` download, keyed by URL, isn't reused."""
        v1 = mock_env.bottle_cache / zip_app(tmp_path, mock_env.bottle_cache, "v1")
        foo("1.0", v1.name)
        await install_packages(repo, ["foo"], kind=PackageKind.CASK)
        v2 = mock_env.bottle_cache / zip_app(tmp_path, mock_env.bottle_cache, "v2")
        by_url = hashlib.sha256(b"https://example.org/foo.zip").hexdigest()
        shutil.copy(v1, mock_env.bottle_cache / by_url)  # The stale download

        async def download(self, ref, dest, on_progress):
            shutil.copy(v2, dest)
            return dest

        monkeypatch.setattr(Downloader, "_download", download)
        foo("2.0", "no_check")

        await upgrade_packages(repo, ["foo"])

        app = tmp_path / "apps" / "Foo.app"
        assert (app / "Contents" / "MacOS" / "foo").read_text() == "v2"
