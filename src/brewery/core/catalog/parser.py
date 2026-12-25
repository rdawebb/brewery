"""Catalog JSON parser and writer for formulae and casks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Literal

import msgspec

from brewery.core.catalog.store import Catalog
from brewery.core.errors import CatalogFetchError
from brewery.core.host import Platform, current_platform, is_intel_mac
from brewery.core.logging import BreweryLogger, get_logger
from brewery.core.settings import load_settings

log: BreweryLogger = get_logger(name=__name__)

# macOS major version -> Homebrew bottle codename
_MACOS_CODENAMES: dict[int, str] = {
    27: "golden_gate",
    26: "tahoe",
    15: "sequoia",
    14: "sonoma",
    13: "ventura",
    12: "monterey",
    11: "big_sur",
}

_MACOS_MAJORS_DESC: tuple[int, ...] = tuple(sorted(_MACOS_CODENAMES, reverse=True))

_CODENAME_MAJORS: dict[str, int] = {v: k for k, v in _MACOS_CODENAMES.items()}

# The macOS the bottle repo builds for; fixed, as the formula feed may load without/before
# the repo's index
_REPO_MAJOR = _CODENAME_MAJORS["sequoia"]

_ANY_TAG = "all"  # The :any / :any_skip_relocation bottle, arch-independent

_NonEmpty = Annotated[str, msgspec.Meta(min_length=1)]


class _RepoIndex(msgspec.Struct):
    """The bottle repo's `index.json`; bottles stay loose so a bad entry is skipped."""

    schema: Literal[1]
    root_url: str
    tag: str
    bottles: Annotated[dict[str, Any], msgspec.Meta(min_length=1)]


class _RepoBottle(msgspec.Struct):
    """One bottle repo index entry: the fields a pour needs."""

    version: _NonEmpty
    sha256: _NonEmpty
    image: _NonEmpty
    tab: dict[str, Any]  # Kept as is for the catalog; parse_tab() checks types
    revision: int = 0
    rebuild: int = 0
    cellar: str | None = None
    source_url: str | None = None


@dataclass(frozen=True, slots=True)
class Bottle:
    """A resolved bottle for one platform."""

    url: str | None
    sha256: str | None
    cellar: str | None  # :any_skip_relocation | :any | <path>
    tag: str  # The tag it was picked under, e.g. `sonoma` | `all`


def _macos_tag(arch: str, codename: str) -> str:
    """Build a bottle tag for a macOS codename.

    Apple Silicon prefixes the arch, while Intel uses the bare codename.

    Args:
        arch: The CPU architecture.
        codename: The macOS codename.

    Returns:
        The bottle tag.
    """
    return f"arm64_{codename}" if arch == "arm64" else codename


def _linux_tag(arch: str) -> str:
    """Build the Linux bottle tag for an arch.

    Homebrew uses the raw machine name, e.g. `x86_64_linux` / `arm64_linux`.

    Args:
        arch: The CPU architecture (`"amd64"` | `"arm64"`).

    Returns:
        The Linux bottle tag.
    """
    machine = "x86_64" if arch == "amd64" else arch
    return f"{machine}_linux"


def candidate_tags(platform: Platform) -> list[str]:
    """Bottle tags to try, in preference order, for a platform.

    Args:
        platform: The current platform.

    Returns:
        The list of candidate tags.
    """
    if platform.os == "linux":
        return [_linux_tag(platform.arch), _ANY_TAG]

    tags: list[str] = [
        _macos_tag(arch=platform.arch, codename=_MACOS_CODENAMES[major])
        for major in _MACOS_MAJORS_DESC
        if platform.macos_major is not None and major <= platform.macos_major
    ]
    tags.append(_ANY_TAG)

    return tags


def platform_tag(platform: Platform) -> str:
    """The canonical exact tag for the current platform (stored in meta).

    Args:
        platform: The current platform.

    Returns:
        The canonical exact tag for the current platform.
    """
    if platform.os == "linux":
        return _linux_tag(platform.arch)

    codename: str = _MACOS_CODENAMES.get(
        platform.macos_major, str(platform.macos_major)
    )

    return _macos_tag(arch=platform.arch, codename=codename)


