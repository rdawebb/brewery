"""Download bottle manifests for extraction/install information."""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx2
import orjson

from brewery.core.errors import ManifestFetchError, ManifestParseError
from brewery.core.host import current_platform
from brewery.core.retry import RETRYABLE_STATUS, retry_async

GHCR_BASE = "https://ghcr.io/v2/homebrew/core"

_ANON_BEARER = "QQ=="
_INDEX_ACCEPT = "application/vnd.oci.image.index.v1+json"

_TAB_ANNOTATION = "sh.brew.tab"
_DIGEST_ANNOTATION = "sh.brew.bottle.digest"
_PATH_EXEC_ANNOTATION = "sh.brew.path_exec_files"
_INSTALLED_SIZE_ANNOTATION = "sh.brew.bottle.installed_size"


@dataclass(frozen=True)
class BottleTabInfo:
    """The build-time tab brew writes (mostly verbatim) into the receipt.

    `arch` and `built_on` are None for `all` bottles; the receipt fills
    arch from the host and writes built_on as null in that case.
    """

    homebrew_version: str
    changed_files: list[str]  # Text-substituted relocation list (relative paths)
    source_modified_time: int
    compiler: str
    runtime_dependencies: list[dict]  # Tab shape: receipt strips compatibility_version
    arch: str | None = None
    built_on: dict[str, object] | None = None
    path_exec_files: list[str] = field(default_factory=list)
    installed_size: int | None = None


def image_formula_name(name: str) -> str:
    """brew's GitHubPackages.image_formula_name: '@' -> '/', lowercased.

    e.g. 'openssl@3' -> 'openssl/3', 'node' -> 'node'.

    Args:
        name: The formula name as it appears in the catalog.

    Returns:
        The GHCR image path segment for the formula.
    """
    return name.lower().replace("@", "/")


def _os_major(os_version: str) -> int | None:
    """Major macOS number from an OCI `os.version` string ('macOS 14.8' -> 14).

    Args:
        os_version: The `os.version` field from an OCI platform descriptor,
            e.g. `'macOS 14.8'`.

    Returns:
        The integer major version, or `None` if the string cannot be parsed.
    """
    parts = os_version.split()
    if not parts:
        return None

    try:
        return int(parts[-1].split(".")[0])

    except ValueError:
        return None


def _os_sort_key(os_version: str) -> tuple[int, ...]:
    """Sortable version tuple from an OCI `os.version` ('macOS 14.8' -> (14, 8)).

    Args:
        os_version: The `os.version` field from an OCI platform descriptor,
            e.g. `'macOS 14.8'`.

    Returns:
        A tuple of integers suitable for comparison, or an empty tuple if the
        string cannot be parsed.
    """
    parts = os_version.split()
    if not parts:
        return ()

    out: list[int] = []
    for n in parts[-1].split("."):
        try:
            out.append(int(n))

        except ValueError:
            out.append(0)

    return tuple(out)


