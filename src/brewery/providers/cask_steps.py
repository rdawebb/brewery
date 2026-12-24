"""Run a cask's `*_steps` stanzas, and a formula's `post_install_steps`.

In-process, without `sandbox-exec`: the file steps are this module's own code, acting
only on the paths they name, and `run` steps are trusted as an `installer script` is.
"""

# This file contains code derived from Homebrew (https://github.com/Homebrew/brew)
# Copyright (c) 2009-present, Homebrew contributors
# Licensed under BSD 2-Clause License (see LICENSE-HOMEBREW)
#
# Portions of this module reimplement Homebrew's cask install steps.

from __future__ import annotations

import contextlib
import getpass
import glob
import gzip
import hashlib
import os
import platform
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from brewery.core.errors import CellarError, RelocationError
from brewery.core.host import current_platform
from brewery.core.logging import BreweryLogger, get_logger
from brewery.core.sudo import run_sudo
from brewery.core.version import version_parts
from brewery.providers.cask_directives import (
    braces,
    remove,
    run_script,
    script_env,
    sudo_each,
    tolerate,
    undeletable,
)
from brewery.providers.linker import make_relative_symlink
from brewery.providers.relocator.macho import _run_install_name_tool
from brewery.providers.relocator.tools import _codesign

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

# The variables brew clears before a formula's hook runs
_SECRET = re.compile("cookie|key|token|password|passphrase|auth", re.IGNORECASE)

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

_TOKEN = re.compile(r"\{\{([A-Za-z_][\w.]*)\}\}")
_GLOB = re.compile(r"[?*\[{]")

_REGEXP_FLAGS = {1: re.IGNORECASE, 2: re.VERBOSE, 4: re.DOTALL}

_APP_MANAGEMENT = (
    "macOS prevents modifying apps without App Management permissions, even with "
    "sudo. Approve the prompt if one was shown, or add your terminal under System "
    "Settings → Privacy & Security → App Management, then try again."
)


@dataclass(frozen=True)
class Context:
    """What a cask's steps resolve paths and templates against.

    Attributes:
        roots: The dirs a path spec's `base` names.
        values: The `{{…}}` template values.
        prefix: The Homebrew prefix, whose `bin` and `sbin` lead a `run` step's PATH.
        notes: What `warn` steps said, for the caller to show.
        env: The environment `run` steps start from, in place of `script_env`'s.
        cwd: Where a `run` step without `chdir` runs, in place of brewery's own.
    """

    roots: Mapping[str, Path]
    values: Mapping[str, str]
    prefix: Path
    notes: list[str] = field(default_factory=list)
    env: Mapping[str, str] | None = None
    cwd: Path | None = None


def context(
    token: str,
    version: str,
    staged: Path,
    temp: Path,
    prefix: Path,
    cellar: Path,
    dirs: Mapping[str, Path],
) -> Context:
    """Build the context a cask's steps run in.

    Args:
        token: The cask's token.
        version: The version being installed or removed.
        staged: Its version dir in the Caskroom.
        temp: A scratch dir for `{{temp}}`, which an upgrade shares across versions.
        prefix: The Homebrew prefix.
        cellar: The Homebrew Cellar.
        dirs: The dirs moved artifacts go to, `appdir` among them.

    Returns:
        The context.
    """
    roots = {
        "staged_path": staged,
        "caskroom_path": staged.parent,
        "temp": temp,
        "home": Path.home(),
        "homebrew_prefix": prefix,
        **dirs,
    }

    values = {
        **_common_values(version, prefix, cellar),
        "token": token,
        **{
            k: str(roots[k]) for k in ("staged_path", "appdir", "caskroom_path", "temp")
        },
    }

    return Context(roots, values, prefix)