def resolve_bottle(files: dict[str, Any], platform: Platform | None) -> Bottle | None:
    """Resolve the best bottle for the platform from a `files` map.

    Args:
        files: `bottle.stable.files` keyed by tag.
        platform: The current platform, or None (source-only -> no bottle).

    Returns:
        The resolved Bottle, or None if no usable bottle exists.
    """
    if not files or platform is None:
        return None

    for tag in candidate_tags(platform=platform):
        entry = files.get(tag)
        if entry:
            return Bottle(
                url=entry.get("url"),
                sha256=entry.get("sha256"),
                cellar=entry.get("cellar"),
                tag=tag,
            )

    return None


def _decode_feed(name: str, body: bytes) -> list[Any]:
    """Decode a full-feed body, refusing anything that would empty the catalog.

    Args:
        name: Feed name, for the error context ("formula" | "cask").
        body: Raw (decoded) feed bytes.

    Returns:
        The decoded feed entries.

    Raises:
        CatalogFetchError: The body is not valid JSON, is not a list, or is empty.
    """
    try:
        entries: Any = msgspec.json.decode(body)

    except msgspec.DecodeError as e:
        raise CatalogFetchError(
            message=f"Catalog feed '{name}' is not valid JSON",
            context={"feed": name, "bytes": len(body), "error": str(e)},
        ) from e

    if not isinstance(entries, list) or not entries:
        raise CatalogFetchError(
            message=f"Catalog feed '{name}' is empty or malformed; refusing to load",
            context={"feed": name, "bytes": len(body), "type": type(entries).__name__},
        )

    return entries


def load_formulae(
    catalog: Catalog, body: bytes, platform: Platform | None = None
) -> int:
    """Parse a `formula.json` body and write the formula catalog.

    Args:
        catalog: The catalog store to write into.
        body: Raw (decoded) `formula.json` bytes.
        platform: Platform for bottle resolution; auto-detected if None.

    Returns:
        The number of formulae written.

    Raises:
        CatalogFetchError: The body is empty or malformed.
    """
    resolved: Platform | None = platform or current_platform()
    entries: list[Any] = _decode_feed(name="formula", body=body)
    repo_on = is_intel_mac(resolved) and bool(load_settings().bottles.repo_url)

    formulae: list[dict[str, Any]] = []
    deps: list[dict[str, Any]] = []
    aliases: list[dict[str, Any]] = []

    for obj in entries:
        parsed = _parse_formula(obj=obj, platform=resolved, repo_on=repo_on)
        if parsed is None:
            log.warning(event="formula_malformed", name=obj.get("name"))
            continue

        row, obj_deps, obj_aliases = parsed
        formulae.append(row)
        deps.extend(obj_deps)
        aliases.extend(obj_aliases)

    catalog.write_formulae(formulae=formulae, deps=deps, aliases=aliases)
    if resolved is not None:
        catalog.set_meta("platform_tag", platform_tag(platform=resolved))

    return len(formulae)


def load_casks(catalog: Catalog, body: bytes, platform: Platform | None = None) -> int:
    """Parse a `cask.json` body and write the cask catalog.

    Args:
        catalog: The catalog store to write into.
        body: Raw (decoded) `cask.json` bytes.
        platform: Platform whose variation to apply; auto-detected if None.

    Returns:
        The number of casks written.

    Raises:
        CatalogFetchError: The body is empty or malformed.
    """
    resolved: Platform | None = platform or current_platform()
    tag: str | None = platform_tag(platform=resolved) if resolved else None
    entries: list[Any] = _decode_feed(name="cask", body=body)
    casks: list[dict[str, Any]] = [_parse_cask(obj=obj, tag=tag) for obj in entries]
    catalog.write_casks(casks=casks)

    return len(casks)


def load_repo_bottles(catalog: Catalog, body: bytes) -> int:
    """Parse the bottle repo's `index.json` body and write its rows.

    Args:
        catalog: The catalog store to write into.
        body: Raw (decoded) `index.json` bytes.

    Returns:
        The number of bottles written.

    Raises:
        CatalogFetchError: The body is not JSON, has an unknown schema, or is empty.
    """
    try:
        index = msgspec.json.decode(body, type=_RepoIndex)

    except msgspec.ValidationError as e:
        raise CatalogFetchError(
            message="Bottle repo index is empty or malformed; refusing to load",
            context={"feed": "bottles", "error": str(e)},
        ) from e

    except msgspec.DecodeError as e:
        raise CatalogFetchError(
            message="Bottle repo index is not valid JSON",
            context={"feed": "bottles", "bytes": len(body), "error": str(e)},
        ) from e

    rows: list[dict[str, Any]] = []
    for name, obj in index.bottles.items():
        row = _parse_repo_bottle(name=name, obj=obj)
        if row is None:
            log.warning(event="repo_bottle_malformed", name=name)
            continue

        rows.append(row)

    catalog.write_repo_bottles(
        bottles=rows, root_url=index.root_url.rstrip("/"), tag=index.tag
    )

    return len(rows)