def select_bottle_manifest(
    manifests: list,
    bottle_sha256: str,
    *,
    oci_arch: str,
    platform_os: str,
    os_major: int | None = None,
) -> dict | None:
    """Pick the manifest entry for the host's bottle.

    A bottle's blob can be shared across platforms: `:any_skip_relocation` and
    `all` bottles reuse one tarball for several OS versions (and sometimes
    arches), so several index entries carry the same `sh.brew.bottle.digest`
    while each holds its own per-platform `sh.brew.tab` (distinct `built_on`,
    arch, etc.). Matching on the digest alone is ambiguous -- the first match may
    be a different platform's entry -- so we disambiguate by host arch and (on
    macOS) OS version the way brew selects a bottle. For a normal per-platform
    bottle the digest is unique and the first branch returns immediately.

    Args:
        manifests: The `manifests` array from an OCI image index.
        bottle_sha256: The expected bottle blob digest from the catalog (with or
            without the `sha256:` prefix).
        oci_arch: OCI architecture string for the host, e.g. `'arm64'`.
        platform_os: Host OS discriminator (`"macos"` | `"linux"`).
        os_major: Host macOS major version number, e.g. `14`. Ignored on Linux.

    Returns:
        The matching manifest dict, or `None` if no digest match is found.
    """
    want = bottle_sha256.removeprefix("sha256:").lower()
    matches = [
        m
        for m in manifests
        if isinstance(m, dict)
        and (m.get("annotations") or {}).get(_DIGEST_ANNOTATION, "").lower() == want
    ]

    if len(matches) <= 1:
        return matches[0] if matches else None

    def plat(m: dict) -> dict:
        """Return manifest `m`'s platform, or an empty dict."""
        return m.get("platform") or {}

    pool = [m for m in matches if plat(m).get("architecture") == oci_arch] or matches

    if platform_os == "linux":
        # Linux manifests carry `platform.os == "linux"` and no macOS-style
        # `os.version`; arch (plus os) is the only discriminator.
        linux_pool = [m for m in pool if plat(m).get("os") == "linux"]
        return (linux_pool or pool)[0]

    # macOS: exact host major wins (newest point release if several share it);
    # else the newest major not exceeding the host (brew's forward-compatible
    # fallback); else the newest available.
    exact = [m for m in pool if _os_major(plat(m).get("os.version", "")) == os_major]
    if exact:
        return max(exact, key=lambda m: _os_sort_key(plat(m).get("os.version", "")))

    not_newer = [
        m
        for m in pool
        if os_major is not None
        and (maj := _os_major(plat(m).get("os.version", ""))) is not None
        and maj <= os_major
    ]

    if not_newer:
        return max(not_newer, key=lambda m: _os_sort_key(plat(m).get("os.version", "")))

    return max(pool, key=lambda m: _os_sort_key(plat(m).get("os.version", "")))


def manifest_tag(version: str, revision: int = 0, rebuild: int = 0) -> str:
    """OCI tag for the image index: pkg_version, with '_<revision>' when revision > 0.

    Args:
        version: The stable version string from the catalog.
        revision: The formula revision; omit or pass 0 for the base version.
        rebuild: The bottle rebuild counter; appended as `-<rebuild>` when
            non-zero.

    Returns:
        The OCI tag string to use when fetching the image index from GHCR.
    """
    tag = f"{version}_{revision}" if revision else version
    if rebuild:
        tag += f"-{rebuild}"

    return tag


