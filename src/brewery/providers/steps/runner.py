"""Check that steps can run natively, and run them.

Also holds the steps that act on processes and the keychain rather than files.
"""

# This file contains code derived from Homebrew (https://github.com/Homebrew/brew)
# Copyright (c) 2009-present, Homebrew contributors
# Licensed under BSD 2-Clause License (see LICENSE-HOMEBREW)
#
# Portions of this module reimplement Homebrew's install steps.

from __future__ import annotations

import hashlib
import re
import shutil
import ssl
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from brewery.core.errors import CellarError, RelocationError
from brewery.core.logging import BreweryLogger, get_logger
from brewery.core.sudo import run_sudo
from brewery.providers.cask_directives import run_script, tolerate

from .context import _TOKEN, Context, _expand, _matches, _path
from .files import (
    _copy,
    _inreplace,
    _mkdir_p,
    _move,
    _move_contents,
    _remove,
    _set_ownership,
    _set_permissions,
    _symlink,
    _touch,
    _unlink,
    _write,
)
from .formula import (
    _DATA_MARKERS,
    _REBUILDS,
    _bootstrap_cpython,
    _change_dylib_id,
    _configure_clang_system,
    _configure_gcc_runtime,
    _configure_glibc_runtime,
    _configure_php,
    _init_data_dir,
    _install_gzipped_executable,
    _link_children,
    _link_dir,
    _rebuild,
)

log: BreweryLogger = get_logger(name=__name__)

STAGES = frozenset(
    {
        "preflight_steps",
        "postflight_steps",
        "uninstall_preflight_steps",
        "uninstall_postflight_steps",
    }
)

# The stages that run when installing; they only remove their links when removing
INSTALLING = ("preflight_steps", "postflight_steps")

# The stages that run when removing
UNINSTALLING = ("uninstall_preflight_steps", "uninstall_postflight_steps")

# The keys each step type takes, besides `type` and `guards`; any other goes to brew
_KEYS: Mapping[str, frozenset[str]] = {
    "mkdir_p": frozenset({"path"}),
    "touch": frozenset({"path"}),
    "write": frozenset({"path", "content", "overwrite"}),
    "move": frozenset({"source", "target", "overwrite", "force", "source_glob"}),
    "move_contents": frozenset({"source", "target"}),
    "copy": frozenset({"source", "target", "recursive", "overwrite", "source_glob"}),
    "symlink": frozenset(
        {"source", "target", "force", "uninstall", "source_glob", "sudo"}
    ),
    "remove": frozenset(
        {"paths", "recursive", "sudo", "symlink_target_contains", "content_contains"}
    ),
    "inreplace": frozenset(
        {
            "path",
            "before",
            "after",
            "regexp",
            "regexp_options",
            "skip_audit",
            "first_only",
        }
    ),
    "set_permissions": frozenset({"paths", "permissions", "non_recursive"}),
    "set_ownership": frozenset({"paths", "user", "group", "non_recursive"}),
    "terminate_process": frozenset(
        {
            "name",
            "match",
            "sudo",
            "attempts",
            "must_succeed",
            "notices",
            "failure_message",
        }
    ),
    # No sandbox, so `network_access` has nothing to allow
    "run": frozenset(
        {
            "command",
            "args",
            "env",
            "sudo",
            "network_access",
            "chdir",
            "stdin_path",
            "stdout_path",
        }
    ),
    "warn": frozenset({"message"}),
    "delete_keychain_certificate": frozenset({"name", "matching_certificate"}),
}

# A formula's own step types, on top of `_KEYS`; a cask's steps don't take them
_FORMULA_KEYS: Mapping[str, frozenset[str]] = {
    **_KEYS,
    "link_dir": frozenset({"source", "target"}),
    "link_children": frozenset({"source", "target", "prefix", "suffix"}),
    "install_gzipped_executable": frozenset({"source", "target"}),
    "change_dylib_id": frozenset({"source", "id", "resolve_source"}),
    "compile_gsettings_schemas": frozenset({"path"}),
    "gtk_update_icon_cache": frozenset({"path"}),
    "update_mime_database": frozenset({"path"}),
    "update_desktop_database": frozenset({"path"}),
    "gdk_pixbuf_query_loaders": frozenset(),
    "init_data_dir": frozenset({"path", "using", "locale"}),
    "configure_clang_system": frozenset(),
    "configure_php": frozenset(),
    "bootstrap_cpython": frozenset(),
    "configure_gcc_runtime": frozenset(),
    "configure_glibc_runtime": frozenset(),
}

