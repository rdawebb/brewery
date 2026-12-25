"""Unit tests for catalog.api fetch_feed/fetch_single_formula and validators."""

from __future__ import annotations

import httpx2
import pytest
from _mocks import not_modified, ok

import brewery
from brewery.core.catalog import Catalog, api
from brewery.core.catalog.api import (
    FEEDS,
    FORMULA_FEED,
    CatalogFetchError,
    feeds_for,
    fetch_feed,
    fetch_single_formula,
    read_validators,
    store_validators,
)
from brewery.core.host import Platform
from brewery.core.settings import BottleSettings, Settings


class MockMetaStore:
    """In-memory get_meta/set_meta backing for validator tests."""

    def __init__(self, initial=None) -> None:
        """Initialise the Mock meta store.

        Args:
            initial: Optional initial metadata to populate the store.
        """
        self._d = dict(initial or {})

    def get_meta(self, key) -> str | None:
        """Get a value from the meta store.

        Args:
            key: The key to retrieve from the store.

        Returns:
            The value associated with the key, or None if not found.
        """
        return self._d.get(key)

    def set_meta(self, key, value) -> None:
        """Set a value in the meta store.

        Args:
            key: The key to set in the store.
            value: The value to associate with the key.
        """
        self._d[key] = value


class TestFetchFeed:
    """Tests for fetch_feed."""

    async def test_200_returns_modified_with_body_and_validators(
        self, http_client
    ) -> None:
        """Test that a 200 yields modified=True with body and new validators."""
        client = http_client(
            ok(b"[]", ETag='"e1"', **{"Last-Modified": "Mon, 01 Jan 2024"})
        )
        result = await fetch_feed(FORMULA_FEED, client=client)
        assert result.modified is True
        assert result.body == b"[]"
        assert result.etag == '"e1"'
        assert result.last_modified == "Mon, 01 Jan 2024"

    async def test_304_returns_not_modified_echoing_validators(
        self, http_client
    ) -> None:
        """Test that a 304 yields modified=False, no body, echoed validators."""
        client = http_client(not_modified())
        result = await fetch_feed(
            FORMULA_FEED, etag='"old"', last_modified="then", client=client
        )
        assert result.modified is False
        assert result.body is None
        assert result.etag == '"old"'
        assert result.last_modified == "then"

    async def test_conditional_headers_sent(self, http_client) -> None:
        """Test that stored validators become If-None-Match/If-Modified-Since."""
        client = http_client(not_modified())
        await fetch_feed(FORMULA_FEED, etag='"e1"', last_modified="when", client=client)

        assert client.last_headers is not None
        assert client.last_headers["If-None-Match"] == '"e1"'
        assert client.last_headers["If-Modified-Since"] == "when"

    async def test_no_validators_no_conditional_headers(self, http_client) -> None:
        """Test that absent validators send no conditional headers."""
        client = http_client(ok(b"[]"))
        await fetch_feed(FORMULA_FEED, client=client)

        assert client.last_headers is not None
        assert "If-None-Match" not in client.last_headers
        assert "If-Modified-Since" not in client.last_headers

    async def test_unexpected_status_raises(self, http_client) -> None:
        """Test that a non-200/304 status raises CatalogFetchError."""
        client = http_client(httpx2.Response(500))
        with pytest.raises(CatalogFetchError):
            await fetch_feed(FORMULA_FEED, client=client)

    async def test_network_error_wrapped(self, http_client) -> None:
        """Test that an httpx2 error is wrapped as CatalogFetchError."""
        client = http_client(httpx2.ConnectError("boom"))
        with pytest.raises(CatalogFetchError):
            await fetch_feed(FORMULA_FEED, client=client)

    async def test_missing_response_etag_is_none(self, http_client) -> None:
        """Test that a 200 without an ETag header yields etag=None."""
        client = http_client(ok(b"[]"))
        result = await fetch_feed(FORMULA_FEED, client=client)
        assert result.etag is None
        assert result.last_modified is None


class TestFetchSingleFormula:
    """Tests for fetch_single_formula."""

    async def test_200_returns_body(self, http_client) -> None:
        """Test that a 200 returns the response bytes."""
        client = http_client(ok(b'{"name":"wget"}'))
        body = await fetch_single_formula("wget", client=client)
        assert body == b'{"name":"wget"}'

    async def test_404_returns_none(self, http_client) -> None:
        """Test that a 404 returns None rather than raising."""
        client = http_client(httpx2.Response(404))
        assert await fetch_single_formula("ghost", client=client) is None

    async def test_unexpected_status_raises(self, http_client) -> None:
        """Test that another error status raises CatalogFetchError."""
        client = http_client(httpx2.Response(500))
        with pytest.raises(CatalogFetchError):
            await fetch_single_formula("wget", client=client)

    async def test_network_error_wrapped(self, http_client) -> None:
        """Test that a transport error is wrapped as CatalogFetchError."""
        client = http_client(httpx2.ConnectError("down"))
        with pytest.raises(CatalogFetchError):
            await fetch_single_formula("wget", client=client)

    async def test_name_is_url_quoted(self, http_client) -> None:
        """Test that a name with special characters is percent-quoted in the URL.

        '@' and '+' are kept safe; a space must be encoded.
        """
        client = http_client(ok(b"{}"))
        await fetch_single_formula("foo bar@2", client=client)

        assert client.last_url is not None
        assert "foo%20bar@2" in client.last_url