def _index_retryable(exc: Exception) -> bool:
    """Whether a manifest-index GET failure is worth another attempt.

    Args:
        exc: The exception raised by the GET.

    Returns:
        True for connection-level failures and retryable statuses; False for
        genuine ones such as 404.
    """
    if isinstance(exc, httpx2.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STATUS

    return isinstance(exc, httpx2.TransportError)


async def _get_index_with_retry(
    client: httpx2.AsyncClient, url: str, headers: dict, *, attempts: int = 3
) -> httpx2.Response:
    """GET the manifest index, retrying transient failures with exponential backoff.

    Args:
        client: The shared async HTTP client to use for the request.
        url: The full GHCR manifest URL to fetch.
        headers: Request headers (Authorization, Accept) to include.
        attempts: Total number of GETs, including the first.

    Returns:
        The successful `httpx2.Response` object.

    Raises:
        httpx2.HTTPStatusError: On a non-retryable HTTP error (e.g. 404).
        httpx2.TransportError: If all retry attempts are exhausted due to
            connection-level failures.
    """

    async def get() -> httpx2.Response:
        """GET `url`, raising on an HTTP error status."""
        resp = await client.get(url, headers=headers, follow_redirects=True)
        resp.raise_for_status()

        return resp

    return await retry_async(
        get,
        retry_on=_index_retryable,
        attempts=attempts,
        base=0.5,
        jitter=0.25,
        label="manifest index",
    )


async def fetch_bottle_tab(
    client: httpx2.AsyncClient,
    *,
    name: str,
    version: str,
    bottle_sha256: str,
    revision: int = 0,
    rebuild: int = 0,
) -> BottleTabInfo:
    """Fetch the ghcr image index and lift the CI tab for the matching bottle.

    Args:
        client: Shared async client (anonymous).
        name: Formula name
        version: Stable version string from the catalog (versions.stable).
        bottle_sha256: The bottle blob sha256 from the catalog.
        revision: Formula revision, if any.

    Returns:
        BottleTabInfo with the bottle-intrinsic receipt fields (+ extras).

    Raises:
        ManifestFetchError: manifest index could not be retrieved from GHCR.
        ManifestParseError: index has unexpected structure, no digest match,
            or tab is missing/unparseable.
    """
    image = image_formula_name(name)
    tag = manifest_tag(version, revision, rebuild)
    url = f"{GHCR_BASE}/{image}/manifests/{tag}"

    try:
        resp = await _get_index_with_retry(
            client,
            url,
            {
                "Authorization": f"Bearer {_ANON_BEARER}",
                "Accept": _INDEX_ACCEPT,
            },
        )
        index = orjson.loads(resp.content)

    except (httpx2.HTTPError, orjson.JSONDecodeError) as exc:
        raise ManifestFetchError(
            f"manifest fetch failed: {exc}", name=name, tag=tag
        ) from exc

    manifests = index.get("manifests")
    if not isinstance(manifests, list):
        raise ManifestParseError("no manifests array in index", name=name, tag=tag)

    p = current_platform()
    if p is None:
        raise ManifestParseError(
            "cannot select a bottle: host platform is unresolvable", name=name, tag=tag
        )
    entry = select_bottle_manifest(
        manifests,
        bottle_sha256,
        oci_arch=p.arch,
        platform_os=p.os,
        os_major=p.macos_major,
    )

    if entry is None:
        want = bottle_sha256.removeprefix("sha256:").lower()
        raise ManifestParseError(
            f"no manifest matching bottle digest {want[:12]}…", name=name, tag=tag
        )

    ann = entry["annotations"]

    raw_tab = ann.get(_TAB_ANNOTATION)
    if not raw_tab:
        raise ManifestParseError(f"missing {_TAB_ANNOTATION}", name=name, tag=tag)

    try:
        tab = orjson.loads(raw_tab)

    except orjson.JSONDecodeError as exc:
        raise ManifestParseError(
            f"unparseable {_TAB_ANNOTATION}: {exc}", name=name, tag=tag
        ) from exc

    path_exec = ann.get(_PATH_EXEC_ANNOTATION)
    raw_size = ann.get(_INSTALLED_SIZE_ANNOTATION)

    return parse_tab(
        tab,
        name=name,
        tag=tag,
        path_exec_files=path_exec.split(",") if path_exec else [],
        installed_size=int(raw_size) if raw_size else None,
    )


def parse_tab(
    tab: object,
    *,
    name: str,
    tag: str,
    path_exec_files: list[str] | None = None,
    installed_size: int | None = None,
) -> BottleTabInfo:
    """Lift the receipt fields from a bottle's build-time tab.

    Args:
        tab: The decoded tab, from a manifest annotation or the bottle repo's index.
        name: Formula name, for errors.
        tag: Manifest tag, for errors.
        path_exec_files: The manifest's path-exec annotation, if any.
        installed_size: The manifest's installed-size annotation, if any.

    Returns:
        BottleTabInfo with the bottle-intrinsic receipt fields.

    Raises:
        ManifestParseError: A required tab field is missing or malformed.
    """
    if not isinstance(tab, dict):
        raise ManifestParseError("tab is not an object", name=name, tag=tag)

    # Required tab fields (present on both platform and all bottles)
    try:
        homebrew_version = tab["homebrew_version"]
        source_modified_time = int(tab["source_modified_time"])
        compiler = tab["compiler"]

    except (KeyError, TypeError, ValueError) as exc:
        raise ManifestParseError(
            f"incomplete {_TAB_ANNOTATION}: {exc}", name=name, tag=tag
        ) from exc

    # Optional on all bottles: arch and built_on are absent
    arch = tab.get("arch")
    built_on = tab.get("built_on") or None  # Normalise {} -> None

    changed_files = list(tab.get("changed_files") or [])
    runtime_dependencies = list(tab.get("runtime_dependencies") or [])

    return BottleTabInfo(
        homebrew_version=homebrew_version,
        changed_files=changed_files,
        source_modified_time=source_modified_time,
        compiler=compiler,
        runtime_dependencies=runtime_dependencies,
        arch=arch,
        built_on=built_on,
        path_exec_files=path_exec_files or [],
        installed_size=installed_size,
    )