# Path spec bases: `Context.roots`' keys (the dirs are `DEFAULT_DIRS`'), and the
# three resolved without a root
_BASES = frozenset(
    {
        "staged_path",
        "caskroom_path",
        "temp",
        "home",
        "homebrew_prefix",
        "appdir",
        "fontdir",
        "qlplugindir",
        "absolute",
        "relative",
        "search_path",
    }
)

# `{{…}}` tokens: `Context.values`' keys; leaves any other verbatim
_TOKENS = frozenset(
    {
        "HOMEBREW_PREFIX",
        "HOMEBREW_CELLAR",
        "token",
        "user",
        "version",
        "version.major",
        "version.major_minor",
        "staged_path",
        "appdir",
        "caskroom_path",
        "temp",
    }
)

# The `on` guard values brew defines; any other goes to brew
_ON = frozenset({"macos", "linux"})

# The bases every context resolves without a root
_ROOTLESS = frozenset({"absolute", "relative", "search_path"})


def steps(stanza: Mapping[str, Any], stages: Iterable[str]) -> Iterator[dict[str, Any]]:
    """The steps of a stanza's stages, skipping any malformed block.

    Args:
        stanza: One artifact stanza.
        stages: The stage keys to read.

    Yields:
        Each step dict, in order.
    """
    for key in stages:
        for block in stanza.get(key) or []:
            if isinstance(block, dict) and isinstance(block.get("steps"), list):
                yield from (s for s in block["steps"] if isinstance(s, dict))


def needs_sudo(step: Mapping[str, Any]) -> bool:
    """Whether a step always runs through sudo.

    Args:
        step: The step.

    Returns:
        True for `sudo: true` and a keychain removal; `if_needed` and
        `set_ownership` ask only if they turn out to need it.
    """
    return step.get("sudo") is True or step.get("type") == "delete_keychain_certificate"


def unsupported(artifacts: Iterable[Any]) -> str:
    """The first step this interpreter can't run.

    Args:
        artifacts: A cask's artifacts, or a receipt's `uninstall_artifacts`.

    Returns:
        The reason, or an empty string.
    """
    for stanza in artifacts:
        if not isinstance(stanza, dict):
            continue  # `_artifact_reason` reports it

        for key in STAGES & stanza.keys():
            blocks = stanza[key]
            if not isinstance(blocks, list) or not all(
                isinstance(b, dict)
                and isinstance(b.get("steps"), list)
                and all(isinstance(s, dict) for s in b["steps"])
                for b in blocks
            ):
                return f"unrecognised `{key}`"

            for step in steps(stanza, (key,)):
                if reason := _step_reason(step):
                    return f"`{key}` {reason}"

    return ""


def formula_unsupported(steps: Any, ctx: Context) -> str:
    """The first of a formula's `post_install_steps` this interpreter can't run.

    Args:
        steps: The steps the catalog holds.
        ctx: The formula's context, whose roots and values are the known bases
            and tokens.

    Returns:
        The reason, or an empty string.
    """
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        return "unrecognised `post_install_steps`"

    bases = ctx.roots.keys() | _ROOTLESS
    for step in steps:
        if needs_sudo(step) or step.get("sudo"):
            return f"`{step.get('type')}` step's `sudo`"

        if reason := _step_reason(step, bases, ctx.values.keys(), _FORMULA_KEYS):
            return reason

    return ""


def run_stage(
    artifacts: Iterable[Mapping[str, Any]],
    key: str,
    ctx: Context | None,
    *,
    force: bool = False,
    install: bool = False,
) -> None:
    """Run one stage's blocks when removing, from a receipt's `uninstall_artifacts`.

    Pre/postflight steps run only their uninstall phase, which removes their
    `uninstall: true` links.

    Args:
        artifacts: The receipt's `uninstall_artifacts`.
        key: The stage.
        ctx: The context; None when the cask has no steps.
        force: Log a step that fails and carry on with the rest.
        install: Run pre/postflight steps in full instead, as a failed upgrade's
            rollback does.

    Raises:
        CellarError: If a step fails.
    """
    if ctx is None:
        return

    for stanza in artifacts:
        for block in stanza.get(key) or []:
            unlink = key in INSTALLING and not install
            run_steps(block["steps"], ctx, unlink=unlink, force=force)


