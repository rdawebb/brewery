"""Decide which casks brewery can install natively, and which fall back to brew."""

from __future__ import annotations

import functools
import operator
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlencode

from brewery import __version__
from brewery.core.catalog import CaskRow
from brewery.core.errors import SettingsError
from brewery.core.host import Platform
from brewery.providers import steps as install_steps

# Artifact stanzas brewery can stage itself (`target` annotates an `app`/`binary`)
NATIVE_ARTIFACTS = frozenset(
    {
        "app",
        "binary",
        "command_wrapper",
        "font",
        "suite",
        "qlplugin",
        "colorpicker",
        "prefpane",
        "dictionary",
        "service",
        "input_method",
        "audio_unit_plugin",
        "vst_plugin",
        "vst3_plugin",
        "screen_saver",
        "keyboard_layout",
        "artifact",
        "generated_script",
        "generate_completions_from_executable",
        "manpage",
        "pkg",
        "installer",
        "bash_completion",
        "zsh_completion",
        "fish_completion",
        "pwsh_completion",
        "uninstall",
        "zap",
        "target",
        *install_steps.STAGES,
    }
)

# `uninstall`/`zap` directives `cask_directives` runs, and its `on_upgrade` option
NATIVE_UNINSTALL = frozenset(
    {
        "quit",
        "delete",
        "launchctl",
        "signal",
        "login_item",
        "kext",
        "early_script",
        "script",
        "pkgutil",
        "trash",
        "rmdir",
        "on_upgrade",
    }
)

# What's known to run with sudo; a narrow list (a `delete` of a root-owned file
# needs sudo too); a sudo it misses pauses the display through askpass instead
_SCRIPTS = ("script", "early_script")

# `container` stanzas `stage` handles
_NATIVE_CONTAINERS = ({"type": "naked"}, {"type": "dmg"}, {"type": "zip"})

# `url` options brew sends as request headers
_HEADER_SPECS = frozenset({"user_agent", "referer", "cookies"})

# `url` options of a sparse git checkout, which `git_files` fetches file by file
_GIT_SPECS = frozenset({"branch", "only_path"})
_GITHUB_REPO = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?")

# `HOMEBREW_USER_AGENT_FAKE_SAFARI`, sent for `user_agent: :fake` and `:browser`
_FAKE_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/27.0 Safari/605.1.15"
)
_FAKE_AGENTS = frozenset({":fake", ":browser"})

# The symbol agents `url_headers` sends
_NATIVE_AGENTS = _FAKE_AGENTS | {":default", ":curl"}

_ARCH_TYPES = {"arm": "arm64", "intel": "amd64"}

_COMPARE: dict[str, Callable[[int, int], bool]] = {
    ">=": operator.ge,
    "<=": operator.le,
    ">": operator.gt,
    "<": operator.lt,
    "==": operator.eq,
}


@dataclass(frozen=True)
class CaskOpts:
    """The parts of `HOMEBREW_CASK_OPTS` a native install has to honour.

    Attributes:
        dirs: `--<name>dir=` overrides, keyed as brew's config keys them.
        binaries: False for `--no-binaries`.
        require_sha: True for `--require-sha`.
        languages: `--language=` values, preferred over the system's.
    """

    dirs: dict[str, Path] = field(default_factory=dict)
    binaries: bool = True
    require_sha: bool = False
    languages: tuple[str, ...] = ()


def read_cask_opts(raw: str) -> CaskOpts:
    """Parse `HOMEBREW_CASK_OPTS` the way brew's `Cask::Config#env` does.

    Args:
        raw: The variable's value.

    Returns:
        The parsed options; unknown switches are ignored.

    Raises:
        SettingsError: If the value isn't valid shell words, such as an unclosed quote.
    """
    dirs: dict[str, Path] = {}
    binaries = True
    languages: tuple[str, ...] = ()
    try:
        args = shlex.split(raw)

    except ValueError as exc:
        raise SettingsError(
            f"HOMEBREW_CASK_OPTS can't be parsed: {exc}",
            key="HOMEBREW_CASK_OPTS",
            value=raw,
        ) from exc

    for arg in args:
        flag, eq, value = arg.partition("=")
        key = flag.removeprefix("--").replace("-", "_")

        if eq and key == "language":
            languages = tuple(value.split(","))

        elif eq:
            dirs[key] = Path(os.path.abspath(os.path.expanduser(value)))

        elif arg in ("--binaries", "--no-binaries"):
            binaries = arg == "--binaries"  # The last one wins

    return CaskOpts(dirs, binaries, "--require-sha" in args, languages)


