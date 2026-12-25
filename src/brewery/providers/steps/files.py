"""The steps that act on files: move, copy, link, remove, edit and change modes."""

# This file contains code derived from Homebrew (https://github.com/Homebrew/brew)
# Copyright (c) 2009-present, Homebrew contributors
# Licensed under BSD 2-Clause License (see LICENSE-HOMEBREW)
#
# Portions of this module reimplement Homebrew's install steps.

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from brewery.core.errors import CellarError
from brewery.core.logging import BreweryLogger, get_logger
from brewery.core.sudo import run_sudo
from brewery.providers.cask_directives import remove, sudo_each, undeletable

from .context import Context, _existing, _expand, _matches, _path

log: BreweryLogger = get_logger(name=__name__)

_REGEXP_FLAGS = {1: re.IGNORECASE, 2: re.VERBOSE, 4: re.DOTALL}

_APP_MANAGEMENT = (
    "macOS prevents modifying apps without App Management permissions, even with "
    "sudo. Approve the prompt if one was shown, or add your terminal under System "
    "Settings → Privacy & Security → App Management, then try again."
)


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