def run_steps(
    block: Iterable[Mapping[str, Any]],
    ctx: Context,
    *,
    unlink: bool = False,
    force: bool = False,
) -> None:
    """Run one block of steps.

    A guard is checked once per block, so steps sharing it see the same answer
    even after an earlier one changes what it checks.

    Args:
        block: The block's steps.
        ctx: The context they run in.
        unlink: Run the uninstall phase instead: remove each `uninstall: true`
            link, unguarded, and nothing else.
        force: Log a step that fails and carry on with the rest.

    Raises:
        CellarError: If a step fails.
    """
    seen: dict[frozenset[tuple[str, Any]], bool] = {}
    for step in block:
        kind = str(step.get("type"))
        with tolerate(force, f"a `{kind}` step"):
            try:
                if unlink:
                    if kind == "symlink" and step.get("uninstall") is True:
                        _unlink(step, ctx)

                elif all(_guard(g, ctx, seen) for g in step.get("guards") or []):
                    _RUNNERS[kind](step, ctx)

            except CellarError:
                raise

            except (
                OSError,
                KeyError,
                TypeError,
                ValueError,
                re.error,
                shutil.Error,
                EOFError,  # A truncated gzip
                RelocationError,
            ) as exc:
                raise CellarError(f"`{kind}` step failed: {exc}") from exc


def _step_reason(
    step: Mapping[str, Any],
    bases: Iterable[str] = _BASES,
    tokens: Iterable[str] = _TOKENS,
    keys: Mapping[str, frozenset[str]] = _KEYS,
) -> str:
    """Why one step goes to brew.

    Args:
        step: The step.
        bases: The path spec bases its context resolves.
        tokens: The `{{…}}` tokens its context fills in.
        keys: The step types known, and the keys each takes.

    Returns:
        The reason, or an empty string.
    """
    kind = str(step.get("type"))
    if kind not in keys:
        return f"step `{kind}`"

    if extra := sorted(step.keys() - keys[kind] - {"type", "guards"}):
        return f"`{kind}` step's `{extra[0]}`"

    # Ruby's `\1` backreferences, which a literal replacement would write out
    if kind == "inreplace" and "\\" in str(step.get("after", "")):
        return "`inreplace` backreference"

    if kind == "init_data_dir" and step.get("using") not in _DATA_MARKERS:
        return f"data dir initialiser `{step.get('using')}`"

    for guard in step.get("guards") or []:
        if not isinstance(guard, dict) or guard.get("condition") not in (
            "if_exists",
            "unless_exists",
            "on",
        ):
            return "guard"

        if guard["condition"] == "on" and guard.get("value") not in _ON:
            return f"`on` guard `{guard.get('value')}`"

    for spec in _walk(step):  # A path spec is a dict with a `path`
        if (
            isinstance(spec, dict)
            and isinstance(spec.get("path"), str)
            and spec.get("base", "absolute") not in bases
        ):
            return f"base `{spec['base']}`"

    for value in _walk(step):
        for token in _TOKEN.findall(value) if isinstance(value, str) else ():
            if token not in tokens:
                return f"template `{{{{{token}}}}}`"

    return ""


def _walk(value: Any) -> Iterator[Any]:
    """Every value in a step, nested dicts and lists included.

    Args:
        value: The step, or a value in it.

    Yields:
        The value, then everything in it, depth first.
    """
    yield value
    if isinstance(value, dict | list):
        for v in value.values() if isinstance(value, dict) else value:
            yield from _walk(v)


def _guard(
    guard: Mapping[str, Any], ctx: Context, seen: dict[frozenset[tuple[str, Any]], bool]
) -> bool:
    """Whether a guard passes, checked once per block.

    Args:
        guard: The guard.
        ctx: The context.
        seen: The block's results so far, keyed by guard.

    Returns:
        True if the step should run.
    """
    key = frozenset(guard.items())
    if key not in seen:
        if guard["condition"] == "on":
            host = "macos" if sys.platform == "darwin" else "linux"
            seen[key] = guard.get("value") == host

        else:
            exists = any(p.exists() for p in _matches(guard, ctx))
            seen[key] = exists == (guard["condition"] == "if_exists")

    return seen[key]