def formula_context(
    name: str, version: str, keg: Path, prefix: Path, cellar: Path, *, home: Path
) -> Context:
    """Build the context a formula's `post_install_steps` run in.

    The steps run with a temp HOME that also serves as the working directory; derived
    from Homebrew's script env, with secrets removed.

    Args:
        name: The formula's name.
        version: Its version, without the revision.
        keg: Its versioned installation dir.
        prefix: The Homebrew prefix.
        cellar: The Homebrew Cellar.
        home: Temp empty dir used for HOME and working dir, kept until steps finish.

    Returns:
        The context.
    """
    share = keg / "share"
    roots = {
        "prefix": keg,
        "opt_prefix": prefix / "opt" / name,
        "bin": keg / "bin",
        "sbin": keg / "sbin",
        "lib": keg / "lib",
        "libexec": keg / "libexec",
        "share": share,
        "pkgshare": share / name,
        "etc": prefix / "etc",
        "pkgetc": prefix / "etc" / name,
        "var": prefix / "var",
        "bash_completion": keg / "etc" / "bash_completion.d",
        "zsh_completion": share / "zsh" / "site-functions",
        "fish_completion": share / "fish" / "vendor_completions.d",
        "pwsh_completion": share / "pwsh" / "completions",
    }
    values = {
        **_common_values(version, prefix, cellar),
        "formula_name": name,
        **{k: str(v) for k, v in roots.items()},  # brew's path tokens
    }
    roots |= {"frameworks": keg / "Frameworks", "homebrew_prefix": prefix}
    env = {k: v for k, v in script_env(prefix).items() if not _SECRET.search(k)}
    env |= {
        "HOME": str(home),
        "GIT_TERMINAL_PROMPT": "0",  # stdin is closed: a prompt would only hang
        "PYTHONDONTWRITEBYTECODE": "1",  # No `.pyc` left in the keg
    }

    return Context(roots, values, prefix, env=env, cwd=home)


def _common_values(version: str, prefix: Path, cellar: Path) -> dict[str, str]:
    """The `{{…}}` values casks and formulae share.

    Args:
        version: The version.
        prefix: The Homebrew prefix.
        cellar: The Homebrew Cellar.

    Returns:
        The values.
    """
    parts = version_parts(version)

    return {
        "HOMEBREW_PREFIX": str(prefix),
        "HOMEBREW_CELLAR": str(cellar),
        "user": os.environ.get("USER") or getpass.getuser(),
        "version": version,
        "version.major": parts[0] if parts else "",
        "version.major_minor": ".".join(parts[:2]),
    }


@contextlib.contextmanager
def scratch(token: str) -> Generator[Path]:
    """A dir for `{{temp}}`, removed on success.

    Kept on failure if not empty, so any files moved there aren't lost.

    Args:
        token: The cask's token.

    Yields:
        The dir.
    """
    temp = Path(tempfile.mkdtemp(prefix=f"cask-{token}-"))
    try:
        yield temp

    except BaseException:
        if any(temp.iterdir()):
            log.warning(f"Kept {token}'s step files in {temp}")

        else:
            temp.rmdir()

        raise

    shutil.rmtree(temp, ignore_errors=True)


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


def _expand(value: str, ctx: Context) -> str:
    """Fill in a string's `{{…}}` tokens, leaving unknown ones verbatim.

    Args:
        value: The string.
        ctx: The context.

    Returns:
        The expanded string.
    """
    return _TOKEN.sub(lambda m: ctx.values.get(m[1], m[0]), value)


def _path(spec: Mapping[str, Any], ctx: Context) -> Path:
    """Resolve a path spec.

    Args:
        spec: The `{path, base}` spec.
        ctx: The context.

    Returns:
        The path; absolute unless `base` is `relative`.
    """
    raw = _expand(spec["path"], ctx)
    base = spec.get("base", "absolute")
    if base == "relative":
        return Path(raw)

    if base != "absolute":
        raw = os.path.join(ctx.roots[base], raw)  # An absolute path replaces the root

    return Path(os.path.abspath(os.path.expanduser(raw)))


def _matches(spec: Mapping[str, Any], ctx: Context) -> list[Path]:
    """A path spec's glob matches, or its path if it isn't a glob.

    Args:
        spec: The `{path, base}` spec; `search_path` looks in each `PATH` dir.
        ctx: The context.

    Returns:
        The paths.
    """
    if spec.get("base") == "search_path":
        name = _expand(spec["path"], ctx)
        dirs = os.environ.get("PATH", "").split(os.pathsep)
        candidates = [os.path.join(d, name) for d in dirs if d]

    else:
        candidates = [str(_path(spec, ctx))]

    found: list[Path] = []
    for c in candidates:
        if not _GLOB.search(c):
            found.append(Path(c))
            continue

        found += [Path(m) for p in braces(c) for m in sorted(glob.glob(p))]

    return found


def _existing(step: Mapping[str, Any], ctx: Context) -> list[Path]:
    """The paths a step's `paths` match that exist.

    Args:
        step: The step.
        ctx: The context.

    Returns:
        The paths.
    """
    return [p for s in step["paths"] for p in _matches(s, ctx) if p.exists()]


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


def _source(step: Mapping[str, Any], ctx: Context) -> Path:
    """A `move` or `copy` step's source; a `source_glob` must match exactly one path.

    Args:
        step: The step.
        ctx: The context.

    Returns:
        The source path.

    Raises:
        CellarError: If a glob matches no path or several.
    """
    spec = step["source"]
    if step.get("source_glob") is not True:
        return _path(spec, ctx)

    found = {p for p in _matches(spec, ctx) if p.exists() or p.is_symlink()}
    if len(found) != 1:
        raise CellarError(
            f"`{step['type']}` source must match one path: {spec['path']}"
        )

    return found.pop()