def classify(row: CaskRow, plat: Platform | None) -> str:
    """Why a cask goes to brew rather than the native installer.

    Args:
        row: The cask's catalog row.
        plat: The host platform, from `current_platform()`.

    Returns:
        The reason, or an empty string for a native cask.
    """
    if plat is None or plat.os != "macos" or plat.macos_major is None:
        return "native casks need macOS"

    # `stage` unpacks a nested container itself, and tells the outer one by its magic
    container = {k: v for k, v in (row.container or {}).items() if k != "nested"}
    if container and container not in _NATIVE_CONTAINERS:
        return "`container` unpacking"

    if (row.url_specs or {}).keys() & _GIT_SPECS and not git_files(row):
        return "`url` git checkout"

    if reason := _url_reason(row.url_specs or {}):
        return reason

    if row.language_variations:
        return "`language` variant"  # One `localise` couldn't apply

    if reason := _artifact_reason(row.artifacts or [], ("uninstall",)):
        return reason

    return install_steps.unsupported(row.artifacts or [])


def url_headers(specs: dict[str, Any] | None) -> tuple[tuple[str, str], ...]:
    """The request headers a cask's `url` options ask for.

    Args:
        specs: The cask's decoded `url_specs`, or None.

    Returns:
        (name, value) header pairs: `Accept-Language` and `User-Agent` always,
        then any `Referer` and `Cookie`.
    """
    specs = specs or {}
    agent = specs.get("user_agent") or ":default"
    if agent in _FAKE_AGENTS:
        agent = _FAKE_USER_AGENT

    elif agent == ":curl":
        agent = _curl_agent()

    elif agent == ":default":
        agent = f"brewery/{__version__} {_curl_agent()}"

    headers = [("Accept-Language", "en"), ("User-Agent", agent)]

    if referer := specs.get("referer"):
        headers.append(("Referer", referer))

    if cookies := specs.get("cookies"):
        headers.append(("Cookie", ";".join(f"{k}={v}" for k, v in cookies.items())))

    return tuple(headers)


def url_request(url: str, specs: dict[str, Any] | None) -> tuple[str, str, str | None]:
    """The method, URL and form body a cask's `url using:` asks for.

    Args:
        url: The cask's `url`.
        specs: The cask's decoded `url_specs`, or None.

    Returns:
        `(method, url, body)`: a POST sends its `data:` as the body, or else the
        URL's query; the body is None when there's nothing to send.
    """
    specs = specs or {}
    if specs.get("using") != "post":
        return "GET", url, None

    if "data" in specs:
        return "POST", url, urlencode(specs["data"] or {})

    base, sep, query = url.partition("?")

    return "POST", base, query if sep else None


@functools.cache
def _curl_agent() -> str:
    """curl's own User-Agent, built from `curl --version`.

    Returns:
        `curl/<version>`, or `curl` if curl can't be run.
    """
    try:
        out = subprocess.run(
            ["curl", "--version"], capture_output=True, text=True, check=True
        ).stdout

    except (OSError, subprocess.CalledProcessError):
        return "curl"

    return out.partition("\n")[0].partition(" (")[0].replace(" ", "/") or "curl"


def git_files(row: CaskRow) -> dict[str, str]:
    """The raw GitHub URL of each font a git-checkout cask installs.

    Skips git and the rest of the repo by fetching just the files the `font` artifacts name.

    Args:
        row: The cask's catalog row.

    Returns:
        `{staged path: url}`, the path as brew's checkout lays it out; empty
        unless the cask is a GitHub checkout of fonts alone.
    """
    specs = row.url_specs or {}
    repo = _GITHUB_REPO.fullmatch(row.url or "")
    if not specs.keys() & _GIT_SPECS or not repo:
        return {}

    base = f"https://raw.githubusercontent.com/{repo[1]}/{quote(specs.get('branch') or 'master')}"
    files: dict[str, str] = {}
    for stanza in row.artifacts or []:
        for key, args in stanza.items():
            if key in ("target", "zap"):
                continue

            path = PurePosixPath(specs.get("only_path") or "", args[0])
            if key != "font" or path.is_absolute() or ".." in path.parts:
                return {}  # A dir or app needs the checkout itself

            files[str(path)] = f"{base}/{quote(str(path))}"

    return files


def _url_reason(specs: dict[str, Any]) -> str:
    """Why a cask's `url` options need brew to fetch it.

    Args:
        specs: The cask's decoded `url_specs`.

    Returns:
        The reason, or an empty string when `url_headers` covers them.
    """
    if (using := specs.get("using")) not in (None, "post"):
        return f"`url using: {using}`"

    # A tag/revision checkout: only brew's strategies fetch
    if foreign := sorted(specs.keys() - _HEADER_SPECS - _GIT_SPECS - {"using", "data"}):
        return f"`url {foreign[0]}:`"

    agent = specs.get("user_agent")

    if isinstance(agent, str) and agent.startswith(":") and agent not in _NATIVE_AGENTS:
        return f"`url user_agent: {agent}`"

    return ""


