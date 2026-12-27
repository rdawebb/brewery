"""Integration tests for the install service over a real prefix."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import io
import json
import os
import sys
import threading
import zipfile

import msgspec
import pytest
from _mocks import _NullSink, _RecordingProgress
from _repo_helpers import _add_alias, _provider_calls, tgz_app
from _rows import cask_dict, formula_dict

import brewery.services.cask as cask_service
from brewery.core.catalog.parser import load_repo_bottles
from brewery.core.errors import BrewTimeoutError, DownloadError
from brewery.core.host import Platform
from brewery.core.locks import lock_path
from brewery.core.models import PackageKind
from brewery.core.repo import Repository
from brewery.core.shell import BrewResult
from brewery.providers import brew as brew_mod
from brewery.providers import pipeline
from brewery.providers.orchestrator import Outcome
from brewery.services.install import install_packages


class TestInstall:
    """Tests for the install service."""

    async def test_unbottled_formula_is_not_handed_to_brew(
        self, repo, mock_brew
    ) -> None:
        """Test that a formula with no bottle here fails instead of reaching brew."""
        _installed, failures = await install_packages(
            repo, ["ripgrep"], kind=PackageKind.FORMULA
        )
        assert _provider_calls(mock_brew, "install") == []
        [(name, reason)] = failures
        assert name == "ripgrep"
        assert reason.startswith("no bottle for ")

    async def test_install_reports_present_package_as_installed(self, repo) -> None:
        """Test that a package present on the mock fs is reported installed.

        yazi already exists in the mock Cellar, so after the (mocked) install and
        re-scan it is found and returned.
        """
        installed, failures = await install_packages(
            repo, ["yazi"], kind=PackageKind.FORMULA
        )
        assert [p.name for p in installed] == ["yazi"]
        assert failures == []

    async def test_install_reports_absent_package_as_failure(self, repo) -> None:
        """Test that a package absent from the fs after install is a failure.

        The mock does not create the keg, so a never-installed name re-scans as
        missing and is reported as a failure rather than a success.
        """
        installed, failures = await install_packages(
            repo, ["ripgrep"], kind=PackageKind.FORMULA
        )
        assert installed == []
        assert [n for n, _ in failures] == ["ripgrep"]

    async def test_install_appearing_package_is_detected(self, repo, mock_env) -> None:
        """Test that a keg created during install is detected on re-scan.

        Simulating brew creating the keg (plus a receipt) makes the package show
        up after invalidation, exercising the cache-invalidate-then-rescan path.
        """
        import msgspec

        keg = mock_env.cellar / "ripgrep" / "14.1.0"
        keg.mkdir(parents=True)
        (keg / "INSTALL_RECEIPT.json").write_bytes(
            msgspec.json.encode({"source": {"tap": "homebrew/core"}})
        )
        installed, failures = await install_packages(
            repo, ["ripgrep"], kind=PackageKind.FORMULA
        )
        assert [p.name for p in installed] == ["ripgrep"]
        assert failures == []

    async def test_install_via_alias_verified_by_canonical_name(self, repo) -> None:
        """Test that an installed alias verifies against its canonical name.

        Requesting "yazi-cli" (an alias for the present "yazi") must report the
        canonical package as installed.
        """
        _add_alias(repo.catalog, "yazi-cli", "yazi")
        installed, failures = await install_packages(
            repo, ["yazi-cli"], kind=PackageKind.FORMULA
        )
        assert [p.name for p in installed] == ["yazi"]
        assert failures == []


class TestPostInstall:
    """Tests for running a poured formula's post-install hook."""

    async def test_known_steps_run_without_brew(
        self, brew, empty_catalog, monkeypatch
    ) -> None:
        """Test that a pour's declarative hook runs natively, with no `brew` call.

        It writes under the real prefix, through `var` and `pkgetc`, with the
        formula's tokens filled in.
        """
        from pathlib import Path

        import brewery.providers.orchestrator as orch_mod
        import brewery.services.install as install_mod
        from brewery.core import config
        from brewery.providers.manifest import BottleTabInfo

        monkeypatch.setattr(config, "_env_cache", brew.env)
        steps = [
            {"type": "mkdir_p", "path": {"base": "var", "path": "hooked/run"}},
            {
                "type": "write",
                "path": {"base": "pkgetc", "path": "hooked.conf"},
                "content": "{{formula_name}} {{version.major_minor}} {{prefix}}",
            },
        ]
        empty_catalog.write_formulae(
            [
                formula_dict(
                    "hooked",
                    version="2.1.0",
                    post_install=1,
                    post_install_steps=msgspec.json.encode(steps).decode(),
                    bottle_url="https://ghcr.io/v2/homebrew/core/hooked/blobs/sha256:d",
                    bottle_sha256="d" * 64,
                    bottle_cellar=":any_skip_relocation",
                )
            ],
            [],
            [],
        )

        staged = brew.prefix.parent / "staged_hooked"
        (staged / "bin").mkdir(parents=True)
        (staged / "bin" / "hooked").write_text("bin")

        class Downloader:
            """Hands back a bottle path; extraction is patched to `staged`."""

            def __init__(self, cache_dir, client) -> None:
                """Accept the pipeline's arguments.

                Args:
                    cache_dir: Unused.
                    client: Unused.
                """

            async def fetch(self, ref, *, on_progress=None) -> Path:
                """Return a placeholder bottle path.

                Args:
                    ref: Unused.
                    on_progress: Unused.

                Returns:
                    The path.
                """
                return Path("/fake/hooked.tar.gz")

        async def tab(client, **kw) -> BottleTabInfo:
            """Return a minimal tab.

            Args:
                client: Unused.
                **kw: Unused.

            Returns:
                The tab.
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

        brew_calls: list[list[str]] = []

        async def run_brew(args, **kw) -> BrewResult:
            """Record a brew call.

            Args:
                args: The brew arguments.
                **kw: Unused.

            Returns:
                A successful result.
            """
            brew_calls.append(args)
            return BrewResult(stdout="", stderr="", returncode=0)

        monkeypatch.setattr(pipeline, "Downloader", Downloader)
        monkeypatch.setattr(pipeline, "fetch_bottle_tab", tab)
        monkeypatch.setattr(
            orch_mod, "extract_bottle", lambda bp, st, *, sink=None: staged
        )
        monkeypatch.setattr(orch_mod, "StreamRelocator", lambda **kw: _NullSink())
        monkeypatch.setattr(install_mod, "run_brew", run_brew)

        installed, failures = await install_packages(
            Repository(catalog=empty_catalog), ["hooked"], kind=PackageKind.FORMULA
        )

        assert [p.name for p in installed] == ["hooked"]
        assert failures == []
        assert brew_calls == []
        assert (brew.prefix / "var" / "hooked" / "run").is_dir()
        keg = brew.cellar / "hooked" / "2.1.0"
        conf = brew.prefix / "etc" / "hooked" / "hooked.conf"
        assert conf.read_text() == f"hooked 2.1 {keg}"


class TestInstallFromBottleRepo:
    """Tests for the bottle repo rung on an Intel Mac."""

    async def test_unbottled_formula_pours_the_repo_bottle(
        self, repo, mock_brew, fixture_json, monkeypatch
    ) -> None:
        """Test that the repo's blob is fetched and its tab read from the index."""
        fr = repo.catalog.get_formula("ripgrep")
        assert fr is not None and fr.bottle_url is None
        index = fixture_json["index"]
        index["bottles"] = {
            "ripgrep": index["bottles"]["cmake"] | {"version": fr.version}
        }
        load_repo_bottles(repo.catalog, msgspec.json.encode(index))
        monkeypatch.setattr(
            pipeline, "current_platform", lambda: Platform("amd64", "macos", 15)
        )

        urls: list[str] = []
        tabs: list[str] = []

        class Offline:
            """Records the bottle asked for, then fails so brew takes over."""

            def __init__(self, cache_dir, client) -> None:
                """Accept the pipeline's arguments.

                Args:
                    cache_dir: Unused.
                    client: Unused.
                """

            async def fetch(self, ref, *, on_progress=None):
                """Record the URL and fail the download.

                Args:
                    ref: The bottle reference.
                    on_progress: Unused.

                Raises:
                    DownloadError: Always.
                """
                urls.append(ref.url)
                raise DownloadError("offline", name=ref.name, url=ref.url)

        async def ghcr_tab(client, *, name, **kw):
            """Record a tab fetched from core's GHCR, which a repo bottle never needs.

            Args:
                client: Unused.
                name: The formula name.
                **kw: Unused.

            Raises:
                AssertionError: Always.
            """
            tabs.append(name)
            raise AssertionError("repo bottle's tab fetched from GHCR")

        monkeypatch.setattr(pipeline, "Downloader", Offline)
        monkeypatch.setattr(pipeline, "fetch_bottle_tab", ghcr_tab)

        _installed, failures = await install_packages(
            repo, ["ripgrep"], kind=PackageKind.FORMULA
        )

        assert urls == [
            "https://ghcr.io/v2/rdawebb/brewery-bottles/cmake/blobs/sha256:"
            + index["bottles"]["ripgrep"]["sha256"]
        ]
        assert tabs == []
        # A failed repo download must not reach a plain `brew install`, which
        # would build unasked; building is off by default
        assert not _provider_calls(mock_brew, "install")
        assert any(
            n == "ripgrep"
            and "bottle download failed" in r
            and "intel.build_from_source always" in r
            for n, r in failures
        )


