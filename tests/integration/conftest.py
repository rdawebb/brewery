"""Fixtures for Brewery integration tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Generator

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
