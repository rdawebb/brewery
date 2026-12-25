"""What steps resolve against: roots, `{{…}}` values, path specs and globs."""

# This file contains code derived from Homebrew (https://github.com/Homebrew/brew)
# Copyright (c) 2009-present, Homebrew contributors
# Licensed under BSD 2-Clause License (see LICENSE-HOMEBREW)
#
# Portions of this module reimplement Homebrew's install steps.

from __future__ import annotations

import contextlib
import getpass
import glob
import os
import re
import shutil
import tempfile
from collections.abc import Generator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from brewery.core.logging import BreweryLogger, get_logger
from brewery.core.version import version_parts
from brewery.providers.cask_directives import braces, script_env

log: BreweryLogger = get_logger(name=__name__)

# The variables brew clears before a formula's hook runs
_SECRET = re.compile("cookie|key|token|password|passphrase|auth", re.IGNORECASE)

_TOKEN = re.compile(r"\{\{([A-Za-z_][\w.]*)\}\}")

_GLOB = re.compile(r"[?*\[{]")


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