def _dest(source: Path, target: Path) -> Path:
    """Where a move or copy ends up: inside `target` if it's a dir.

    Args:
        source: The source.
        target: The target.

    Returns:
        The destination.
    """
    return target / source.name if target.is_dir() else target


def _mkdir_p(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `mkdir_p` step.

    Args:
        step: The step.
        ctx: The context.

    """
    _path(step["path"], ctx).mkdir(parents=True, exist_ok=True)


def _touch(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `touch` step.

    Args:
        step: The step.
        ctx: The context.

    """
    path = _path(step["path"], ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _write(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `write` step, atomically, leaving an existing file unless `overwrite`.

    Args:
        step: The step.
        ctx: The context.

    """
    path = _path(step["path"], ctx)
    if path.exists() and step.get("overwrite") is not True:
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, _expand(step["content"], ctx))


def _atomic_write(path: Path, text: str) -> None:
    """Write a file through a temp file beside it, renamed over it.

    An existing file keeps its mode; a new one gets the umask's.

    Args:
        path: The file; its dir must exist.
        text: What to write.
    """
    # Unique per (process, thread)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.unlink(missing_ok=True)  # Stale stage from a crashed peer

    with tmp.open("x") as f:
        f.write(text)

    if path.exists():
        shutil.copymode(path, tmp)

    os.replace(tmp, path)


def _move(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `move` step; with `overwrite`, what's in the way is removed first.

    Args:
        step: The step.
        ctx: The context.

    Raises:
        CellarError: If the destination exists and `overwrite` is false.
    """
    source = _source(step, ctx)
    target = _path(step["target"], ctx)
    target.parent.mkdir(parents=True, exist_ok=True)
    dest = _dest(source, target)
    if "overwrite" in step:
        overwrite = step["overwrite"] is True or step.get("force") is True
        if dest.exists() and not overwrite:
            raise CellarError(f"`move` target exists: {dest}", path=dest)

        if overwrite and dest != source and (source.exists() or source.is_symlink()):
            remove(dest)

    shutil.move(source, target)


def _move_contents(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `move_contents` step.

    Args:
        step: The step.
        ctx: The context.

    """
    source = _path(step["source"], ctx)
    target = _path(step["target"], ctx)
    target.mkdir(parents=True, exist_ok=True)
    for child in sorted(source.iterdir()):
        if child != target:
            shutil.move(child, target)


def _copy(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `copy` step; a recursive copy from `dir/.` copies the dir's contents.

    Args:
        step: The step.
        ctx: The context.

    Raises:
        CellarError: If the destination exists and `overwrite` is false.
    """
    source = _source(step, ctx)
    target = _path(step["target"], ctx)
    target.parent.mkdir(parents=True, exist_ok=True)
    dest = _dest(source, target)
    overwrite = step.get("overwrite") is not False
    if dest.exists() and not overwrite:
        raise CellarError(f"`copy` target exists: {dest}", path=dest)

    if step.get("recursive") is not True:
        if overwrite and dest.is_symlink():
            dest.unlink()

        shutil.copy(source, dest)
        return

    # `cp_r` takes `dir/.` as the dir's contents; abspath dropped the `/.`
    if step["source"]["path"].endswith("/.") and target.is_dir():
        dest = target

    if not source.is_dir():
        _replace_copy(source, dest)
        return

    shutil.copytree(
        source, dest, symlinks=True, dirs_exist_ok=True, copy_function=_replace_copy
    )


def _replace_copy(source: str | Path, dest: str | Path) -> None:
    """Copy a file over whatever is at `dest`, rather than through a link there.

    Args:
        source: The file.
        dest: Where it goes.
    """
    with contextlib.suppress(FileNotFoundError):
        os.unlink(dest)

    shutil.copy2(source, dest)


def _symlink(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `symlink` step; a glob matching several sources links each into target.

    Args:
        step: The step.
        ctx: The context.

    """
    target = _path(step["target"], ctx)
    spec = step["source"]
    if step.get("source_glob") is not True:
        _link(_link_source(spec, ctx), target, step)
        return

    sources = _matches(spec, ctx)
    if len(sources) > 1 or target.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        for s in sources:
            _link(str(s), target / s.name, step)

    elif sources:
        _link(str(sources[0]), target, step)


def _link_source(spec: Mapping[str, Any], ctx: Context) -> str:
    """What a `symlink` step's link points at; a `relative` source stays relative.

    Args:
        spec: The step's `source` spec.
        ctx: The context.

    Returns:
        The link's content.
    """
    if spec.get("base") == "relative":
        return _expand(spec["path"], ctx)

    return str(_path(spec, ctx))


def _unlink(step: Mapping[str, Any], ctx: Context) -> None:
    """Remove a `symlink` step's link, if it still points at the step's source.

    Args:
        step: The step.
        ctx: The context.
    """
    target = _path(step["target"], ctx)
    if not target.is_symlink() or os.readlink(target) != _link_source(
        step["source"], ctx
    ):
        return

    if _sudo(step, target.parent):
        run_sudo("/bin/rm", "-f", "--", str(target))

    else:
        target.unlink(missing_ok=True)


def _link(source: str, target: Path, step: Mapping[str, Any]) -> None:
    """Make one symlink, through sudo when the step asks.

    Args:
        source: What the link points at.
        target: The link.
        step: The step, for `sudo` and `force`.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    force = step.get("force") is True
    if _sudo(step, target.parent):
        run_sudo("/bin/ln", "-s", *(["-f"] if force else []), "--", source, str(target))
        return

    if force:
        with contextlib.suppress(OSError):  # As `rm_f`: a dir in the way stays
            target.unlink()

    target.symlink_to(source)


def _sudo(step: Mapping[str, Any], parent: Path) -> bool:
    """Whether a `sudo` step needs sudo for a path in `parent`.

    Args:
        step: The step.
        parent: The dir the step writes in.

    Returns:
        True for `sudo: true`, and for `if_needed` when `parent` isn't writable.
    """
    sudo = step.get("sudo")

    return sudo is True or (sudo == "if_needed" and not os.access(parent, os.W_OK))


def _remove(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `remove` step; a `sudo` one removes what the user can't through sudo.

    Args:
        step: The step.
        ctx: The context.

    """
    paths = [p for s in step["paths"] for p in _matches(s, ctx)]
    if needle := step.get("symlink_target_contains"):
        paths = [p for p in paths if p.is_symlink() and needle in os.readlink(p)]

    if needle := step.get("content_contains"):
        paths = [p for p in paths if _contains(p, needle.encode())]

    denied: list[Path] = []
    for path in paths:
        if undeletable(path):
            log.warning(f"Skipping remove for undeletable path {path}")
            continue

        try:
            if step.get("recursive") is True:
                remove(path)

            elif not path.is_dir() or path.is_symlink():  # As `rm_f`: a dir stays
                path.unlink(missing_ok=True)

        except PermissionError:
            if not step.get("sudo"):
                raise
            denied.append(path)

    sudo_each(denied, "/bin/rm", *(["-r"] if step.get("recursive") else []), "-f")


def _contains(path: Path, needle: bytes) -> bool:
    """Whether a readable file's content contains `needle`.

    Args:
        path: The file.
        needle: The bytes to look for.

    Returns:
        True if it does.
    """
    try:
        return path.is_file() and needle in path.read_bytes()

    except OSError:
        return False


def _inreplace(step: Mapping[str, Any], ctx: Context) -> None:
    """Run an `inreplace` step; unless `skip_audit`, finding nothing is an error.

    Args:
        step: The step.
        ctx: The context.

    Raises:
        CellarError: If nothing was replaced and the step is audited.
    """
    path = _path(step["path"], ctx)
    text = path.read_text(encoding="utf-8", errors="surrogateescape")
    before = _expand(step["before"], ctx)
    after = _expand(step["after"], ctx)
    once = step.get("first_only") is True

    if step.get("regexp") is True:
        options = step.get("regexp_options") or 0
        flags = re.MULTILINE  # Ruby's `^` and `$` always match at lines
        for bit, flag in _REGEXP_FLAGS.items():
            if options & bit:
                flags |= flag

        new = re.sub(before, lambda _: after, text, count=int(once), flags=flags)

    else:
        new = text.replace(before, after, 1 if once else -1)

    if new == text and step.get("skip_audit") is not True:
        raise CellarError(f"`inreplace` found no {before!r} in {path}", path=path)

    path.write_text(new, encoding="utf-8", errors="surrogateescape")


def _set_permissions(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `set_permissions` step through `chmod`, so symbolic modes work.

    Args:
        step: The step.
        ctx: The context.

    """
    if paths := _existing(step, ctx):
        _check(
            [
                "/bin/chmod",
                *([] if step.get("non_recursive") else ["-R"]),
                "--",
                step["permissions"],
                *map(str, paths),
            ]
        )


def _set_ownership(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `set_ownership` step: without sudo first, then with it.

    Args:
        step: The step.
        ctx: The context.

    Raises:
        CellarError: If even sudo can't, naming App Management when macOS refused.
    """
    if not (paths := _existing(step, ctx)):
        return

    owner = f"{step.get('user') or ctx.values['user']}:{step.get('group') or 'staff'}"
    flags = [] if step.get("non_recursive") else ["-R"]
    cmd = ["/usr/sbin/chown", *flags, "--", owner, *map(str, paths)]
    if not subprocess.run(cmd, capture_output=True, check=False).returncode:
        return

    proc = run_sudo(*cmd, check=False)
    if proc.returncode:
        err = proc.stderr.decode(errors="replace").strip()
        hint = f"\n{_APP_MANAGEMENT}" if "Operation not permitted" in err else ""
        raise CellarError(f"can't change the ownership of {paths[0]}: {err}{hint}")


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


def _link_dir(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `link_dir` step: mirror `source`'s tree under `target`, linking its files.

    A real dir already in the way is merged into; anything else is replaced.

    Args:
        step: The step.
        ctx: The context.
    """
    source, target = _path(step["source"], ctx), _path(step["target"], ctx)
    for root, dirs, files in os.walk(source):
        dest = target / os.path.relpath(root, source)

        if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
            dest.unlink()

        dest.mkdir(parents=True, exist_ok=True)

        # A link to a dir is linked, not walked
        for name in files + [d for d in dirs if os.path.islink(os.path.join(root, d))]:
            link = dest / name
            if name != ".DS_Store" and (link.is_symlink() or not link.is_dir()):
                make_relative_symlink(link, Path(root, name))


def _link_children(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `link_children` step: link each child of `source` into `target`.

    Args:
        step: The step.
        ctx: The context.
    """
    target = _path(step["target"], ctx)
    target.mkdir(parents=True, exist_ok=True)
    before, after = (_expand(str(step.get(k, "")), ctx) for k in ("prefix", "suffix"))

    for child in _path(step["source"], ctx).iterdir():
        make_relative_symlink(target / f"{before}{child.name}{after}", child)


def _install_gzipped_executable(step: Mapping[str, Any], ctx: Context) -> None:
    """Run an `install_gzipped_executable` step, if its source is still there.

    Args:
        step: The step.
        ctx: The context.
    """
    source = _path(step["source"], ctx)
    if not source.exists():
        return

    target = _path(step["target"], ctx)
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_name(f".{target.name}.install-step")

    try:
        with gzip.open(source) as src, staged.open("wb") as dst:
            shutil.copyfileobj(src, dst)

        staged.chmod(0o755)
        staged.replace(target)

    finally:
        staged.unlink(missing_ok=True)

    source.unlink()


def _change_dylib_id(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `change_dylib_id` step, re-signing the dylib after.

    Args:
        step: The step.
        ctx: The context.
    """
    source = _path(step["source"], ctx)
    if step.get("resolve_source") is True:
        source = source.resolve()

    _run_install_name_tool(source, ["-id", _expand(step["id"], ctx)])
    _codesign([source])


# Rebuild actions: the formula whose tool refreshes a shared cache, the tool, its args
_REBUILDS: Mapping[str, tuple[str, ...]] = {
    "compile_gsettings_schemas": ("glib", "glib-compile-schemas"),
    "gtk_update_icon_cache": ("gtk4", "gtk4-update-icon-cache", "-q", "-t", "-f"),
    "update_mime_database": ("shared-mime-info", "update-mime-database"),
    "update_desktop_database": ("desktop-file-utils", "update-desktop-database"),
    "gdk_pixbuf_query_loaders": (
        "gdk-pixbuf",
        "gdk-pixbuf-query-loaders",
        "--update-cache",
    ),
}

# What each data dir initialiser leaves, so a second run skips it
_DATA_MARKERS: Mapping[str, str] = {
    "postgresql_initdb": "PG_VERSION",
    "mysql_initialize": "mysql/general_log.CSM",
    "mariadb_install_db": "mysql/user.frm",
}


def _rebuild(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a rebuild action: the owning formula's tool, on the step's `path` if any.

    The icon cache falls back to gtk+3's tool without gtk4.

    Args:
        step: The step.
        ctx: The context.
    """
    formula, tool, *args = _REBUILDS[step["type"]]
    opt = ctx.prefix / "opt"
    if formula == "gtk4" and not (opt / formula).exists():
        formula, tool = "gtk+3", "gtk3-update-icon-cache"

    path = [_path(step["path"], ctx)] if "path" in step else []
    _run_tool(opt / formula / "bin" / tool, [*args, *path], ctx)


def _init_data_dir(step: Mapping[str, Any], ctx: Context) -> None:
    """Run an `init_data_dir` step, unless the data dir is already initialised.

    Args:
        step: The step.
        ctx: The context.
    """
    using = step["using"]
    path = _path(step["path"], ctx)
    path.mkdir(parents=True, exist_ok=True)
    if (
        os.environ.get("HOMEBREW_GITHUB_ACTIONS")
        or (path / _DATA_MARKERS[using]).exists()
    ):
        return

    bin_ = ctx.roots["bin"]
    if using == "postgresql_initdb":
        locale = step.get("locale") or "en_US.UTF-8"
        _run_tool(bin_ / "initdb", [f"--locale={locale}", "-E", "UTF-8", path], ctx)
        return

    mysql = using == "mysql_initialize"
    _run_tool(
        bin_ / ("mysqld" if mysql else "mysql_install_db"),
        [
            "--initialize-insecure" if mysql else "--verbose",
            f"--user={ctx.values['user']}",
            f"--basedir={ctx.roots['prefix']}",
            f"--datadir={path}",
            "--tmpdir=/tmp",  # The hook's env has no TMPDIR, as brew unsets it
        ],
        ctx,
    )


def _run_tool(exe: Path, args: list[Any], ctx: Context) -> str:
    """Run a formula's tool in the hook's environment.

    Args:
        exe: The tool.
        args: Its args.
        ctx: The context.

    Returns:
        Its stdout.
    """
    spec = {"executable": str(exe), "args": args}
    out = run_script(spec, Path("/"), ctx.prefix, cwd=ctx.cwd, env=ctx.env)

    return out.decode(errors="replace")


def _install_symlink(dir_: Path, src: Path | str, name: str = "") -> None:
    """Links `src` into `dir_`, relative between real paths.

    Args:
        dir_: The dir the link goes in, made if missing.
        src: What it points at; a relative one is relative to `dir_`.
        name: The link's name, if not `src`'s.
    """
    dir_.mkdir(parents=True, exist_ok=True)
    real = Path(os.path.realpath(dir_))
    target = real / src
    if target.parent.exists():
        target = Path(os.path.realpath(target.parent), target.name)

    make_relative_symlink(real / (name or target.name), target)


def _rm(*patterns: Path) -> None:
    """Remove whatever the glob patterns match, dirs included.

    Args:
        patterns: The patterns; only their last part may be a glob.
    """
    for p in patterns:
        for match in glob.glob(f"{glob.escape(str(p.parent))}/{p.name}"):
            if os.path.isdir(match) and not os.path.islink(match):
                shutil.rmtree(match)

            else:
                os.unlink(match)


def _configure_clang_system(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `configure_clang_system` step: point clang at the CLT's SDK by default.

    Writes `etc/clang/<arch>-apple-<system>.cfg` for each arch and system name.

    Args:
        step: The step.
        ctx: The context.
    """
    host = current_platform()
    if host is None or host.os != "macos":
        return

    kernel = os.uname().release.split(".")[0]
    macos = str(host.macos_major)
    sdk = f"/Library/Developer/CommandLineTools/SDKs/MacOSX{macos}.sdk"
    config = ctx.roots["etc"] / "clang"
    names = [
        config / f"{arch}-apple-{system}.cfg"
        for arch in dict.fromkeys(("arm64", "x86_64", "aarch64", platform.machine()))
        for system in (f"darwin{kernel}", f"macosx{macos}")
    ]

    if all(n.exists() for n in names):
        return

    config.mkdir(parents=True, exist_ok=True)
    for name in names:
        _atomic_write(name, f"-isysroot {sdk}\n")


def _configure_php(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `configure_php` step: set PEAR up in the prefix, and the PECL dir.

    Args:
        step: The step.
        ctx: The context.
    """
    roots, hp, vmm = ctx.roots, ctx.prefix, ctx.values["version.major_minor"]
    bin_, opt = roots["bin"], roots["opt_prefix"]
    pear_prefix = roots["pkgshare"] / "pear"

    channels = [
        c for c in (pear_prefix / ".channels", pear_prefix / ".channels/.alias")
    ]
    files = [pear_prefix / f for f in (".depdblock", ".filemap", ".depdb", ".lock")]

    for d in filter(Path.is_dir, channels):
        d.chmod(0o755)
        files += d.iterdir()

    for f in filter(Path.is_file, files):
        f.chmod(0o644)

    pecl = hp / "lib/php/pecl"
    pecl.mkdir(parents=True, exist_ok=True)
    keg_pecl = roots["prefix"] / "pecl"

    if keg_pecl.is_symlink():
        keg_pecl.unlink()

    if not keg_pecl.exists():
        keg_pecl.symlink_to(pecl)

    ext = Path(_run_tool(bin_ / "php-config", ["--extension-dir"], ctx).strip()).name
    (pecl / ext).mkdir(exist_ok=True)

    pear = (
        hp
        / "share"
        / ("pear" if ctx.values["formula_name"] == "php" else f"pear@{vmm}")
    )
    shutil.copytree(pear_prefix, pear, symlinks=True, dirs_exist_ok=True)
    etc_php = roots["etc"] / "php" / vmm
    settings = {
        "php_ini": etc_php / "php.ini",
        "php_dir": pear,
        "doc_dir": pear / "doc",
        "ext_dir": pecl / ext,
        "bin_dir": opt / "bin",
        "data_dir": pear / "data",
        "cfg_dir": pear / "cfg",
        "www_dir": pear / "htdocs",
        "man_dir": hp / "share/man",
        "test_dir": pear / "test",
        "php_bin": opt / "bin/php",
    }
    for key, value in settings.items():
        if key.endswith("_dir") and key not in ("bin_dir", "man_dir"):
            value.mkdir(parents=True, exist_ok=True)

        _run_tool(bin_ / "pear", ["config-set", key, value, "system"], ctx)

    _run_tool(bin_ / "pear", ["update-channels"], ctx)

    conf_d = etc_php / "conf.d"
    conf_d.mkdir(parents=True, exist_ok=True)
    opcache = opt / "lib/php" / ext / "opcache.so"
    if not opcache.exists():  # Built into PHP from 8.5
        return

    line = f'zend_extension="{opcache}"'
    ini = conf_d / "ext-opcache.ini"
    if not ini.exists():
        _atomic_write(ini, f"[opcache]\n{line}\n")
        return

    text, n = re.subn(
        r"^\s*zend_extension\s*=.*$",
        lambda _: line,
        ini.read_text(),
        flags=re.MULTILINE,
    )
    if not n:
        raise ValueError(f"no zend_extension line in {ini}")

    _atomic_write(ini, text)


def _bootstrap_cpython(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `bootstrap_cpython` step: share the prefix's site-packages, install pip.

    Args:
        step: The step.
        ctx: The context.
    """
    roots, hp, vmm = ctx.roots, ctx.prefix, ctx.values["version.major_minor"]
    bin_, libexec = roots["bin"], roots["libexec"]
    site = hp / f"lib/python{vmm}/site-packages"
    lib = (
        roots["frameworks"] / f"Python.framework/Versions/{vmm}/lib/python{vmm}"
        if sys.platform == "darwin"
        else roots["lib"] / f"python{vmm}"
    )

    site.mkdir(parents=True, exist_ok=True)
    _rm(lib / "site-packages", site / "sitecustomize.py[co]")
    _install_symlink(lib, site)

    for package in ("setuptools", "distribute", "pip", "wheel"):
        _rm(site / f"{package}[-_.][0-9]*", site / package)

    python = bin_ / f"python{vmm}"
    _run_tool(python, ["-Im", "ensurepip"], ctx)
    wheels = []

    for pattern in (
        lib / "ensurepip/_bundled/setuptools-*-py3-none-any.whl",
        lib / "ensurepip/_bundled/pip-*-py3-none-any.whl",
        libexec / "wheel-*-py3-none-any.whl",
    ):
        matches = list(pattern.parent.glob(pattern.name))
        if len(matches) != 1:
            raise ValueError(
                f"CPython bootstrap wheel must match exactly one path: {pattern}"
            )
        wheels += matches

    pip = ["-Im", "pip", "install", "-v", "--no-deps", "--no-index", "--upgrade"]
    _run_tool(python, [*pip, "--isolated", f"--target={site}", *wheels], ctx)

    for script in (site / "bin").iterdir():
        script.replace(bin_ / script.name)

    (site / "bin").rmdir()
    _rm(bin_ / "pip", bin_ / "pip3")
    (bin_ / "wheel").replace(bin_ / f"wheel{vmm}")

    for short in ("pip", "pip3", "wheel", "wheel3"):
        long = bin_ / f"{short.rstrip('3')}{vmm}"
        _install_symlink(libexec / "bin", Path(os.path.realpath(long)), short)

    for long in (f"wheel{vmm}", f"pip{vmm}"):
        _install_symlink(hp / "bin", bin_ / long)

    for f in (lib / "venv/scripts").rglob("*"):
        if f.is_file():
            f.chmod(f.stat().st_mode | stat.S_IWUSR)


def _configure_gcc_runtime(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `configure_gcc_runtime` step: point GCC at the prefix's libs and linker.

    Links the C startup objects beside libgcc and writes GCC's `specs` file there.
    Does nothing on macOS.

    Args:
        step: The step.
        ctx: The context.
    """
    if sys.platform == "darwin":
        return

    hp, major = ctx.prefix, ctx.values["version.major"]
    gcc = ctx.roots["bin"] / f"gcc-{major}"

    def ask(exe: Path, flag: str) -> str:
        return _run_tool(exe, [flag], ctx)

    libgcc = Path(ask(gcc, "-print-libgcc-file-name").strip()).parent
    glibc = hp / "opt/glibc"
    brewed = (glibc / "lib").is_dir()
    crt = (
        glibc / "lib"
        if brewed
        else Path(ask(Path("/usr/bin/cc"), "-print-file-name=crti.o").strip()).parent
    )

    for obj in crt.glob("*crt?.o"):
        link = libgcc / obj.name
        link.unlink(missing_ok=True)
        link.symlink_to(obj)

    # GCC reads an existing specs file, so `-dumpspecs` would repeat our additions
    specs, orig = libgcc / "specs", libgcc / "specs.orig"
    specs.unlink(missing_ok=True)
    default = ask(gcc, "-dumpspecs")
    _atomic_write(orig, default)

    include = [hp / "include"]
    if brewed:
        include.append(glibc / "include")

    else:
        usr = Path("/usr/include")
        include += [usr / ask(gcc, "-print-multiarch").strip(), usr]

    current = "current" if ctx.values["formula_name"] == "gcc" else major
    libdir = hp / "lib/gcc" / current
    idirafter = " ".join(f"-idirafter {d}" for d in include)
    link_libgcc = f"-nostdlib -L{libgcc} -L{glibc}/lib" if brewed else "+"
    rpath = f"-rpath {hp}/lib"
    link_rpath, rpath_spec = f" {rpath}", ""

    # From GCC 11 the prefix's rpath goes after the objects, so the user's come first
    if int(major) >= 11:
        default = default.replace(" %o ", " %o %(homebrew_rpath) ")
        link_rpath, rpath_spec = "", f"*homebrew_rpath:\n{rpath}\n\n"

    # GCC rejects two blank lines in a row
    _atomic_write(
        specs,
        f"{default}"
        f"*cpp_unique_options:\n+ -isysroot {hp}/nonexistent {idirafter}\n\n"
        f"*link_libgcc:\n{link_libgcc} -L{libdir} -L{hp}/lib\n\n"
        f"*link:\n+ --dynamic-linker {hp}/lib/ld.so -rpath {libdir}{link_rpath}\n\n"
        f"{rpath_spec}",
    )


def _configure_glibc_runtime(step: Mapping[str, Any], ctx: Context) -> None:
    """Run a `configure_glibc_runtime` step: link the timezone data, build locales.

    Builds `en_US.UTF-8` and the locales the user's environment names; one of theirs
    that can't be built is skipped with a warning.

    Args:
        step: The step.
        ctx: The context.

    Raises:
        CellarError: If `en_US.UTF-8` can't be built.
    """
    roots = ctx.roots
    for source, target in (
        (Path("/etc/localtime"), roots["etc"] / "localtime"),
        (Path("/usr/share/zoneinfo"), roots["share"] / "zoneinfo"),
    ):
        if source.exists() and not os.path.lexists(target):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(source)

    (roots["lib"] / "locale").mkdir(parents=True, exist_ok=True)

    # From brewery's own environment, as `ctx.env` has no locale; the versioned glibcs
    # are too old to have a `C` locale to build
    old = ctx.values["formula_name"] != "glibc"
    wanted = {
        v
        for k, v in os.environ.items()
        if (k == "LANG" or k.startswith("LC_"))
        and v not in ("", "C", "POSIX")
        and not (old and v.startswith("C."))
    }

    for locale in sorted(wanted | {"en_US.UTF-8"}):
        # `lang[.charmap][@modifier]`; the modifier is part of the source's name
        base, at, modifier = locale.partition("@")
        lang, _, charmap = base.partition(".")
        charmap = "UTF-8" if charmap == "utf8" else charmap
        source = f"{lang}{at}{modifier}"
        args = ["-i", source, *(["-f", charmap] if charmap else []), locale]
        try:
            _run_tool(roots["bin"] / "localedef", args, ctx)

        except CellarError as exc:
            if locale == "en_US.UTF-8":
                raise

            # Such as the bare `UTF-8` macOS terminals forward over SSH
            log.warning(f"Skipping locale {locale}: {exc}")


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


def _check(cmd: list[str]) -> None:
    """Run a command, raising with its stderr if it fails.

    Args:
        cmd: The command.

    Raises:
        CellarError: If it exits non-zero.
    """
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode:
        raise CellarError(f"{cmd[0]} failed: {proc.stderr.strip()}")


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
