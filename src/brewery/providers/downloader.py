"""Download bottles and cask payloads into a content-addressed cache."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx2

from brewery.core.errors import DownloadError, SysError
from brewery.core.retry import RETRYABLE_STATUS, retry_async

# Homebrew's hardcoded anonymous bearer for pulling bottles from ghcr.io
DEFAULT_GHCR_TOKEN = "QQ=="
_GHCR_HOSTS = frozenset({"ghcr.io"})

# A cask's `sha256 :no_check`: fetched unverified
NO_CHECK = "no_check"
_OCI_LAYER_ACCEPT = "application/vnd.oci.image.layer.v1.tar+gzip"
_CHUNK = 1_048_576  # 1 MiB
_FORM = "application/x-www-form-urlencoded"  # As curl's `-d`

# Hard ceiling on a downloaded bottle: the sha256 can only be checked once the
# whole body is on disk, so a hostile or wedged response fills the disk before
# integrity is ever consulted; set well above any real bottle
_MAX_BOTTLE_BYTES = 8_589_934_592  # 8 GiB

# (downloaded_bytes, total_bytes_or_None)
ProgressCb = Callable[[int, "int | None"], None]


class _RetryableStatus(Exception):
    """Internal: a retryable HTTP status was received; signals the retry loop."""

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"HTTP {status}")


@dataclass(frozen=True)
class BottleRef:
    """Reference to a Homebrew bottle.

    Attributes:
        name: The name of the bottle.
        url: The download URL of the bottle.
        sha256: The expected SHA256 checksum of the bottle, or `NO_CHECK`.
        headers: Extra (name, value) request headers, such as a cask's referer.
        method: The HTTP method, POST for a cask's `using: :post`.
        data: The form-encoded body to send, or None for none.
    """

    name: str
    url: str
    sha256: str  # Lowercase hex
    headers: tuple[tuple[str, str], ...] = ()
    method: str = "GET"
    data: str | None = None

    @property
    def key(self) -> str:
        """Get the cache key for a bottle.

        Returns:
            The digest, or the URL's digest when there is none to check.
        """
        if self.sha256 == NO_CHECK:
            return hashlib.sha256(self.url.encode()).hexdigest()

        return self.sha256


def _sha256_file(path: Path) -> str:
    """Calculate the SHA256 checksum of a file.

    Args:
        path: The path to the file.

    Returns:
        The lowercase hex digest of the file's SHA256 checksum.
    """
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)

    return h.hexdigest()


class Downloader:
    def __init__(
        self,
        cache_dir: Path,
        client: httpx2.AsyncClient | None = None,
        *,
        token: str = DEFAULT_GHCR_TOKEN,
        max_concurrency: int = 8,
        max_retries: int = 3,
        verify_cached: bool = False,
    ) -> None:
        """
        Initialise the downloader.

        Args:
            cache_dir: The directory to use for caching downloaded bottles.
            client: The HTTP client to use for downloading bottles.
            token: The GitHub Container Registry token to use for authentication.
            max_concurrency: The maximum number of concurrent downloads.
            max_retries: The maximum number of retry attempts for failed downloads.
        """
        self._cache_dir = Path(cache_dir)
        self._client = client
        self._token = token
        self._sem = asyncio.Semaphore(max_concurrency)
        self._max_retries = max_retries
        self._verify_cached = verify_cached

    def cache_path(self, sha256: str) -> Path:
        """Return the cache path for a bottle with the given SHA256 checksum.

        This is a path join only: neither the file nor its parent directory is
        guaranteed to exist, `fetch` creates the cache directory.

        Args:
            sha256: The SHA256 checksum of the bottle.

        Returns:
            The cache path for the bottle.
        """
        return self._cache_dir / sha256

    def _headers(self, url: str) -> dict[str, str]:
        """Return the headers to use for a request to the given URL.

        Args:
            url: The URL to request.

        Returns:
            The headers to include in the request, none for a vendor host.
        """
        if urlsplit(url).hostname not in _GHCR_HOSTS:
            return {}

        headers = {"Accept": _OCI_LAYER_ACCEPT}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        return headers

    async def fetch(
        self, ref: BottleRef, *, on_progress: ProgressCb | None = None
    ) -> Path:
        """Return the cached path for `ref`, downloading if necessary.

        Args:
            ref: The bottle reference to fetch.
            on_progress: A callback function to report download progress.

        Returns:
            The path to the cached bottle.
        """
        # Ensure the cache directory exists before downloading
        self._cache_dir.mkdir(parents=True, exist_ok=True)

        dest = self.cache_path(ref.key)
        if dest.exists():
            if (
                not self._verify_cached
                or ref.sha256 == NO_CHECK
                or _sha256_file(dest) == ref.sha256
            ):
                return dest

            dest.unlink()  # Corrupt entry; re-download

        async with self._sem:
            return await self._download(ref, dest, on_progress)

    async def _download(
        self, ref: BottleRef, dest: Path, on_progress: ProgressCb | None
    ) -> Path:
        """Download a bottle and return its cached path.

        Args:
            ref: The bottle reference to download.
            dest: The destination path for the downloaded bottle.
            on_progress: A callback function to report download progress.

        Returns:
            The path to the cached bottle.
        """
        try:
            return await retry_async(
                functools.partial(self._attempt, ref, dest, on_progress),
                retry_on=lambda exc: isinstance(
                    exc, (httpx2.TransportError, _RetryableStatus)
                ),
                attempts=self._max_retries,
                base=1.0,
                cap=8.0,
                label=f"download {ref.name}",
            )

        except (httpx2.TransportError, _RetryableStatus) as exc:
            raise DownloadError(
                f"failed after {self._max_retries} attempts: {exc}",
                name=ref.name,
                url=ref.url,
            ) from exc

    async def _attempt(
        self, ref: BottleRef, dest: Path, on_progress: ProgressCb | None
    ) -> Path:
        """Download a bottle and return its cached path.

        Args:
            ref: The bottle reference to download.
            dest: The destination path for the downloaded bottle.
            on_progress: A callback function to report download progress.

        Returns:
            The path to the cached bottle.
        """
        if self._client is None:
            raise SysError("HTTP client is not initialised.")

        hasher = hashlib.sha256()
        fd, tmp_name = tempfile.mkstemp(dir=self._cache_dir, suffix=".part")
        tmp = Path(tmp_name)
        downloaded = 0
        try:
            with os.fdopen(fd, "wb") as out:
                form = {} if ref.data is None else {"Content-Type": _FORM}
                async with self._client.stream(
                    ref.method,
                    ref.url,
                    headers={**self._headers(ref.url), **form, **dict(ref.headers)},
                    content=ref.data,
                    follow_redirects=True,
                ) as resp:
                    if resp.status_code in RETRYABLE_STATUS:
                        raise _RetryableStatus(resp.status_code)

                    resp.raise_for_status()
                    total = int(resp.headers.get("Content-Length", 0)) or None

                    # Trust the advertised length only as far as the hard cap;
                    # an absent or oversized Content-Length falls back to it
                    ceiling = min(total or _MAX_BOTTLE_BYTES, _MAX_BOTTLE_BYTES)

                    async for chunk in resp.aiter_bytes(_CHUNK):
                        downloaded += len(chunk)
                        if downloaded > ceiling:
                            raise DownloadError(
                                f"response exceeds {ceiling} bytes; aborting",
                                name=ref.name,
                                url=ref.url,
                            )

                        out.write(chunk)
                        hasher.update(chunk)
                        if on_progress is not None:
                            on_progress(downloaded, total)

            digest = hasher.hexdigest()
            if ref.sha256 != NO_CHECK and digest != ref.sha256:
                raise DownloadError(
                    f"sha256 mismatch: expected {ref.sha256}, got {digest}",
                    name=ref.name,
                    url=ref.url,
                )
            os.replace(tmp, dest)  # Atomic publish into the content-addressed cache

            return dest

        except httpx2.HTTPStatusError as exc:
            raise DownloadError(
                f"HTTP {exc.response.status_code}", name=ref.name, url=ref.url
            ) from exc

        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)  # No-op after a successful replace