class TestInstallCasksViaBrew:
    """Tests for casks brewery hands to brew, one call each, inside the display."""

    @staticmethod
    def _brew_says(monkeypatch, mock_brew, replies: dict[str, BrewResult]) -> None:
        """Have brew reply to a cask with its `replies` entry, and succeed otherwise."""

        async def run_brew(args, *, output, check) -> BrewResult:
            mock_brew.append(("brew", *args))
            return replies.get(args[-1], BrewResult("", "", 0))

        monkeypatch.setattr(brew_mod, "run_brew", run_brew)

    async def test_brew_routed_cask_gets_a_row(self, repo) -> None:
        """Test that a cask going straight to brew is shown, inside the display."""
        progress = _RecordingProgress()

        await install_packages(
            repo, ["tapped"], kind=PackageKind.CASK, progress=progress
        )

        assert progress.events == [
            ("begin", 1),
            ("update", "tapped", "brew"),
            ("finish", "tapped", Outcome.BREW_INSTALL.value),
            ("end",),
        ]

    async def test_a_brew_failure_doesnt_stop_the_next_cask(
        self, repo, mock_brew, monkeypatch
    ) -> None:
        """Test that a cask brew fails on is reported, and the next is still installed."""
        self._brew_says(
            monkeypatch,
            mock_brew,
            {"bad": BrewResult("", "Error: sudo: a password is required\n", 1)},
        )
        progress = _RecordingProgress()

        _, failures = await install_packages(
            repo, ["bad", "good"], kind=PackageKind.CASK, progress=progress
        )

        assert ("bad", "Error: sudo: a password is required") in failures
        assert ("brew", "install", "--cask", "good") in mock_brew
        assert ("finish", "bad", Outcome.FAILED.value) in progress.events
        assert ("finish", "good", Outcome.BREW_INSTALL.value) in progress.events

    async def test_a_brew_timeout_doesnt_stop_the_next_cask(
        self, repo, mock_brew, monkeypatch
    ) -> None:
        """Test that a cask brew times out on is reported, and the next still installed."""

        async def run_brew(args, *, output, check) -> BrewResult:
            mock_brew.append(("brew", *args))
            if args[-1] == "slow":
                raise BrewTimeoutError(timeout=1)
            return BrewResult("", "", 0)

        monkeypatch.setattr(brew_mod, "run_brew", run_brew)

        _, failures = await install_packages(
            repo, ["slow", "good"], kind=PackageKind.CASK
        )

        assert ("slow", "Brew command timed out after 1s") in failures
        assert ("brew", "install", "--cask", "good") in mock_brew

    async def test_already_installed_is_success(
        self, repo, mock_brew, monkeypatch
    ) -> None:
        """Test that brew finding a cask already installed counts as installed."""
        self._brew_says(
            monkeypatch,
            mock_brew,
            {
                "tapped": BrewResult(
                    "", "Warning: Cask 'tapped' is already installed.", 1
                )
            },
        )
        progress = _RecordingProgress()

        await install_packages(
            repo, ["tapped"], kind=PackageKind.CASK, progress=progress
        )

        assert ("finish", "tapped", Outcome.BREW_INSTALL.value) in progress.events