def classify_uninstall(
    receipt: dict[str, Any] | None, plat: Platform | None, *, zap: bool
) -> str:
    """Why an installed cask's uninstall goes to brew, judged from its receipt.

    brew uninstalls from the receipt's `uninstall_artifacts`, not the current cask.

    Args:
        receipt: The cask's `INSTALL_RECEIPT.json`, or None if it has none.
        plat: The host platform, from `current_platform()`.
        zap: Whether the `zap` directives run too.

    Returns:
        The reason, or an empty string for a native uninstall.
    """
    if plat is None or plat.os != "macos":
        return "native casks need macOS"

    artifacts = (receipt or {}).get("uninstall_artifacts")
    if not isinstance(artifacts, list) or (receipt or {}).get(
        "uninstall_flight_blocks"
    ):
        return "no uninstall receipt"

    directives = ("uninstall", "zap") if zap else ("uninstall",)

    return _artifact_reason(artifacts, directives) or install_steps.unsupported(
        artifacts
    )


def needs_sudo(artifacts: Any, *, directives: tuple[str, ...] = ()) -> bool:
    """Whether installing these artifacts, or running these directives, will need sudo.

    Args:
        artifacts: A cask's artifacts, or a receipt's `uninstall_artifacts`.
        directives: The stanzas a removal runs (`uninstall`, and `zap` for
            `--zap`); empty for an install.

    Returns:
        True for a `keyboard_layout` either way; for a `pkg`, an `installer script` run
        with sudo, or a pre/postflight step that always uses sudo, when installing; for
        a `pkgutil` or `kext`, or a `script` or `early_script` run with sudo, in one of
        `directives`, or an `uninstall_*` step that always uses sudo, when removing.
    """

    def sudo_script(value: Any) -> bool:
        """Whether `value` is a script stanza that runs with `sudo: true`."""
        return isinstance(value, dict) and value.get("sudo") is True

    for stanza in artifacts if isinstance(artifacts, list) else []:
        if not isinstance(stanza, dict):
            continue

        if "keyboard_layout" in stanza:
            return True  # `/Library/Keyboard Layouts` is root's, both ways

        if not directives and (
            "pkg" in stanza
            or any(
                isinstance(i, dict) and sudo_script(i.get("script"))
                for i in stanza.get("installer") or []
            )
            or any(
                map(
                    install_steps.needs_sudo,
                    install_steps.steps(stanza, install_steps.INSTALLING),
                )
            )
        ):
            return True

        if directives and any(
            map(
                install_steps.needs_sudo,
                install_steps.steps(stanza, install_steps.UNINSTALLING),
            )
        ):
            return True

        for key in directives:
            steps = stanza.get(key)
            if isinstance(steps, list) and any(
                isinstance(d, dict)
                and (
                    "pkgutil" in d
                    or "kext" in d
                    or any(sudo_script(d.get(k)) for k in _SCRIPTS)
                )
                for d in steps
            ):
                return True

    return False


def _artifact_reason(artifacts: list[Any], directives: tuple[str, ...]) -> str:
    """The first artifact, or directive of those stanzas, brewery can't handle.

    Args:
        artifacts: The cask's artifacts, or a receipt's `uninstall_artifacts`.
        directives: The stanzas whose directives must be native.

    Returns:
        The reason, or an empty string.
    """
    for stanza in artifacts:
        if not isinstance(stanza, dict):
            return "unrecognised artifact"

        foreign = sorted(stanza.keys() - NATIVE_ARTIFACTS)
        if foreign:
            return f"`{foreign[0]}` artifact"

        for key in directives:
            stanzas = stanza.get(key, [])
            if not isinstance(stanzas, list) or not all(
                isinstance(d, dict) for d in stanzas
            ):
                return f"unrecognised `{key}` directive"

            for directive in stanzas:
                foreign = sorted(directive.keys() - NATIVE_UNINSTALL)
                if foreign:
                    return f"`{key} {foreign[0]}`"

    return ""


def unmet_requirement(row: CaskRow, plat: Platform | None) -> str:
    """The `depends_on` this macOS host fails, which brew would refuse as well.

    `formula` and `cask` dependencies are resolved by the installer.

    Args:
        row: The cask's catalog row.
        plat: The host platform, from `current_platform()`.

    Returns:
        The requirement, or an empty string if this host meets them or isn't macOS.
    """
    if plat is None or plat.macos_major is None:
        return ""  # `classify` sends it to brew

    depends_on = row.depends_on or {}

    if "linux" in depends_on:
        return "needs Linux"

    for key in ("macos", "maximum_macos"):
        for op, versions in (depends_on.get(key) or {}).items():
            # The host is known only to its major version, so compare majors
            majors = [int(v.split(".")[0]) for v in versions]
            ok = (
                plat.macos_major in majors
                if op == "=="
                else _COMPARE[op](plat.macos_major, majors[0])
            )

            if not ok:
                return f"needs macOS {op} {', '.join(versions)}"

    archs = {_ARCH_TYPES.get(a.get("type")) for a in depends_on.get("arch") or []}
    if archs and plat.arch not in archs:
        return f"needs {'/'.join(sorted(a for a in archs if a))}"

    return ""