def _parse_repo_bottle(name: str, obj: Any) -> dict[str, Any] | None:
    """Trim one index entry to its repo_bottle row.

    Args:
        name: The formula name the entry is keyed by.
        obj: The index entry.

    Returns:
        The row, or None if a field the pour needs (tab included) is missing.
    """
    try:
        bottle = msgspec.convert(obj, _RepoBottle)

    except msgspec.ValidationError:
        return None

    # The tab fields parse_tab requires; it checks their types at pour time
    if not bottle.tab.keys() >= {
        "homebrew_version",
        "source_modified_time",
        "compiler",
    }:
        return None

    return {
        "name": name,
        "version": bottle.version,
        "revision": bottle.revision,
        "rebuild": bottle.rebuild,
        "sha256": bottle.sha256,
        "cellar": bottle.cellar,
        "image": bottle.image,
        "source_url": bottle.source_url,
        "tab": _json_text(bottle.tab),
    }


def _parse_formula(
    obj: dict[str, Any], platform: Platform | None, *, repo_on: bool = False
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Trim one formula entry to its catalog row, deps, and alias rows.

    Args:
        obj: The formula object to parse.
        platform: The current platform, or None (source-only -> no bottle).
        repo_on: Whether the bottle repo may supply a bottle core doesn't have.

    Returns:
        A tuple of the catalog row, deps, and alias rows, or None if an
        integer field isn't an int (a NOT NULL column would fail the whole feed).
    """
    name: str = obj["name"]
    tag: str | None = platform_tag(platform=platform) if platform else None
    if tag and (variation := (obj.get("variations") or {}).get(tag)):
        obj = obj | variation

    versions: dict[str, Any] = obj.get("versions") or {}
    bottle_stable: dict[str, Any] = (obj.get("bottle") or {}).get("stable") or {}
    if (
        not all(type(obj.get(k, 0)) is int for k in ("revision", "version_scheme"))
        or type(bottle_stable.get("rebuild", 0)) is not int
    ):
        return None

    bottle: Bottle | None = resolve_bottle(
        files=bottle_stable.get("files") or {}, platform=platform
    )

    row: dict[str, Any] = {
        "name": name,
        "desc": obj.get("desc"),
        "homepage": obj.get("homepage"),
        "tap": obj.get("tap"),
        "version": versions.get("stable") or "",
        "revision": obj.get("revision", 0),
        "version_scheme": obj.get("version_scheme", 0),
        "keg_only": bool(obj.get("keg_only", False)),
        "has_service": bool(obj.get("service")),
        # Core has migrated to declarative `post_install_steps`, so the older
        # `post_install_defined` flag is false everywhere; both still gate the hook
        "post_install": bool(
            obj.get("post_install_defined", False) or obj.get("post_install_steps")
        ),
        "post_install_steps": _json_text(obj.get("post_install_steps")),
        "bottle_url": bottle.url if bottle else None,
        "bottle_sha256": bottle.sha256 if bottle else None,
        "bottle_cellar": bottle.cellar if bottle else None,
        "bottle_rebuild": bottle_stable.get("rebuild", 0),
        "deprecated": bool(obj.get("deprecated", False)),
        "disabled": bool(obj.get("disabled", False)),
        **_status(obj),
    }

    dep_names: list[str] = list(obj.get("dependencies") or [])
    build_names: list[str] = list(obj.get("build_dependencies") or [])

    if platform is not None:
        # A pour runs against the macOS its bottle was built for; `all`, or against
        # the host for source builds; None on Linux
        codename: str = bottle.tag.removeprefix("arm64_") if bottle else ""
        os_major = _CODENAME_MAJORS.get(codename, platform.macos_major)
        if repo_on and bottle is None and os_major is not None:
            # A build gets these too, though it may not need them
            os_major = min(os_major, _REPO_MAJOR)

        dep_names += _uses_from_macos_deps(obj=obj, os_major=os_major, kind="runtime")
        build_names += _uses_from_macos_deps(
            obj=obj, os_major=platform.macos_major, kind="build"
        )

    obj_deps: list[dict[str, Any]] = [
        {"pkg": name, "dep": dep, "kind": kind}
        for kind, names in (("runtime", dep_names), ("build", build_names))
        for dep in names
    ]

    # Aliases and oldnames both resolve to the canonical name
    alias_names: list[str] = [
        *(obj.get("aliases") or []),
        *(obj.get("oldnames") or []),
    ]

    obj_aliases: list[dict[str, Any]] = [
        {"alias": alias, "name": name} for alias in alias_names
    ]

    return row, obj_deps, obj_aliases


def _uses_from_macos_deps(
    obj: dict[str, Any], os_major: int | None, kind: str
) -> list[str]:
    """The `uses_from_macos` dependencies of one kind that Homebrew must supply.

    Dependencies are included only when `since` version is known and is newer than
    `os_major`; unrecognised or absent `since` bounds are treated as available on
    every macOS version; test-only dependencies are excluded; Linux includes all deps.

    Args:
        obj: The formula object, with the host's variation applied.
        os_major: The effective macOS major version, or None off macOS.
        kind: The kind to return, "runtime" or "build".

    Returns:
        The dep names Homebrew must supply.
    """
    deps: list[str] = []
    for entry, bounds in zip(
        obj.get("uses_from_macos") or [],
        obj.get("uses_from_macos_bounds") or [],
        strict=False,
    ):
        if isinstance(entry, dict):
            ((dep, tags),) = entry.items()
            tags = [tags] if isinstance(tags, str) else tags

        else:
            dep, tags = entry, []

        entry_kind = next((t for t in ("build", "test") if t in tags), "runtime")
        if entry_kind != kind:
            continue

        since: int | None = _CODENAME_MAJORS.get((bounds or {}).get("since"))

        if os_major is None or (since is not None and since > os_major):
            deps.append(dep)

    return deps


def _parse_cask(obj: dict[str, Any], tag: str | None = None) -> dict[str, Any]:
    """Trim one cask entry to its catalog row.

    The top level describes arm64 on the newest macOS; the host's exact-tag
    variation overrides it.

    Args:
        obj: The cask object to parse.
        tag: The host's platform tag, or None to keep the top level.

    Returns:
        The parsed cask row.
    """
    if tag and (variation := (obj.get("variations") or {}).get(tag)):
        obj = obj | variation

    names: Any = obj.get("name") or []
    display_name: str | None = names[0] if isinstance(names, list) and names else None

    return {
        "token": obj["token"],
        "name": display_name,
        "desc": obj.get("desc"),
        "homepage": obj.get("homepage"),
        "tap": obj.get("tap"),
        "version": obj.get("version"),
        "sha256": obj.get("sha256"),
        "url": obj.get("url"),
        "auto_updates": bool(obj.get("auto_updates", False)),
        "artifacts": _json_text(obj.get("artifacts")),
        "depends_on": _json_text(obj.get("depends_on")),
        "container": _json_text(obj.get("container")),
        "url_specs": _json_text(obj.get("url_specs")),
        "language_variations": _json_text(obj.get("language_variations")),
        "deprecated": bool(obj.get("deprecated", False)),
        "disabled": bool(obj.get("disabled", False)),
        **_status(obj),
    }


def _status(obj: dict[str, Any]) -> dict[str, str | None]:
    """Why a formula or cask is disabled or deprecated, and what replaces it.

    Args:
        obj: The formula or cask object.

    Returns:
        Its `status_reason`, `replacement` and `disable_date` columns.
    """
    status = "disable" if obj.get("disabled") else "deprecation"
    formula = obj.get(f"{status}_replacement_formula")
    cask = obj.get(f"{status}_replacement_cask")

    return {
        "status_reason": obj.get(f"{status}_reason"),
        # `brewery install` tries a bare name as a formula first
        "replacement": formula or (f"--cask {cask}" if cask else None),
        "disable_date": obj.get("disable_date"),
    }


def _json_text(value: Any) -> str | None:
    """Encode a JSON-able value to TEXT for storage, or None if empty.

    Args:
        value: The value to encode.

    Returns:
        The encoded value, or None if empty.
    """
    if not value:
        return None

    return msgspec.json.encode(value).decode()
