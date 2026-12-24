"""Invoked by launchd every 30 minutes to refresh the catalog."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx2

from brewery.core.catalog import Catalog, api, parser
from brewery.core.catalog.api import CatalogFeed, CatalogFetchError, _HttpClient
from brewery.core.host import current_platform
from brewery.core.logging import BreweryLogger, configure_logging, get_logger
from brewery.core.settings import load_settings

log: BreweryLogger = get_logger(name=__name__)

_TIMEOUT = 60.0

# Meta key: "1" if the stored formula deps were parsed with the bottle repo on
_REPO_ON_KEY = "formula_repo_on"

# Feed name -> loader; a feed with no entry fails loudly rather than loading as casks
_LOADERS: dict[str, Callable[[Catalog, bytes], int]] = {
    "formula": parser.load_formulae,
    "cask": parser.load_casks,
    "bottles": parser.load_repo_bottles,
}


async def refresh_catalog(catalog: Catalog, client: _HttpClient | None = None) -> None:
    """Conditionally fetch each catalog feed and load any that changed.

    Validators are persisted only after a changed feed's body is written, so a
    crash mid-load never leaves a stored ETag without the matching content.

    Args:
        catalog: The catalog store to refresh.
        client: An HTTP client to reuse; an ephemeral one is created if None.
    """
    if client is not None:
        await _refresh(catalog, client)
        return

    async with httpx2.AsyncClient(follow_redirects=True, timeout=_TIMEOUT) as owned:
        await _refresh(catalog, owned)


def is_stale(catalog: Catalog) -> bool:
    """Whether any feed is overdue a check, or the bottle repo was turned on or off.

    Args:
        catalog: The catalog store to check.

    Returns:
        True if a feed was never fetched or was last checked before the interval,
            or the formula deps were parsed under the other repo state.
    """
    settings = load_settings()
    cutoff = datetime.now(tz=UTC) - timedelta(
        minutes=settings.daemon.catalog_refresh_interval_mins
    )
    feeds = api.feeds_for(
        platform=current_platform(), repo_url=settings.bottles.repo_url
    )

    return _repo_toggled(catalog, feeds) or any(
        (at := catalog.get_meta(feed.fetched_at_key)) is None
        or datetime.fromisoformat(at) < cutoff
        for feed in feeds
    )


def _repo_on(feeds: tuple[CatalogFeed, ...]) -> bool:
    """Whether the feeds to refresh include the bottle repo's index.

    Args:
        feeds: The catalog feeds enabled by the current settings.

    Returns:
        True if the bottle repo's feed is among them.
    """
    return any(feed.name == "bottles" for feed in feeds)


def _repo_toggled(catalog: Catalog, feeds: tuple[CatalogFeed, ...]) -> bool:
    """Whether the bottle repo toggled on/off since the formula feed was parsed.

    Args:
        catalog: The catalog store holding the state recorded at the last parse.
        feeds: The catalog feeds enabled by the current settings.

    Returns:
        True if the stored formula deps were parsed under the other repo state;
            a store with no recorded state counts as parsed with the repo off.
    """
    return (catalog.get_meta(_REPO_ON_KEY) == "1") != _repo_on(feeds)


async def _refresh(catalog: Catalog, client: _HttpClient) -> None:
    """Iterate over all catalog feeds, loading any that have changed since the last run.

    Args:
        catalog: The catalog store to refresh.
        client: The HTTP client to use for fetching feeds.
    """
    feeds = api.feeds_for(
        platform=current_platform(), repo_url=load_settings().bottles.repo_url
    )
    for feed in feeds:
        etag, last_modified = api.read_validators(catalog=catalog, feed=feed)
        if feed.name == "formula" and _repo_toggled(catalog, feeds):
            # Parsed deps depend on the repo state, so a 304 would keep the wrong ones
            etag = last_modified = None

        result = await api.fetch_feed(feed, etag, last_modified, client=client)

        if result.modified and result.body is not None:
            count = _LOADERS[feed.name](catalog, result.body)
            if feed.name == "formula":
                catalog.set_meta(_REPO_ON_KEY, "1" if _repo_on(feeds) else "0")

            log.info(event="catalog_feed_loaded", feed=feed.name, count=count)

        else:
            log.info(event="catalog_feed_unchanged", feed=feed.name)

        # After the load (or on a 304) record the validators
        api.store_validators(catalog=catalog, result=result)


async def _maybe_cleanup(catalog: Catalog) -> None:
    """Run a retention sweep if one is due, isolating any failure from the refresh.

    Args:
        catalog: The catalog to clean up.
    """
    from brewery.core.config import ensure_cache_dir
    from brewery.core.repo import Repository
    from brewery.providers.retention import due_for_cleanup, mark_cleanup_run
    from brewery.services.cleanup import cleanup_packages

    cache_dir = ensure_cache_dir()
    if not due_for_cleanup(cache_dir):
        return

    try:
        # Borrows the caller's catalog, so must not be closed here
        repo = Repository(catalog=catalog)
        removed, _failures = await cleanup_packages(repo)
        mark_cleanup_run(cache_dir)
        if removed:
            log.info(event="daemon_cleanup", removed=len(removed))

    # A cleanup failure must never abort the refresh that already succeeded
    except Exception as e:  # noqa: BLE001
        log.warning(event="daemon_cleanup_failed", error=str(e))


async def background_refresh() -> None:
    """Refresh the default catalog store and run cleanup if necessary."""
    with Catalog() as catalog:
        await refresh_catalog(catalog)
        await _maybe_cleanup(catalog)


def main() -> None:
    """Entry point invoked by launchd.

    Never exits non-zero; every failure is logged and the next interval retries.
    """
    configure_logging(level="INFO")

    try:
        asyncio.run(background_refresh())

    except CatalogFetchError as e:
        # Transient: launchd will retry at the next interval
        log.warning(event="catalog_refresh_failed", error=str(e))

    except Exception:
        # KeyboardInterrupt/SystemExit are BaseException and still propagate
        log.exception(event="catalog_refresh_crashed")


if __name__ == "__main__":
    main()
