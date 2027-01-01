"""Fixtures for Brewery integration tests."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from _rows import cask_dict

import brewery.providers.cask_directives as directives
from brewery.core.catalog.parser import _json_text

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from brewery.core.catalog import Catalog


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
