"""Fixtures for Brewery integration tests."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from _mocks import _NullSink, bottle_tab
from _rows import cask_dict

import brewery.providers.cask_directives as directives
from brewery.core.catalog.parser import _json_text
from brewery.core.shell import BrewResult
from brewery.providers import brew as brew_mod
from brewery.providers import orchestrator, pipeline
from brewery.services import install as install_service
from brewery.services import upgrade as upgrade_service

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from brewery.core.catalog import Catalog
    from brewery.providers.manifest import BottleTabInfo


@pytest.fixture
def empty_catalog(tmp_path) -> Generator[Catalog, None, None]:
    """A fresh Catalog backed by an isolated temp database file.

    Yields the open catalog and closes it on teardown, so tests need no manual
    try/finally close.

    Args:
        tmp_path: The pytest tmp_path fixture.

    Yields:
        The fresh Catalog.
    """
    from brewery.core.catalog import Catalog

    cat = Catalog(db_path=tmp_path / "catalog.db")
    yield cat
    cat.close()


@pytest.fixture
def appdir(tmp_path, monkeypatch) -> Path:
    """Point brew's appdir away from /Applications, with no apps running to quit.

    Args:
        tmp_path: The pytest tmp_path fixture.
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        The temporary appdir, which doesn't exist yet.
    """
    monkeypatch.setenv("HOMEBREW_CASK_OPTS", f"--appdir={tmp_path / 'apps'}")
    monkeypatch.setattr(directives, "_running_apps", list)

    return tmp_path / "apps"


@pytest.fixture
def write_cask(repo, appdir) -> Callable[..., None]:
    """Write casks to the catalog one at a time, to install into the temp appdir.

    `Catalog.write_casks` replaces every cask, so each call writes the earlier
    ones again; the fixture feed's own cask is dropped by the first.

    Args:
        repo: The repository fixture.
        appdir: The temporary appdir fixture, set up before anything installs.

    Returns:
        A callable adding a cask to the catalog, or replacing it by token.
    """
    rows: dict[str, dict[str, Any]] = {}

    def write(
        token: str,
        *,
        version: str = "1.0",
        sha: str,
        artifacts: list[dict],
        depends_on: dict | None = None,
    ) -> None:
        rows[token] = cask_dict(
            token,
            version=version,
            url=f"https://example.org/{token}.tar.gz",
            sha256=sha,
            depends_on=_json_text(depends_on),
            artifacts=_json_text(artifacts),
        )
        repo.catalog.write_casks(list(rows.values()))

    return write


@pytest.fixture
def native_pour(monkeypatch) -> Callable[[Path], list[list[str]]]:
    """Build a test helper that simulates pouring into a staged keg.

    The download, the bottle's tab, the extraction and the relocation are all
    stubbed; the linking, receipt and hooks after them are real; brew execution
    is recorded and stubbed to succeed.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        A helper that takes a staged keg path and returns the arguments from each
        brew execution made during that pour.
    """

    class Downloader:
        """Hands back a bottle path, which the patched extraction never opens."""

        def __init__(self, cache_dir, client) -> None:
            """Accept the pipeline's arguments."""

        async def fetch(self, ref, *, on_progress=None) -> Path:
            """Return a placeholder bottle path."""
            return Path("/fake/bottle.tar.gz")

    async def tab(client, **_: object) -> BottleTabInfo:
        return bottle_tab()

    def pour(staged: Path) -> list[list[str]]:
        calls: list[list[str]] = []

        async def run_brew(args: list[str], **_: object) -> BrewResult:
            calls.append(args)
            return BrewResult(stdout="", stderr="", returncode=0)

        monkeypatch.setattr(pipeline, "Downloader", Downloader)
        monkeypatch.setattr(pipeline, "fetch_bottle_tab", tab)
        monkeypatch.setattr(
            orchestrator, "extract_bottle", lambda bp, st, *, sink=None: staged
        )
        monkeypatch.setattr(orchestrator, "StreamRelocator", lambda **_: _NullSink())

        # Each holds its own reference
        for mod in (brew_mod, install_service, upgrade_service):
            monkeypatch.setattr(mod, "run_brew", run_brew)

        return calls

    return pour
