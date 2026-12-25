"""Token-invalidated file-based cache and installed-state cache manager"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import msgspec

from brewery.core.catalog import Catalog
from brewery.core.config import BreweryENV, ensure_cache_dir, get_brewery_env
from brewery.core.errors import CacheError
from brewery.core.fs_state import LINKED_DIRS, PINNED_DIRS, scan_installed
from brewery.core.keg_sizes import attach_sizes
from brewery.core.logging import BreweryLogger, get_logger
from brewery.core.models import InstalledRecord, Package, PackageKind

log: BreweryLogger = get_logger(name=__name__)


class Cache:
    """A simple file-based cache with mtime-token expiration."""

    def __init__(self, namespace: str) -> None:
        """Initialise the cache for a specific namespace.

        Args:
            namespace: The cache namespace.
        """
        self.cache_path: Path = ensure_cache_dir() / namespace
        self.cache_path.mkdir(parents=True, exist_ok=True)
        log.debug(
            event="cache_initialised",
            namespace=namespace,
            path=str(self.cache_path),
        )

    def _file(self, key: str) -> Path:
        """Get the file path for a given cache key.

        Args:
            key: The cache key.

        Returns:
            The Path to the cache file.
        """
        return self.cache_path / f"{key}.json"

    def _token_paths(self) -> list[Path]:
        """Return every directory whose mtime contributes to the cache token.

        Returns:
            The directories to stat, in a stable order.
        """
        brewery: BreweryENV = get_brewery_env()
        prefix: Path = brewery.prefix

        return [
            brewery.cellar,
            brewery.caskroom,
            prefix / "Homebrew" / "Library" / "Taps",
            *(prefix / rel for rel in LINKED_DIRS),
            *(prefix / rel for rel in PINNED_DIRS),
        ]

    def _update_token(self) -> str:
        """Compute the current filesystem-state token.

        Note: a version change made by brew directly is not visible here.
        After using brew directly, pass `--rescan`.

        Returns:
            A string token representing the current state.
        """

        def mtime(p: Path) -> int:
            """Return `p`'s mtime in ns, or 0 if it doesn't exist."""
            try:
                return p.stat().st_mtime_ns

            except FileNotFoundError:
                return 0

        return "-".join(str(mtime(p)) for p in self._token_paths())

    def get(self, key: str) -> Any | None:
        """Get a cached value by key.

        Args:
            key: The cache key.

        Returns:
            The cached value, or None if not found.
        """
        f: Path = self._file(key)
        if not f.exists():
            return None

        try:
            raw: bytes = f.read_bytes()

        except OSError as e:
            log.exception(
                event="cache_read_error",
                key=key,
                namespace=self.cache_path.name,
            )
            raise CacheError(
                key=key,
                namespace=self.cache_path.name,
                operation="read",
                path=str(f),
            ) from e

        try:
            data: Any = msgspec.json.decode(raw)

        except msgspec.DecodeError:
            log.warning(
                event="cache_corrupted",
                key=key,
                namespace=self.cache_path.name,
                exc_info=True,
            )
            return None

        if not isinstance(data, dict):
            log.warning(
                event="cache_corrupted",
                key=key,
                namespace=self.cache_path.name,
                reason="payload is not an object",
            )
            return None

        if self._update_token() == data.get("_token"):
            log.debug(event="cache_hit", key=key, namespace=self.cache_path.name)
            return data.get("value")

        log.debug(event="cache_invalid", key=key, namespace=self.cache_path.name)
        return None

    def set(self, key: str, value: Any) -> None:
        """Set a cached value by key.

        Args:
            key: The cache key.
            value: The value to cache.
        """
        f: Path = self._file(key)
        now = int(time.time())
        token: str = self._update_token()
        start: float = time.perf_counter()

        try:
            f.write_bytes(
                msgspec.json.encode({"_ts": now, "_token": token, "value": value})
            )
            duration_ms = int((time.perf_counter() - start) * 1000)
            log.info(
                event="cache_set",
                key=key,
                namespace=self.cache_path.name,
                duration_ms=duration_ms,
            )

        except Exception as e:
            log.exception(
                event="cache_write_error",
                key=key,
                namespace=self.cache_path.name,
                error=str(e),
            )
            raise CacheError(
                key=key,
                namespace=self.cache_path.name,
                operation="write",
                path=str(f),
            ) from e

    def delete(self, key: str) -> None:
        """Delete a cached value by key, if it exists."""
        try:
            self._file(key).unlink()

        except FileNotFoundError:
            pass


class CacheManager:
    """Derives the installed package info from the filesystem and the catalog.

    The installed records are cached under a single token-invalidated key, and the
    join against the catalog is computed on read.
    """

    _RECORDS_KEY = "installed_records"

    def __init__(
        self,
        cache: Cache,
        catalog: Catalog,
        env: BreweryENV | None = None,
    ) -> None:
        """Initialise with a Cache instance, catalog, and optional environment.

        Args:
            cache: File-based cache to use for FS record cache.
            catalog: A Catalog instance to use for resolving package details.
            env: Optional BreweryENV instance for environment-specific paths.
        """
        self.cache: Cache = cache
        self.catalog: Catalog = catalog
        self.env: BreweryENV | None = env

        log.debug(event="cache_manager_initialised")

    def installed_records(self) -> list[InstalledRecord]:
        """Return installed records from cache, or scan if not cached.

        Returns:
            A list of InstalledRecord instances for the installed packages.
        """
        cached: Any = self.cache.get(self._RECORDS_KEY)
        if cached is not None:
            try:
                return [InstalledRecord._record_from_cache_dict(d) for d in cached]

            # Rebuild a payload written by an older/truncated record schema
            except Exception:
                log.warning(
                    event="installed_records_unreadable",
                    key=self._RECORDS_KEY,
                    exc_info=True,
                )

        records: list[InstalledRecord] = scan_installed(env=self.env)
        attach_sizes(records=records)

        self.cache.set(
            self._RECORDS_KEY,
            [InstalledRecord._record_to_cache_dict(r) for r in records],
        )

        return records

    def installed_packages(self, kind: PackageKind | None = None) -> list[Package]:
        """Return merged installed packages, optionally filtered by kind.

        Args:
            kind: Optional PackageKind to filter by.

        Returns:
            A list of Package instances, sorted by kind, then name.
        """
        from brewery.core.merge import merge

        records: list[InstalledRecord] = self.installed_records()
        packages: list[Package] = merge(records, self.catalog)

        if kind is not None:
            packages = [p for p in packages if p.kind == kind]

        packages.sort(key=lambda p: (p.kind.value, p.name))

        return packages

    def find_installed(
        self, name: str, kind: PackageKind | None = None
    ) -> Package | None:
        """Return one installed package by name, merging only that record.

        Args:
            name: Package name or cask token.
            kind: Optional kind constraint.

        Returns:
            The merged Package, or None if no installed record matches.
        """
        from brewery.core.merge import merge_one

        records: list[InstalledRecord] = self.installed_records()
        match: InstalledRecord | None = next(
            (r for r in records if r.name == name and (kind is None or r.kind == kind)),
            None,
        )
        return merge_one(match, self.catalog) if match is not None else None

    def invalidate(self) -> None:
        """Invalidate FS cache so it is rebuilt on next access."""
        self.cache.delete(self._RECORDS_KEY)
        log.debug(event="installed_records_invalidated")