def _terminate_process(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `terminate_process` step, retrying a second apart.

    Args:
        step: The step.
        ctx: The context.

    Raises:
        CellarError: If it never succeeds and the step must.
    """
    for notice in step.get("notices") or []:
        log.info(_expand(notice, ctx))

    name = _expand(step["name"], ctx)
    if step.get("match") == "full":
        cmd = ["/usr/bin/pkill", "-f", name]

    else:
        cmd = ["/usr/bin/killall", name]

    attempts = step.get("attempts") or 1
    for attempt in range(attempts):
        if step.get("sudo") is True:
            proc = run_sudo(*cmd, check=False)

        else:
            proc = subprocess.run(cmd, capture_output=True, check=False)

        if not proc.returncode:
            return

        if attempt + 1 < attempts:
            time.sleep(1)

    if message := step.get("failure_message"):
        log.warning(_expand(message, ctx))

    if step.get("must_succeed") is True:
        raise CellarError(f"couldn't terminate {name}")


def _run(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `run` step through `run_script`'s environment and error handling.

    `stdin_path` is passed; runs in `chdir`; output goes to `stdout_path`.

    Args:
        step: The step.
        ctx: The context.

    """
    spec = step["command"]
    command = (
        _expand(spec["path"], ctx)
        if spec.get("base", "relative") == "relative"
        else str(_path(spec, ctx))
    )

    out = run_script(
        {
            "executable": command,
            "args": [_expand(a, ctx) for a in step.get("args") or []],
            "sudo": step.get("sudo") is True,
        },
        Path("/"),  # Not a dir to look in: an absolute path, or a name on PATH
        ctx.prefix,
        extra_env={k: _expand(str(v), ctx) for k, v in (step.get("env") or {}).items()},
        cwd=_path(step["chdir"], ctx) if "chdir" in step else ctx.cwd,
        env=ctx.env,
        stdin=_path(step["stdin_path"], ctx).read_bytes()
        if "stdin_path" in step
        else None,
    )

    if "stdout_path" in step:
        dest = _path(step["stdout_path"], ctx)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(out)


def _warn(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `warn` step, keeping its message for the caller.

    Args:
        step: The step.
        ctx: The context.
    """
    ctx.notes.append(_expand(step["message"], ctx))


def _delete_keychain_certificate(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `delete_keychain_certificate` step, for one certificate or all so named.

    Args:
        step: The step.
        ctx: The context.

    """
    want = None
    if spec := step.get("matching_certificate"):
        cert = _path(spec, ctx)
        if not cert.exists():
            return

        der = ssl.PEM_cert_to_DER_cert(cert.read_text())
        want = hashlib.sha256(der).hexdigest().upper()

    find = ("/usr/bin/security", "find-certificate", "-a", "-c", step["name"], "-Z")
    found = run_sudo(*find, check=False)  # No match exits non-zero
    hashes = re.findall(r"^SHA-256 hash:\s*(\S+)", found.stdout.decode(), re.MULTILINE)
    for h in map(str.upper, hashes):
        if want in (None, h):
            run_sudo("/usr/bin/security", "delete-certificate", "-Z", h)


_RUNNERS: Mapping[str, Callable[[Mapping[str, Any], Context], None]] = {
    "mkdir_p": _mkdir_p,
    "touch": _touch,
    "write": _write,
    "move": _move,
    "move_contents": _move_contents,
    "copy": _copy,
    "symlink": _symlink,
    "remove": _remove,
    "inreplace": _inreplace,
    "set_permissions": _set_permissions,
    "set_ownership": _set_ownership,
    "terminate_process": _terminate_process,
    "run": _run,
    "warn": _warn,
    "link_dir": _link_dir,
    "link_children": _link_children,
    "install_gzipped_executable": _install_gzipped_executable,
    "change_dylib_id": _change_dylib_id,
    **dict.fromkeys(_REBUILDS, _rebuild),
    "init_data_dir": _init_data_dir,
    "configure_clang_system": _configure_clang_system,
    "configure_php": _configure_php,
    "bootstrap_cpython": _bootstrap_cpython,
    "configure_gcc_runtime": _configure_gcc_runtime,
    "configure_glibc_runtime": _configure_glibc_runtime,
    "delete_keychain_certificate": _delete_keychain_certificate,
}