@pytest.mark.skipif(sys.platform != "darwin", reason="native casks are macOS-only")
class TestInstallCasks:
    """Tests for routing casks between the native installer and brew."""

    @pytest.fixture
    def appdir(self, tmp_path, monkeypatch):
        """Point brew's appdir away from /Applications, as HOMEBREW_CASK_OPTS can.

        Args:
            tmp_path: The pytest tmp_path fixture.
            monkeypatch: The pytest monkeypatch fixture.

        Returns:
            The temporary appdir.
        """
        monkeypatch.setenv("HOMEBREW_CASK_OPTS", f"--appdir={tmp_path / 'apps'}")
        return tmp_path / "apps"

    @pytest.fixture
    def casks(self, repo, mock_env, appdir):
        """Catalog casks over one cached tarball: `name` -> its depends_on and artifacts.

        Args:
            repo: The repository fixture.
            mock_env: The mock environment fixture.
            appdir: The temporary appdir fixture.

        Returns:
            A callable writing `{token: (depends_on, artifacts)}` to the catalog.
        """
        sha = tgz_app(mock_env.bottle_cache)

        def write(spec: dict) -> None:
            repo.catalog.write_casks(
                [
                    cask_dict(
                        token,
                        version="1.0",
                        url=f"https://example.org/{token}.tar.gz",
                        sha256=sha,
                        depends_on=json.dumps(deps) if deps else None,
                        artifacts=json.dumps(artifacts),
                    )
                    for token, (deps, artifacts) in spec.items()
                ]
            )

        return write

    @staticmethod
    def _receipt(env, token) -> dict:
        """Read a cask's install receipt."""
        return json.loads(
            (env.caskroom / token / ".metadata" / "INSTALL_RECEIPT.json").read_text()
        )

    async def test_native_cask_skips_brew(
        self, repo, mock_brew, mock_env, casks, appdir
    ) -> None:
        """Test that a simple cask is installed natively, honouring --appdir."""
        casks({"foo": (None, [{"app": ["Foo.app"]}])})

        installed, failures = await install_packages(
            repo, ["foo"], kind=PackageKind.CASK
        )

        assert ([p.name for p in installed], failures) == (["foo"], [])
        assert _provider_calls(mock_brew, "install") == []
        assert (appdir / "Foo.app" / "Contents" / "MacOS" / "foo").is_file()
        config = json.loads(
            (mock_env.caskroom / "foo" / ".metadata" / "config.json").read_text()
        )
        assert config["env"] == {"appdir": str(appdir)}
        assert self._receipt(mock_env, "foo")["installed_on_request"] is True

    async def test_manual_installer_is_noted(
        self, repo, mock_brew, mock_env, casks
    ) -> None:
        """Test that a native `installer manual` tells the user how to finish."""
        casks({"foo": (None, [{"installer": [{"manual": "Foo.app"}]}])})

        caveats: list[tuple[str, str]] = []
        installed, _ = await install_packages(
            repo, ["foo"], kind=PackageKind.CASK, caveats=caveats
        )

        assert [p.name for p in installed] == ["foo"]
        assert _provider_calls(mock_brew, "install") == []
        app = mock_env.caskroom / "foo" / "1.0" / "Foo.app"
        ((token, text),) = caveats
        assert token == "foo"
        assert text.endswith(f"open {app}")

    async def test_unflagged_names_route_by_catalog(
        self, repo, mock_brew, casks
    ) -> None:
        """Test that with no kind, a formula goes to the pipeline and a cask to casks."""
        casks({"foo": (None, [{"app": ["Foo.app"]}])})

        installed, failures = await install_packages(repo, ["yazi", "foo"])

        assert (sorted(p.name for p in installed), failures) == (["foo", "yazi"], [])
        assert _provider_calls(mock_brew, "install") == []

    async def test_unflagged_formulae_install_alongside_casks(
        self, repo, casks, monkeypatch
    ) -> None:
        """Test that a cask needing no formula installs while the formula run is held."""
        casks({"foo": (None, [{"app": ["Foo.app"]}])})
        staged, loop = asyncio.Event(), asyncio.get_running_loop()
        stage, run_install = cask_service.stage, cask_service.run_install

        def recording_stage(row, *args, **kwargs):
            loop.call_soon_threadsafe(staged.set)  # Staging runs in a worker thread
            return stage(row, *args, **kwargs)

        async def held_run_install(*args, **kwargs):
            async with asyncio.timeout(5):  # Formulae first: foo never stages
                await staged.wait()
            return await run_install(*args, **kwargs)

        monkeypatch.setattr(cask_service, "stage", recording_stage)
        monkeypatch.setattr(cask_service, "run_install", held_run_install)

        installed, failures = await install_packages(repo, ["yazi", "foo"])

        assert (sorted(p.name for p in installed), failures) == (["foo", "yazi"], [])

    async def test_downloads_overlap_before_installs(
        self, repo, mock_brew, casks, monkeypatch
    ) -> None:
        """Test that every native cask's download starts before the first one stages."""
        casks(
            {
                "foo": (None, [{"app": ["Foo.app"]}]),
                "bar": (None, [{"binary": ["Foo.app/Contents/MacOS/foo"]}]),
            }
        )
        calls: list[tuple[str, str]] = []
        fetch, stage = cask_service.Downloader.fetch, cask_service.stage

        async def recording_fetch(self, ref, **kwargs):
            calls.append(("fetch", ref.name))
            return await fetch(self, ref, **kwargs)

        def recording_stage(row, *args, **kwargs):
            calls.append(("stage", row.token))
            return stage(row, *args, **kwargs)

        monkeypatch.setattr(cask_service.Downloader, "fetch", recording_fetch)
        monkeypatch.setattr(cask_service, "stage", recording_stage)

        await install_packages(repo, ["foo", "bar"], kind=PackageKind.CASK)

        assert _provider_calls(mock_brew, "install") == []
        assert calls == [
            ("fetch", "foo"),
            ("fetch", "bar"),
            ("stage", "foo"),
            ("stage", "bar"),
        ]

    async def test_slow_download_doesnt_hold_up_the_next_install(
        self, repo, mock_brew, casks, monkeypatch
    ) -> None:
        """Test that a cask installs as its download lands, not behind an earlier one."""
        casks(
            {
                "foo": (None, [{"app": ["Foo.app"]}]),
                "bar": (None, [{"binary": ["Foo.app/Contents/MacOS/foo"]}]),
            }
        )
        bar_staged, loop = asyncio.Event(), asyncio.get_running_loop()
        fetch, stage = cask_service.Downloader.fetch, cask_service.stage

        async def slow_foo_fetch(self, ref, **kwargs):
            if ref.name == "foo":
                async with asyncio.timeout(5):  # In order: bar waits behind foo
                    await bar_staged.wait()
            return await fetch(self, ref, **kwargs)

        def recording_stage(row, *args, **kwargs):
            if row.token == "bar":
                loop.call_soon_threadsafe(bar_staged.set)  # A worker thread
            return stage(row, *args, **kwargs)

        monkeypatch.setattr(cask_service.Downloader, "fetch", slow_foo_fetch)
        monkeypatch.setattr(cask_service, "stage", recording_stage)

        installed, failures = await install_packages(
            repo, ["foo", "bar"], kind=PackageKind.CASK
        )

        assert (sorted(p.name for p in installed), failures) == (["bar", "foo"], [])
        assert _provider_calls(mock_brew, "install") == []

    async def test_a_sibling_bug_waits_for_the_install_in_its_thread(
        self, repo, mock_env, casks, monkeypatch
    ) -> None:
        """Test that a bug cancelling the run lets the cask being staged land, noted."""
        casks(
            {
                "foo": (None, [{"installer": [{"manual": "Foo.app"}]}]),
                "bar": (None, [{"binary": ["Foo.app/Contents/MacOS/foo"]}]),
            }
        )
        caveats: list[tuple[str, str]] = []
        foo_staging, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        fetch, stage = cask_service.Downloader.fetch, cask_service.stage

        async def buggy_bar_fetch(self, ref, **kwargs):
            if ref.name == "bar":
                async with asyncio.timeout(5):
                    await foo_staging.wait()
                loop.call_later(0.2, release.set)  # Long after the bug cancels foo
                raise RuntimeError("bug")
            return await fetch(self, ref, **kwargs)

        def held_stage(row, *args, **kwargs):
            loop.call_soon_threadsafe(foo_staging.set)  # A worker thread
            release.wait(5)
            return stage(row, *args, **kwargs)

        monkeypatch.setattr(cask_service.Downloader, "fetch", buggy_bar_fetch)
        monkeypatch.setattr(cask_service, "stage", held_stage)

        with pytest.RaisesGroup(pytest.RaisesExc(RuntimeError, match="bug")):
            await install_packages(
                repo, ["foo", "bar"], kind=PackageKind.CASK, caveats=caveats
            )

        assert (mock_env.caskroom / "foo").exists()
        assert [t for t, _ in caveats] == ["foo"]  # Its note outlives the cancel

    @pytest.mark.parametrize(
        ("url", "name"),
        [
            pytest.param(
                "https://example.org/r26.1/bin.macosx1015x86_64/p4",
                "bin.macosx1015x86_64",
                id="last_with_extension",
            ),
            pytest.param(
                "https://example.org/cli/1.0.2115+e16833f2/osx-devtunnel",
                "osx-devtunnel",
                id="version_isnt_extension",
            ),
        ],
    )
    async def test_naked_cask_is_copied_as_is(
        self, repo, mock_brew, mock_env, casks, url, name
    ) -> None:
        """Test that a naked download, a tarball here, is staged unopened under brew's name."""
        casks({"foo": (None, [])})
        row = cask_dict(
            "foo",
            version="1.0",
            url=url,
            sha256=repo.catalog.get_cask("foo").sha256,
            container=json.dumps({"type": "naked"}),
            artifacts=json.dumps([{"binary": [name, {"target": "foo"}]}]),
        )
        repo.catalog.write_casks([row])

        await install_packages(repo, ["foo"], kind=PackageKind.CASK)

        assert _provider_calls(mock_brew, "install") == []
        staged = mock_env.caskroom / "foo" / "1.0" / name
        assert staged.read_bytes()[:2] == b"\x1f\x8b"
        assert (mock_env.prefix / "bin" / "foo").resolve() == staged.resolve()

    async def test_zip_container_is_unpacked(
        self, repo, mock_brew, mock_env, appdir
    ) -> None:
        """Test that a `type: zip` download whose URL has no extension is unpacked."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("Foo.app/Contents/MacOS/foo", "")
        sha = hashlib.sha256(buf.getvalue()).hexdigest()
        mock_env.bottle_cache.mkdir(parents=True, exist_ok=True)
        (mock_env.bottle_cache / sha).write_bytes(buf.getvalue())
        row = cask_dict(
            "foo",
            version="1.0",
            url="https://example.org/download-version?v=1.0",
            sha256=sha,
            container=json.dumps({"type": "zip"}),
            artifacts=json.dumps([{"app": ["Foo.app"]}]),
        )
        repo.catalog.write_casks([row])

        await install_packages(repo, ["foo"], kind=PackageKind.CASK)

        assert _provider_calls(mock_brew, "install") == []
        assert (appdir / "Foo.app" / "Contents" / "MacOS" / "foo").is_file()

    async def test_git_font_cask_fetches_each_font(
        self, repo, mock_brew, mock_env, tmp_path, monkeypatch
    ) -> None:
        """Test that a GitHub font checkout is fetched font by font."""
        fontdir = tmp_path / "fonts"
        monkeypatch.setenv("HOMEBREW_CASK_OPTS", f"--fontdir={fontdir}")
        raw = "https://raw.githubusercontent.com/google/fonts/main/ofl/foo"
        mock_env.bottle_cache.mkdir(parents=True, exist_ok=True)
        for name in ("Foo-Regular.ttf", "Foo%5Bwght%5D.ttf"):
            key = hashlib.sha256(f"{raw}/{name}".encode()).hexdigest()
            (mock_env.bottle_cache / key).write_bytes(name.encode())

        repo.catalog.write_casks(
            [
                cask_dict(
                    "font-foo",
                    version="latest",
                    sha256="no_check",
                    url="https://github.com/google/fonts.git",
                    url_specs=json.dumps({"branch": "main", "only_path": "ofl/foo"}),
                    artifacts=json.dumps(
                        [
                            {"font": ["Foo-Regular.ttf"]},
                            {"font": ["Foo[wght].ttf"]},
                            {"zap": []},
                        ]
                    ),
                )
            ]
        )

        await install_packages(repo, ["font-foo"], kind=PackageKind.CASK)

        assert _provider_calls(mock_brew, "install") == []
        assert (fontdir / "Foo[wght].ttf").read_bytes() == b"Foo%5Bwght%5D.ttf"
        token_dir = mock_env.caskroom / "font-foo"
        staged = token_dir / "latest" / "ofl" / "foo" / "Foo-Regular.ttf"
        assert staged.resolve() == (fontdir / "Foo-Regular.ttf").resolve()
        (caskfile,) = (token_dir / ".metadata").glob("latest/*/Casks/font-foo.json")
        assert json.loads(caskfile.read_text()) == {
            "url_specs": {"only_path": "ofl/foo"}
        }
        assert not (token_dir / ".metadata" / "LATEST_DOWNLOAD_SHA256").exists()

    async def test_only_unsupported_casks_go_to_brew(
        self, repo, mock_brew, casks
    ) -> None:
        """Test that brew gets the pkg cask and the unknown name, and nothing else."""
        casks(
            {
                "foo": (None, [{"app": ["Foo.app"]}]),
                "bar": (None, [{"pkg": ["Bar.pkg"]}]),
            }
        )

        await install_packages(
            repo, ["foo", "bar", "nope", "iina"], kind=PackageKind.CASK
        )

        assert sorted(_provider_calls(mock_brew, "install")) == [
            ("brew", "install", "--cask", "bar"),
            ("brew", "install", "--cask", "nope"),
        ]

    async def test_failed_native_install_finishes_after_brew(
        self, repo, mock_brew, casks, appdir
    ) -> None:
        """Test that a cask whose native install fails is finished by its brew call."""
        (appdir / "Foo.app").mkdir(parents=True)
        casks({"foo": (None, [{"app": ["Foo.app"]}])})
        progress = _RecordingProgress()
        progress.events = mock_brew

        await install_packages(repo, ["foo"], kind=PackageKind.CASK, progress=progress)

        installed = mock_brew.index(("brew", "install", "--cask", "foo"))
        assert (
            mock_brew.index(("finish", "foo", Outcome.BREW_INSTALL.value)) > installed
        )

    @pytest.mark.parametrize(
        ("artifacts", "calls"), [({"pkg": ["Foo.pkg"]}, 1), ({"app": ["Foo.app"]}, 0)]
    )
    async def test_sudo_is_asked_for_once_up_front(
        self, repo, casks, sudo_validations, artifacts, calls
    ) -> None:
        """Test that two pkg casks ask for sudo once, and an app cask not at all."""
        casks({"foo": (None, [artifacts]), "bar": (None, [artifacts])})

        await install_packages(repo, ["foo", "bar"], kind=PackageKind.CASK)

        assert len(sudo_validations) == calls

    async def test_a_brew_bound_dependency_goes_to_brew_first(
        self, repo, mock_brew, casks
    ) -> None:
        """Test that brew installs a requested dependency before the cask needing it.

        brew would otherwise install the dependency itself, racing its own call.
        """
        casks(
            {
                "bar": (None, [{"pkg": ["Bar.pkg"]}]),
                "baz": ({"cask": ["bar"]}, [{"app": ["Foo.app"]}]),
            }
        )

        await install_packages(repo, ["baz", "bar"], kind=PackageKind.CASK)

        assert _provider_calls(mock_brew, "install") == [
            ("brew", "install", "--cask", "bar"),
            ("brew", "install", "--cask", "baz"),
        ]

    async def test_a_dependency_cycle_fails_rather_than_hangs(
        self, repo, mock_brew, casks
    ) -> None:
        """Test that casks depending on each other, or on themselves, fail at once."""
        casks(
            {
                "bar": ({"cask": ["baz"]}, [{"pkg": ["Bar.pkg"]}]),
                "baz": ({"cask": ["bar"]}, [{"pkg": ["Baz.pkg"]}]),
                "qux": ({"cask": ["qux"]}, [{"pkg": ["Qux.pkg"]}]),
            }
        )

        async with asyncio.timeout(5):
            _, failures = await install_packages(
                repo, ["bar", "baz", "qux"], kind=PackageKind.CASK
            )

        assert sorted(failures) == [
            ("bar", "dependency cycle"),
            ("baz", "dependency cycle"),
            ("qux", "dependency cycle"),
        ]
        assert _provider_calls(mock_brew, "install") == []

    async def test_failed_install_is_unstaged_and_goes_to_brew(
        self, repo, mock_brew, mock_env, casks, appdir
    ) -> None:
        """Test that a taken target hands the cask to brew, leaving no Caskroom entry."""
        (appdir / "Foo.app").mkdir(parents=True)
        casks({"foo": (None, [{"app": ["Foo.app"]}])})

        await install_packages(repo, ["foo"], kind=PackageKind.CASK)

        assert _provider_calls(mock_brew, "install") == [
            ("brew", "install", "--cask", "foo")
        ]
        assert not (mock_env.caskroom / "foo").exists()
        assert list((appdir / "Foo.app").iterdir()) == []

    async def test_locked_cask_is_reported_not_handed_to_brew(
        self, repo, mock_brew, mock_env, casks, appdir
    ) -> None:
        """Test that a cask a peer has locked is left alone and reported as locked."""
        casks({"foo": (None, [{"app": ["Foo.app"]}])})
        path = lock_path(mock_env.prefix, "foo", kind="cask")
        path.parent.mkdir(parents=True)

        # Held as a peer process or `brew cleanup` would hold it
        fd = os.open(path, os.O_RDWR | os.O_CREAT)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            _, failures = await install_packages(repo, ["foo"], kind=PackageKind.CASK)

        finally:
            os.close(fd)

        assert [(n, "locked" in why) for n, why in failures] == [("foo", True)]
        assert _provider_calls(mock_brew, "install") == []
        assert not (mock_env.caskroom / "foo").exists()
        assert not (appdir / "Foo.app").exists()

    async def test_unmet_requirement_fails_without_brew(
        self, repo, mock_brew, casks
    ) -> None:
        """Test that a cask needing another OS fails at once, as brew would refuse it."""
        casks({"foo": ({"linux": "#<LinuxRequirement>"}, [{"app": ["Foo.app"]}])})

        _, failures = await install_packages(repo, ["foo"], kind=PackageKind.CASK)

        assert failures == [("foo", "needs Linux")]
        assert _provider_calls(mock_brew, "install") == []

    async def test_unmet_requirement_fails_its_dependents(
        self, repo, mock_brew, casks
    ) -> None:
        """Test that a cask depending, at any depth, on one the host can't run fails too."""
        casks(
            {
                "foo": ({"linux": "#<LinuxRequirement>"}, [{"app": ["Foo.app"]}]),
                "bar": ({"cask": ["foo"]}, [{"app": ["Foo.app"]}]),
                "baz": ({"cask": ["bar"]}, [{"app": ["Foo.app"]}]),
            }
        )

        _, failures = await install_packages(repo, ["baz"], kind=PackageKind.CASK)

        assert failures == [
            (
                "baz",
                "depends on cask bar, which depends on cask foo, which needs Linux",
            )
        ]
        assert _provider_calls(mock_brew, "install") == []

    async def test_disabled_cask_fails_without_brew(
        self, repo, mock_brew, mock_env, monkeypatch
    ) -> None:
        """Test that a cask Homebrew has disabled is neither installed nor sent to brew.

        Its pkg would need sudo, but nothing asks for a password first.
        """

        async def no_prompt() -> None:
            raise AssertionError("nothing needs sudo")

        monkeypatch.setattr("brewery.services.cask.validate", no_prompt)
        repo.catalog.write_casks(
            [
                cask_dict(
                    "foo",
                    url="https://example.org/foo.tar.gz",
                    artifacts=msgspec.json.encode([{"pkg": ["Foo.pkg"]}]),
                    disabled=1,
                    status_reason="requires a login to download",
                )
            ]
        )

        _, failures = await install_packages(repo, ["foo"], kind=PackageKind.CASK)

        assert failures == [
            (
                "foo",
                "is disabled by Homebrew because it requires a login to download",
            )
        ]
        assert _provider_calls(mock_brew, "install") == []
        assert not (mock_env.caskroom / "foo").exists()

    async def test_cask_dependency_is_installed_first(
        self, repo, mock_brew, mock_env, casks, appdir
    ) -> None:
        """Test that a depends_on cask is installed natively, as a dependency."""
        casks(
            {
                "foo": (None, [{"app": ["Foo.app"]}]),
                "baz": (
                    {"cask": ["foo"]},
                    [{"app": ["Foo.app", {"target": "Baz.app"}]}],
                ),
            }
        )

        installed, _ = await install_packages(repo, ["baz"], kind=PackageKind.CASK)

        assert [p.name for p in installed] == ["baz"]
        assert _provider_calls(mock_brew, "install") == []
        assert (appdir / "Baz.app").is_dir()
        assert self._receipt(mock_env, "foo")["installed_as_dependency"] is True
        assert self._receipt(mock_env, "baz")["installed_as_dependency"] is False

    async def test_brew_only_dependency_sends_the_dependent_to_brew(
        self, repo, mock_brew, casks
    ) -> None:
        """Test that brew is given the dependent, and installs the dependency itself."""
        casks(
            {
                "bar": (None, [{"pkg": ["Bar.pkg"]}]),
                "foo": ({"cask": ["bar"]}, [{"app": ["Foo.app"]}]),
            }
        )

        await install_packages(repo, ["foo"], kind=PackageKind.CASK)

        assert _provider_calls(mock_brew, "install") == [
            ("brew", "install", "--cask", "foo")
        ]

    async def test_language_variant_is_installed(
        self, repo, mock_brew, mock_env, casks, appdir, monkeypatch
    ) -> None:
        """Test that `--language` picks the variant's download, version and target."""
        monkeypatch.setenv("HOMEBREW_CASK_OPTS", f"--appdir={appdir} --language=de")
        casks({"foo": (None, [{"app": ["Foo.app"]}])})
        sha = repo.catalog.get_cask("foo").sha256
        repo.catalog.write_casks(
            [
                cask_dict(
                    "foo",
                    version="1.0",
                    url="https://example.org/foo-en.tar.gz",
                    sha256="0" * 64,  # Not cached: fetching it would hand foo to brew
                    artifacts=json.dumps([{"app": ["Foo.app"]}]),
                    language_variations=json.dumps(
                        [
                            {"languages": ["en"], "default": True, "value": "en"},
                            {
                                "languages": ["de"],
                                "default": False,
                                "value": "de",
                                "url": "https://example.org/foo-de.tar.gz",
                                "sha256": sha,
                                "version": "1.0-de",
                                "artifacts": [
                                    {"app": ["Foo.app", {"target": "Foo DE.app"}]}
                                ],
                            },
                        ]
                    ),
                )
            ]
        )

        await install_packages(repo, ["foo"], kind=PackageKind.CASK)

        assert _provider_calls(mock_brew, "install") == []
        assert (appdir / "Foo DE.app").is_dir()
        assert (mock_env.caskroom / "foo" / "1.0-de").is_dir()
        config = json.loads(
            (mock_env.caskroom / "foo" / ".metadata" / "config.json").read_text()
        )
        assert config["env"]["languages"] == ["de"]

    @pytest.mark.parametrize(
        ("formula", "brewed"),
        [
            pytest.param("yazi", [], id="installed"),
            pytest.param(
                "ripgrep", [("brew", "install", "--cask", "foo")], id="unbottled"
            ),
        ],
    )
    async def test_formula_dependency_gates_the_native_install(
        self, repo, mock_brew, mock_env, casks, formula, brewed
    ) -> None:
        """Test that a cask goes to brew only when its formula dependency fails."""
        # A receipt makes the fixture's yazi keg a complete install
        (mock_env.cellar / "yazi" / "26.5.6" / "INSTALL_RECEIPT.json").write_text("{}")
        casks({"foo": ({"formula": [formula]}, [{"app": ["Foo.app"]}])})

        await install_packages(repo, ["foo"], kind=PackageKind.CASK)

        assert _provider_calls(mock_brew, "install") == brewed