class TestUserAgent:
    """Tests that the outgoing User-Agent tracks the packaged version, not a literal."""

    async def test_feed_fetch_sends_versioned_user_agent(self, http_client) -> None:
        """Test that fetch_feed identifies itself as brewery/<installed version>."""
        client = http_client(ok(b"[]"))
        await fetch_feed(FORMULA_FEED, client=client)

        assert client.last_headers is not None
        assert client.last_headers["User-Agent"] == f"brewery/{brewery.__version__}"

    async def test_single_formula_fetch_sends_versioned_user_agent(
        self, http_client
    ) -> None:
        """Test that fetch_single_formula sends the same header as the feed fetch."""
        client = http_client(ok(b"{}"))
        await fetch_single_formula("wget", client=client)

        assert client.last_headers is not None
        assert client.last_headers["User-Agent"] == f"brewery/{brewery.__version__}"


class TestValidators:
    """Tests for read_validators / store_validators."""

    def test_read_returns_stored_pair(self) -> None:
        """Test that read_validators returns the (etag, last_modified) pair."""
        store = MockMetaStore({"formula_etag": '"e"', "formula_last_modified": "when"})
        assert read_validators(store, FORMULA_FEED) == ('"e"', "when")

    def test_read_missing_is_none_pair(self) -> None:
        """Test that absent validators read back as (None, None)."""
        assert read_validators(MockMetaStore(), FORMULA_FEED) == (None, None)

    def test_store_persists_validators_on_modified(self) -> None:
        """Test that a modified result persists ETag, Last-Modified, fetched_at."""
        from brewery.core.catalog.api import FetchResult

        store = MockMetaStore()
        result = FetchResult(
            feed=FORMULA_FEED,
            modified=True,
            body=b"[]",
            etag='"new"',
            last_modified="now",
        )
        store_validators(store, result)
        assert store.get_meta("formula_etag") == '"new"'
        assert store.get_meta("formula_last_modified") == "now"
        assert store.get_meta("formula_fetched_at") is not None

    def test_store_stamps_fetched_at_on_not_modified(self) -> None:
        """Test that a 304 result stamps fetched_at but writes no new validators."""
        from brewery.core.catalog.api import FetchResult

        store = MockMetaStore()
        result = FetchResult(
            feed=FORMULA_FEED,
            modified=False,
            body=None,
            etag='"echo"',
            last_modified="echo-lm",
        )
        store_validators(store, result)
        assert store.get_meta("formula_fetched_at") is not None

        # Not-modified path must not overwrite the stored validators
        assert store.get_meta("formula_etag") is None


class TestFeedsFor:
    """Tests for gating the bottle repo feed on Intel macOS and the setting."""

    _URL = "https://example.com/bottles"

    def test_intel_mac_adds_the_repo_index(self) -> None:
        """Test that Intel macOS with a repo URL also refreshes its index."""
        feeds = feeds_for(Platform(arch="amd64", os="macos", macos_major=15), self._URL)
        assert feeds[:-1] == FEEDS
        assert feeds[-1].name == "bottles"
        assert feeds[-1].url == f"{self._URL}/index.json"

    @pytest.mark.parametrize(
        ("platform", "url"),
        [
            (Platform(arch="arm64", os="macos", macos_major=15), _URL),
            (Platform(arch="amd64", os="linux"), _URL),
            (None, _URL),
            (Platform(arch="amd64", os="macos", macos_major=15), ""),  # Turned off
        ],
    )
    def test_upstream_feeds_only_elsewhere(self, platform, url) -> None:
        """Test that the repo is skipped off Intel macOS or with a blank URL."""
        assert feeds_for(platform, url) == FEEDS


class TestRecheckRepo:
    """Tests for fetching the bottle repo's index ahead of the refresh interval."""

    @pytest.fixture
    def catalog(self, tmp_path, monkeypatch):
        """An empty catalog, on Intel macOS with the repo on.

        Args:
            tmp_path: Pytest-provided temporary directory.
            monkeypatch: Pytest monkeypatch fixture.

        Yields:
            The open catalog.
        """
        intel = Platform("amd64", "macos", macos_major=15)
        monkeypatch.setattr(api, "current_platform", lambda: intel)
        settings = Settings(bottles=BottleSettings(repo_url="https://x"))
        monkeypatch.setattr(api, "load_settings", lambda: settings)
        with Catalog(db_path=tmp_path / "c.db") as cat:
            yield cat

    def test_a_changed_index_is_loaded(
        self, catalog, monkeypatch, fixture_text
    ) -> None:
        """Test that a new index lands in the catalog, its ETag with it."""

        async def fetch(feed, etag, last_modified):
            body = fixture_text["index"].encode()
            return api.FetchResult(feed, True, body, '"v2"', None)

        monkeypatch.setattr(api, "fetch_feed", fetch)

        assert api.recheck_repo(catalog) is True
        assert catalog.get_repo_bottle("cmake") is not None
        assert catalog.get_meta("bottles_etag") == '"v2"'

    def test_a_failed_fetch_leaves_the_catalog(self, catalog, monkeypatch) -> None:
        """Test that a network failure is logged, not raised."""

        async def fetch(feed, etag, last_modified):
            raise CatalogFetchError(message="down", context={})

        monkeypatch.setattr(api, "fetch_feed", fetch)

        assert api.recheck_repo(catalog) is False
        assert catalog.get_meta("bottles_fetched_at") is None
