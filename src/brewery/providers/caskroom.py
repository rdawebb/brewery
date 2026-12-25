"""Stage a cask into the Caskroom and install its artifacts.

macOS-only, like native casks themselves: `classify` sends every other host to brew.
"""

# This file contains code derived from Homebrew (https://github.com/Homebrew/brew)
# Copyright (c) 2009-present, Homebrew contributors
# Licensed under BSD 2-Clause License (see LICENSE-HOMEBREW)
#
# Portions of this module reimplement Homebrew's keg cask installing logic.

from __future__ import annotations

import ctypes
import errno
import getpass
import hashlib
import os
import plistlib
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import msgspec

from brewery.core.catalog import CaskRow
from brewery.core.config import BreweryENV
from brewery.core.errors import (
    BrewError,
    CellarError,
    ExtractionError,
    LinkError,
    UninstallStoppedError,
)
from brewery.core.host import current_platform
from brewery.core.logging import BreweryLogger, get_logger
from brewery.core.sudo import run_sudo
from brewery.providers import steps as install_steps
from brewery.providers.cask_directives import (
    remove,
    reopen,
    run_directives,
    run_script,
    script_env,
    undeletable,
)
from brewery.providers.cellar import clone_tree
from brewery.providers.extractor import extract_tar
from brewery.providers.linker import describe_existing
from brewery.providers.receipt import RECEIPT_NAME, current_arch, dumps_bytes

log: BreweryLogger = get_logger(name=__name__)

QUARANTINE = "com.apple.quarantine"
ALT_NAMES = "com.apple.metadata:kMDItemAlternateNames"
USER_APPROVED = 0x0040  # The quarantine flag set once the user lets an app open

# xattrs go through libc; os.getxattr/setxattr are Linux-only
_libc = ctypes.CDLL(None, use_errno=True)
_XATTR_ARGS = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t]
_libc.getxattr.argtypes = _libc.setxattr.argtypes = [
    *_XATTR_ARGS,
    ctypes.c_uint32,
    ctypes.c_int,
]
_libc.getxattr.restype = ctypes.c_ssize_t
_XATTR_NOFOLLOW = 0x0001

# brew's defaults for the dirs moved artifacts go to, keyed as its config.json keys them
DEFAULT_DIRS: Mapping[str, Path] = {
    "appdir": Path("/Applications"),
    "fontdir": Path.home() / "Library" / "Fonts",
    "qlplugindir": Path.home() / "Library" / "QuickLook",
    "colorpickerdir": Path.home() / "Library" / "ColorPickers",
    "prefpanedir": Path.home() / "Library" / "PreferencePanes",
    "dictionarydir": Path.home() / "Library" / "Dictionaries",
    "servicedir": Path.home() / "Library" / "Services",
    "input_methoddir": Path.home() / "Library" / "Input Methods",
    "audio_unit_plugindir": Path.home() / "Library/Audio/Plug-Ins/Components",
    "vst_plugindir": Path.home() / "Library/Audio/Plug-Ins/VST",
    "vst3_plugindir": Path.home() / "Library/Audio/Plug-Ins/VST3",
    "screen_saverdir": Path.home() / "Library" / "Screen Savers",
    "keyboard_layoutdir": Path("/Library/Keyboard Layouts"),
}

# Where macOS caches the keyboard layout list; `/System/Library/Caches` is a
# firmlink to the data volume, so it's writable by root even under SIP
_LAYOUT_CACHES = Path("/System/Library/Caches")

# Artifacts moved out of the Caskroom, and the dir a relative target lands in
_MOVED = {
    "app": "appdir",
    "suite": "appdir",
    "font": "fontdir",
    "qlplugin": "qlplugindir",
    "colorpicker": "colorpickerdir",
    "prefpane": "prefpanedir",
    "dictionary": "dictionarydir",
    "service": "servicedir",
    "input_method": "input_methoddir",
    "audio_unit_plugin": "audio_unit_plugindir",
    "vst_plugin": "vst_plugindir",
    "vst3_plugin": "vst3_plugindir",
    "screen_saver": "screen_saverdir",
    "keyboard_layout": "keyboard_layoutdir",
    "artifact": None,  # brew requires an absolute target
}

# Artifacts symlinked into the prefix, and where under it
_LINKED = {
    "binary": "bin",
    "command_wrapper": "bin",
    "manpage": "share/man",
    "bash_completion": "etc/bash_completion.d",
    "zsh_completion": "share/zsh/site-functions",
    "fish_completion": "share/fish/vendor_completions.d",
    "pwsh_completion": "share/pwsh/completions",
}

# Where brew writes a `command_wrapper`'s script, under the staged dir
_WRAPPERS = ".homebrew-command-wrappers"

# brew's `kext` caveat, which it adds for a cask that uninstalls one, from Sonoma
_KEXT_CAVEAT = (
    "requires a kernel extension to work.\n"
    "If the installation fails, retry after you enable it in:\n"
    "  System Settings → Privacy & Security\n\n"
    "For more information, refer to vendor documentation or this Apple Technical"
    " Note:\n  https://developer.apple.com/library/content/technotes/tn2459/_index.html"
)

# Uninstall directives that can remove what a pkg or installer script installed
_REMOVES_INSTALLED = ("pkgutil", "script", "early_script")

# The `*_steps` stages around a version's removal, in brew's order
_BEFORE_REMOVAL = ("preflight_steps", "uninstall_preflight_steps")
_AFTER_REMOVAL = ("postflight_steps", "uninstall_postflight_steps")

_MANPAGE_SECTION = re.compile(r"\.([1-8]|n|l)(?:\.gz)?$")

# brew's `Cask::Metadata::TIMESTAMP_FORMAT`, to the millisecond
_TIMESTAMP_FORMAT = "%Y%m%d%H%M%S.%f"

# Volume furniture brew leaves behind when copying out of a dmg
_DMG_METADATA = frozenset(
    {
        ".background",
        ".com.apple.timemachine.donotpresent",
        ".com.apple.timemachine.supported",
        ".DocumentRevisions-V100",
        ".DS_Store",
        ".fseventsd",
        ".MobileBackups",
        ".Spotlight-V100",
        ".TemporaryItems",
        ".Trashes",
        ".VolumeIcon.icns",
        ".HFS+ Private Directory Data\r",
        ".HFS+ Private Data\r",
        "Desktop DB",
        "Desktop DF",
    }
)

# Archives brewery can't open; raising falls back to brew
_UNSUPPORTED = {b"7z\xbc\xaf": "7z", b"Rar!": "rar", b"xar!": "xar"}

_VERSION_TAIL = re.compile(r"\b\d+\.\d+[^.]*\Z")

_TAR_MAGIC = (b"\x1f\x8b", b"BZh", b"\xfd7zXZ", b"\x28\xb5\x2f\xfd")

# One downloaded file, or a git checkout's files by their path in it
Download = Path | Mapping[str, Path]


def stage(
    row: CaskRow, download: Download, caskroom: Path, *, on_request: bool = True
) -> Path:
    """Unpack `download` into `Caskroom/<token>/<version>/` and record it as brew does.

    Everything staged is quarantined, the cached download left as it is; brew
    reads the version from `.metadata/<version>/` and the artifacts to uninstall
    from `.metadata/INSTALL_RECEIPT.json`.

    Args:
        row: The cask's catalog row.
        download: The verified download, from the downloader's cache, or a git
            checkout's files, each copied to its path in the version dir.
        caskroom: The Caskroom directory.
        on_request: False when it's installed for another cask's `depends_on`.

    Returns:
        The staged version directory.

    Raises:
        ExtractionError: If the download can't be unpacked or that version is
            already staged.
    """
    if not row.version or not row.url:
        raise ExtractionError(
            f"{row.token} has no version or url",
            archive=download if isinstance(download, Path) else None,
        )

    token_dir = caskroom / row.token
    staged = token_dir / row.version
    token_dir.mkdir(parents=True, exist_ok=True)

    stamp = f"{int(time.time()):x};brewery;"

    # Hidden, so `_scan_casks` never reports a half-staged version
    scratch = Path(tempfile.mkdtemp(prefix=".stage-", dir=token_dir))
    try:
        # Names a bare download from Content-Disposition
        pkgs = [a["pkg"][0] for a in row.artifacts or [] if "pkg" in a]
        own = len(pkgs) == 1 and Path(pkgs[0]).name == pkgs[0]  # No dirs or '..'
        name = pkgs[0] if own else _url_name(row.url) or row.token

        if isinstance(download, Mapping):
            for path, file in download.items():
                (scratch / path).parent.mkdir(parents=True, exist_ok=True)
                clone_tree(file, scratch / path)

        elif row.container == {"type": "naked"}:
            clone_tree(download, scratch / name)

        elif nested := (row.container or {}).get("nested"):
            _unpack_nested(download, scratch, nested, name=name, tmp=token_dir)

        else:
            _unpack(download, scratch, name=name)

        try:
            for path in _tree(scratch):
                mode = os.lstat(path).st_mode
                if not stat.S_ISLNK(mode) and not mode & stat.S_IWUSR:
                    os.chmod(path, mode | stat.S_IWUSR)
                # 0x0100 opts the staged app out of App Translocation
                _set_xattr(path, QUARANTINE, f"0181;{stamp}", follow=False)

        except OSError as exc:
            raise ExtractionError(f"couldn't quarantine {row.token}: {exc}") from exc

        try:
            scratch.rename(staged)

        except OSError as exc:
            raise ExtractionError(
                f"{row.token} {row.version} is already staged", dest=staged
            ) from exc

    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    try:
        _write_metadata(row, token_dir, on_request=on_request)
        if row.version == "latest" and isinstance(download, Path):
            # brew's `save_download_sha`, which its `upgrade --greedy` compares
            with download.open("rb") as fh:
                sha = hashlib.file_digest(fh, "sha256").hexdigest()
            (token_dir / ".metadata" / "LATEST_DOWNLOAD_SHA256").write_text(sha)

    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise

    return staged


def unstage(token: str, version: str, caskroom: Path) -> None:
    """Remove a staged version, and the cask's dir if nothing else is in it.

    Args:
        token: The cask's token.
        version: The staged version.
        caskroom: The Caskroom directory.
    """
    token_dir = caskroom / token
    shutil.rmtree(token_dir / version, ignore_errors=True)
    shutil.rmtree(token_dir / ".metadata" / version, ignore_errors=True)
    if token_dir.is_dir() and all(p.name == ".metadata" for p in token_dir.iterdir()):
        shutil.rmtree(token_dir)


def _write_metadata(row: CaskRow, token_dir: Path, *, on_request: bool) -> None:
    """Write the installed caskfile and receipt for an API cask.

    `runtime_dependencies` stays empty: brew's autoremove reads a cask's
    `depends_on` from the cask itself, not from this receipt.

    Args:
        row: The cask's catalog row.
        token_dir: The cask's Caskroom directory.
        on_request: Whether the user asked for it, rather than a dependent cask.
    """
    version = str(row.version)

    # The `target` key is install-time only
    artifacts = [
        {k: v for k, v in stanza.items() if k != "target"}
        for stanza in row.artifacts or []
    ]

    stamp = datetime.now(UTC).strftime(_TIMESTAMP_FORMAT)[:-3]
    casks = token_dir / ".metadata" / version / stamp / "Casks"
    casks.mkdir(parents=True)

    # brew's `to_installed_json_hash`, plus an empty list so it never looks them up
    caskfile: dict[str, Any] = {}
    if only_path := (row.url_specs or {}).get("only_path"):
        caskfile["url_specs"] = {"only_path": only_path}

    if not artifacts:
        caskfile["artifacts"] = []
    (casks / f"{row.token}.json").write_bytes(dumps_bytes(caskfile))

    receipt = {
        "homebrew_version": None,
        "loaded_from_api": True,
        "loaded_from_internal_api": False,
        "uninstall_flight_blocks": False,
        "installed_as_dependency": not on_request,
        "installed_on_request": on_request,
        "time": int(time.time()),
        "runtime_dependencies": {},
        "source": {
            "path": None,
            "tap": row.tap,
            "tap_git_head": None,
            "version": version,
        },
        "arch": current_arch(),
        "uninstall_artifacts": artifacts,
        "built_on": None,
    }
    (token_dir / ".metadata" / RECEIPT_NAME).write_bytes(dumps_bytes(receipt))


def install_artifacts(
    row: CaskRow,
    staged: Path,
    env: BreweryENV,
    *,
    dirs: Mapping[str, Path] | None = None,
    binaries: bool = True,
    languages: Sequence[str] = (),
    explicit: Mapping[str, Any] | None = None,
    reuse: Collection[Path] = (),
    temp: Path | None = None,
) -> str:
    """Move and link a staged cask's artifacts into place, as brew does.

    Apps, suites, ~/Library artifacts (fonts, plugins, prefpanes and the like) and
    generic artifacts are moved out, leaving a symlink in the version dir that brew's
    uninstall moves them back over; binaries, manpages and completions are symlinked
    into the prefix; a `pkg` is run through `installer`, an `installer script` run,
    and pre/postflight steps run where they come; on failure, whatever was already
    moved or linked is put back; what a pkg, script or step did stays, and so does
    the steps' `{{temp}}` dir if anything is in it.

    Args:
        row: The cask's catalog row.
        staged: The version dir `stage` returned.
        env: The Homebrew layout.
        dirs: Overrides for `DEFAULT_DIRS`, from `HOMEBREW_CASK_OPTS`; brew
            reads both back from `.metadata/config.json` to uninstall.
        binaries: False skips `binary` artifacts, as `--no-binaries` does.
        languages: `--language` values, recorded so `brew upgrade` keeps the variant.
        explicit: The installed config's `explicit` part, which an upgrade keeps.
        reuse: Targets an upgrade emptied rather than removed, to move into.
        temp: The steps' `{{temp}}`, which an upgrade shares with the old
            version's uninstall and cleans up; a new one if None.

    Returns:
        How to run an `installer manual`'s installer, which is left to the user,
        and brew's `kext` caveat; empty if neither.

    Raises:
        LinkError: If a target is already taken.
        CellarError: If an artifact's source is missing or can't be moved, or a
            pkg, script or step fails.
    """
    overrides = dirs or {}
    explicit = dict(explicit or {})
    dirs = {**DEFAULT_DIRS, **overrides, **_dir_values(explicit)}
    sources = _sources(row.url_specs, staged)
    done: list[tuple[str, Path, Path]] = []
    notes: list[str] = []
    ctx: install_steps.Context | None = None

    with ExitStack() as stack:  # Holds the steps' `{{temp}}` once there is one
        try:
            # The feed lists artifacts in brew's install order: preflight steps first,
            # apps before binaries into them, postflight steps last
            for stanza in row.artifacts or []:
                for key, args in stanza.items():
                    if key in install_steps.INSTALLING:
                        if ctx is None:
                            ctx = install_steps.context(
                                row.token,
                                str(row.version),
                                staged,
                                temp
                                or stack.enter_context(
                                    install_steps.scratch(row.token)
                                ),
                                env.prefix,
                                env.cellar,
                                dirs,
                            )

                        for block in args:
                            install_steps.run_steps(block["steps"], ctx)
                        continue

                    if key == "installer":
                        notes += _installer(args, sources, env, dirs)
                        continue

                    if key == "pkg":
                        _install_pkg(
                            sources / args[0], args[1] if len(args) > 1 else {}
                        )
                        continue

                    if key == "generated_script":  # Left in the version dir
                        _write_script(staged, args[0], args[1], env, dirs)
                        continue

                    if key == "generate_completions_from_executable":
                        for path in _generate_completions(
                            row.token, args, staged, env, dirs
                        ):
                            done.append((key, path, path))  # Unlinked on rollback
                        continue

                    if key not in _MOVED and key not in _LINKED:
                        continue  # `uninstall`, `zap` and the feed's own `target` hint

                    if key in ("binary", "command_wrapper") and not binaries:
                        continue

                    source, target = _locate(key, args, sources, env, dirs)
                    if key == "command_wrapper":
                        _write_wrapper(
                            source, args[1] if len(args) > 1 else {}, env, dirs
                        )

                    if not source.exists():
                        raise CellarError(
                            f"{row.token}: {source} is not there", path=source
                        )

                    if key in _MOVED:
                        _move_out(source, target, reuse=target in reuse)

                    elif not _link(source, target, env.cellar, binary=key == "binary"):
                        continue

                    done.append((key, source, target))

        except BaseException:
            for key, source, target in reversed(done):
                try:
                    if key in _MOVED:
                        source.unlink()
                        _relocate(target, source)

                    else:
                        target.unlink()

                except (OSError, CellarError) as exc:
                    log.warning(f"couldn't put back {target}: {exc}")

            raise

    if any(key == "qlplugin" for key, _, _ in done):
        subprocess.run(["qlmanage", "-r"], capture_output=True, check=False)

    if any(key == "keyboard_layout" for key, _, _ in done):
        _clear_layout_cache()

    if (
        (plat := current_platform())
        and (plat.macos_major or 0) >= 14
        and any(
            isinstance(d, dict) and "kext" in d
            for stanza in row.artifacts or []
            for key in ("uninstall", "zap")
            for d in stanza.get(key) or []
        )
    ):
        notes.append(_KEXT_CAVEAT)

    config = {
        "default": {k: str(v) for k, v in DEFAULT_DIRS.items()},
        "env": {k: str(v) for k, v in overrides.items()}
        | ({"languages": list(languages)} if languages else {}),
        "explicit": explicit,
    }
    (staged.parent / ".metadata" / "config.json").write_bytes(dumps_bytes(config))

    return "\n".join(notes)


def read_receipt(token_dir: Path) -> dict[str, Any] | None:
    """An installed cask's `INSTALL_RECEIPT.json`.

    Args:
        token_dir: The cask's Caskroom directory.

    Returns:
        The receipt, or None if it's missing or unreadable.
    """
    try:
        receipt = msgspec.json.decode(
            (token_dir / ".metadata" / RECEIPT_NAME).read_bytes()
        )

    except (OSError, ValueError):
        return None

    return receipt if isinstance(receipt, dict) else None


def uninstall_cask(
    token: str, env: BreweryENV, *, zap: bool = False, force: bool = False
) -> None:
    """Remove an installed cask from its receipt.

    Runs the `uninstall` directives (and `zap`'s), removes the moved and linked
    artifacts, then the staged version; `--zap` removes the whole Caskroom dir;
    the `*_steps` stanzas run around them, in brew's order, and the steps'
    `{{temp}}` dir is kept on failure if anything is in it.

    Args:
        token: The installed cask's token.
        env: The Homebrew layout.
        zap: Also run the `zap` directives, as `--zap` does.
        force: Log each step or directive that fails and carry on, so an
            uninstall a rerun can't finish still removes the cask; an artifact
            that can't be removed still stops it, keeping the receipt.

    Raises:
        CellarError: If the cask isn't installed or an artifact can't be located,
            before anything is changed.
        UninstallStoppedError: If a step, directive or removal fails once the
            uninstall has started; the receipt is kept, so a rerun can finish it.
    """
    token_dir = env.caskroom / token
    receipt = read_receipt(token_dir) or {}
    version, config = _installed(token_dir)
    dirs = _config_dirs(config)
    artifacts = receipt.get("uninstall_artifacts") or []
    keys = ("uninstall", "zap") if zap else ("uninstall",)
    directives = _expand_all(
        [d for stanza in artifacts for k in keys for d in stanza.get(k, [])], env, dirs
    )

    # Before any directive runs, so a bad artifact quits no app
    placed = [
        (key, _locate(key, args, token_dir / version, env, dirs)[1])
        for stanza in artifacts
        for key, args in stanza.items()
        if key in _MOVED or key in _LINKED
    ]

    # Written, not linked: a symlink there is something else's
    placed += [
        ("generate_completions_from_executable", path)
        for stanza in artifacts
        for path in _completion_paths(
            token,
            stanza.get("generate_completions_from_executable") or [],
            token_dir / version,
            env,
            dirs,
        ).values()
    ]

    apps = [target for key, target in placed if key == "app"]
    staged = _sources(_installed_specs(token_dir, version), token_dir / version)
    try:
        with ExitStack() as stack:
            ctx = None
            if any(install_steps.STAGES & stanza.keys() for stanza in artifacts):
                ctx = install_steps.context(
                    token,
                    version,
                    token_dir / version,
                    stack.enter_context(install_steps.scratch(token)),
                    env.prefix,
                    env.cellar,
                    dirs,
                )

            # In brew's order, around the directives and the artifacts' removal
            for key in _BEFORE_REMOVAL:
                install_steps.run_stage(artifacts, key, ctx, force=force)

            run_directives(
                directives,
                deferred=False,
                apps=apps,
                staged=staged,
                prefix=env.prefix,
                force=force,
            )

            reload = layouts = False
            cellar = env.cellar.resolve()

            # Not tolerated even when forced: the receipt is the only record of an
            # artifact left behind
            for key, target in placed:
                if key in _MOVED:
                    if undeletable(target):
                        raise CellarError(f"{target} can't be removed", path=target)

                    remove(target, sudo=True)
                    reload |= key == "qlplugin"
                    layouts |= key == "keyboard_layout"

                elif key == "generate_completions_from_executable":
                    if not target.is_symlink():  # Install skipped it
                        target.unlink(missing_ok=True)

                elif _cask_link(target, cellar):
                    target.unlink()

            if reload:
                subprocess.run(["qlmanage", "-r"], capture_output=True, check=False)

            if layouts:
                _clear_layout_cache()

            for key in _AFTER_REMOVAL:
                install_steps.run_stage(artifacts, key, ctx, force=force)

            run_directives(directives, deferred=True, force=force)

        if zap:
            shutil.rmtree(token_dir, ignore_errors=force)

        else:
            unstage(token, version, env.caskroom)

    # Not to brew: it would rerun what's already done (quits, scripts, steps)
    except (BrewError, OSError) as exc:
        hint = "" if force else "; `--force` carries on past what fails"
        raise UninstallStoppedError(
            f"{token}: uninstall stopped part way: {exc}{hint}", path=token_dir
        ) from exc


def upgrade_cask(
    row: CaskRow,
    download: Download,
    env: BreweryENV,
    *,
    dirs: Mapping[str, Path] | None = None,
    binaries: bool = True,
    languages: Sequence[str] = (),
) -> str:
    """Replace an installed cask with the version `row` describes.

    The old version's `uninstall` directives run (`signal` only if `on_upgrade`
    lists it), then its artifacts are set aside in its version dir, with its
    `*_steps` stanzas around them as on uninstall; an app dir the new version
    also installs is emptied rather than removed, since macOS treats a removed
    app as uninstalled; if staging or installing the new version fails, the old
    version, its receipt and its artifacts are put back, its pkgs and installer
    scripts rerun if its `pkgutil` or scripts removed them, its pre/postflight steps
    rerun, and any apps it quit are reopened; both versions' steps share one  `{{temp}}`,
    kept on failure if anything is in it; the user's Gatekeeper approval  of the old
    apps carries over to the new ones when they're signed by the same identity.

    Args:
        row: The new version's catalog row, already localised.
        download: The new version's verified download.
        env: The Homebrew layout.
        dirs: `HOMEBREW_CASK_OPTS` dir overrides; the installed config's
            `explicit` part is kept over them.
        binaries: False skips `binary` artifacts, as `--no-binaries` does.
        languages: `--language` values, recorded as on install.

    Returns:
        The new version's `installer manual` instructions, as `install_artifacts`.

    Raises:
        CellarError: If a step can't be done without root, or the cask isn't installed.
        OSError: If an artifact can't be moved.
    """
    token_dir = env.caskroom / row.token
    meta = token_dir / ".metadata"
    receipt = read_receipt(token_dir) or {}
    version, config = _installed(token_dir)
    old_specs = _installed_specs(token_dir, version)

    if old_specs is None:  # A tap's .rb caskfile, or none: assume it hasn't changed
        old_specs = row.url_specs

    old = receipt.get("uninstall_artifacts") or []
    old_staged = token_dir / version
    explicit = config.get("explicit") or {}
    new_dirs = {**DEFAULT_DIRS, **(dirs or {}), **_dir_values(explicit)}

    moved = [
        (key, _locate(key, args, old_staged, env, new_dirs)[1])
        for stanza in row.artifacts or []
        for key, args in stanza.items()
        if key in _MOVED
    ]

    keep = {target for _key, target in moved}
    old_dirs = _config_dirs(config)

    old_apps = [
        _locate(key, args, old_staged, env, old_dirs)[1]
        for stanza in old
        for key, args in stanza.items()
        if key == "app"
    ]

    new_apps = [target for key, target in moved if key == "app"]
    signers = _approved_signers(old_apps) if len(old_apps) == len(new_apps) else None
    saved = {p: p.read_bytes() for p in meta.iterdir() if p.is_file()}
    backups = [
        (p, p.with_name(f"{p.name}.upgrading")) for p in (old_staged, meta / version)
    ]

    directives = _expand_all(
        [d for stanza in old for d in stanza.get("uninstall", [])], env, old_dirs
    )
    old_sources = _sources(old_specs, old_staged)

    closed: list[str] = []
    done: list[tuple[str, Path, Path]] = []
    backed_up = False

    with ExitStack() as stack:  # Keeps `{{temp}}` if the upgrade fails
        temp: Path | None = None
        old_ctx: install_steps.Context | None = None
        if any(install_steps.STAGES & s.keys() for s in (*old, *(row.artifacts or []))):
            temp = stack.enter_context(install_steps.scratch(row.token))
            old_ctx = install_steps.context(
                row.token, version, old_staged, temp, env.prefix, env.cellar, old_dirs
            )

        try:
            for key in _BEFORE_REMOVAL:
                install_steps.run_stage(old, key, old_ctx)

            closed = run_directives(
                directives,
                deferred=False,
                upgrade=True,
                staged=old_sources,
                prefix=env.prefix,
            )
            _set_aside(row.token, old, old_sources, env, old_dirs, keep, done)

            for key in _AFTER_REMOVAL:
                install_steps.run_stage(old, key, old_ctx)

            run_directives(directives, deferred=True)

            for path, backup in backups:
                if path.exists():
                    path.rename(backup)
            backed_up = True

            staged = stage(
                row,
                download,
                env.caskroom,
                on_request=receipt.get("installed_on_request") is not False,
            )

            note = install_artifacts(
                row,
                staged,
                env,
                dirs=dirs,
                binaries=binaries,
                languages=languages,
                explicit=explicit,
                reuse=keep,
                temp=temp,
            )

        except BaseException:
            try:
                if backed_up:
                    shutil.rmtree(token_dir / str(row.version), ignore_errors=True)
                    shutil.rmtree(meta / str(row.version), ignore_errors=True)

                for path, backup in backups:
                    if backup.exists():
                        backup.rename(path)

                for p in meta.iterdir():
                    if p.is_file() and p not in saved:
                        p.unlink()

                for p, data in saved.items():
                    p.write_bytes(data)

                _rerun_steps(old, "preflight_steps", old_ctx)
                _put_back(done)

                # Maybe not needed if a failure occurs before these run
                if any(k in d for d in directives for k in _REMOVES_INSTALLED):
                    _reinstall(old, old_sources, row, env, old_dirs)

                _rerun_steps(old, "postflight_steps", old_ctx)

                reopen(closed, old_apps)

            except (OSError, CellarError) as exc:
                log.warning(f"couldn't put back {row.token} {version}: {exc}")

            raise

    for _path, backup in backups:
        shutil.rmtree(backup, ignore_errors=True)

    if signers:
        _inherit_approval(row.token, signers, new_apps)

    reopen(closed, new_apps)

    return note


def _approved_signers(apps: Sequence[Path]) -> list[str | None] | None:
    """The apps' signers, if the user has approved all of them.

    An app with no quarantine already opens without a prompt, so counts as approved.

    Args:
        apps: The installed version's apps.

    Returns:
        Each app's designated requirement, None where it isn't validly signed;
        None instead if any app is missing or unapproved.
    """
    for app in apps:
        status = _get_xattr(app, QUARANTINE)
        flags = re.match(r"[0-9a-f]+", status, re.IGNORECASE)
        if not app.exists() or (
            status and not (flags and int(flags[0], 16) & USER_APPROVED)
        ):
            return None

    return [_signer(app) for app in apps]


def _inherit_approval(token: str, signers: list[str | None], apps: list[Path]) -> None:
    """Mark the new apps approved if each is signed as its old version was.

    The quarantine stays, so Gatekeeper still checks them; best-effort: a failure
    just means macOS asks again.

    Args:
        token: The cask, for warnings.
        signers: `_approved_signers` for the old apps, in the same order as `apps`.
        apps: The new version's apps.
    """
    for requirement, app in zip(signers, apps, strict=True):
        match = _signed_by(app, requirement) if requirement else None
        if not match:
            why = "signer changed" if match is False else "signer couldn't be verified"
            log.warning(f"{token}'s {why}, so macOS may prompt at its next launch")
            return

    for app in apps:
        if not (status := _get_xattr(app, QUARANTINE)):
            continue  # Not quarantined, so nothing to approve

        approved = re.sub(
            r"\A[0-9a-f]+",
            lambda m: f"{int(m[0], 16) | USER_APPROVED:0{len(m[0])}x}",
            status,
            flags=re.IGNORECASE,
        )
        try:
            for path in _tree(app):
                _set_xattr(path, QUARANTINE, approved, follow=False)

        except OSError:
            log.warning(
                f"couldn't carry over {token}'s approval, so macOS may prompt at next launch"
            )


def _signer(app: Path) -> str | None:
    """An app's designated requirement, if it's signed.

    Args:
        app: The app.

    Returns:
        The requirement's text, or None.
    """
    cmd = ["codesign", "-d", "-r-", "--", str(app)]
    out = subprocess.run(cmd, capture_output=True, text=True, check=False).stdout

    return out.partition("designated => ")[2].strip() or None


def _signed_by(app: Path, requirement: str) -> bool | None:
    """Whether an app satisfies a designated requirement.

    Args:
        app: The app.
        requirement: The requirement's text.

    Returns:
        True or False, or None if it couldn't be checked.
    """
    cmd = ["codesign", "--verify", "--deep", "--strict"]
    cmd += ["-R", f"={requirement}", "--", str(app)]

    # codesign exits 3 when the app is validly signed but fails the requirement
    return {0: True, 3: False}.get(
        subprocess.run(cmd, capture_output=True, check=False).returncode
    )


def _rerun_steps(
    old: Sequence[Mapping[str, Any]], key: str, ctx: install_steps.Context | None
) -> None:
    """Rerun the old version's pre/postflight steps, after a failed upgrade.

    A step that fails is logged, so the rest of the rollback still runs.

    Args:
        old: The old version's receipt artifacts.
        key: `preflight_steps` or `postflight_steps`.
        ctx: The old version's context, sharing the upgrade's `{{temp}}`.
    """
    try:
        install_steps.run_stage(old, key, ctx, install=True)

    except CellarError as exc:
        log.warning(f"couldn't rerun the old {key}: {exc}")


def _set_aside(
    token: str,
    artifacts: list[dict[str, Any]],
    staged: Path,
    env: BreweryENV,
    dirs: Mapping[str, Path],
    keep: Collection[Path],
    done: list[tuple[str, Path, Path]],
) -> None:
    """Move an installed version's artifacts back into its version dir, and unlink its links.

    Generated completions go under its `.completions`, so the new version's are written
    fresh and a failed upgrade can put the old ones back.

    Args:
        token: The cask's token.
        artifacts: The receipt's `uninstall_artifacts`.
        staged: The installed version dir.
        env: The Homebrew layout.
        dirs: The installed config's dirs.
        keep: Targets to empty rather than move, so the new version reuses the dir.
        done: Appended with each artifact set aside, for `_put_back`.

    Raises:
        CellarError: If a target is protected, or something else is at a source.
    """
    cellar = env.cellar.resolve()
    for stanza in artifacts:
        for key, args in stanza.items():
            if key == "generate_completions_from_executable":
                for target in _completion_paths(
                    token, args, staged, env, dirs
                ).values():
                    if target.is_file() and not target.is_symlink():  # As uninstall
                        source = staged / ".completions" / target.name
                        source.parent.mkdir(exist_ok=True)
                        _relocate(target, source)
                        done.append((key, source, target))
                continue

            if key not in _MOVED and key not in _LINKED:
                continue

            source, target = _locate(key, args, staged, env, dirs)
            if key in _LINKED:
                if _cask_link(target, cellar):
                    target.unlink()
                    done.append((key, source, target))
                continue

            if not os.path.lexists(target):
                continue  # Gone already, so nothing to set aside

            if undeletable(target):
                raise CellarError(f"{target} can't be removed", path=target)

            if source.is_symlink():
                source.unlink()

            elif os.path.lexists(source):
                raise CellarError(f"{source} is in the way", path=source)

            source.parent.mkdir(parents=True, exist_ok=True)
            if target in keep and target.is_dir() and not target.is_symlink():
                source.mkdir()
                done.append((key, source, target))  # First, so a partial move goes back
                _fill(target, source)

            else:
                _relocate(target, source)
                done.append((key, source, target))


def _put_back(done: list[tuple[str, Path, Path]]) -> None:
    """Undo `_set_aside`, moving and linking each artifact back to its target.

    Args:
        done: The artifacts `_set_aside` handled.
    """
    for key, source, target in reversed(done):
        if key == "generate_completions_from_executable":
            _relocate(source, target)
            continue

        if key in _LINKED:
            if not os.path.lexists(target):
                target.symlink_to(source)
            continue

        if target.is_dir() and not target.is_symlink():
            _fill(source, target)
            source.rmdir()

        else:
            _relocate(source, target)
        source.symlink_to(target)


def _fill(source: Path, target: Path) -> None:
    """Move a dir's contents into another, existing dir.

    Args:
        source: The dir to empty.
        target: The dir to move them into.
    """
    for child in list(source.iterdir()):
        _relocate(child, target / child.name)


def _installed(token_dir: Path) -> tuple[str, dict[str, Any]]:
    """An installed cask's version and `config.json`.

    Args:
        token_dir: The cask's Caskroom directory.

    Returns:
        The version, read from the newest `.metadata/<version>/<stamp>` as brew
        does, and the config, empty if it's missing or unreadable.

    Raises:
        CellarError: If the cask has no installed version.
    """
    stamp = max(token_dir.glob(".metadata/*/*"), key=lambda p: p.name, default=None)
    if stamp is None:
        raise CellarError(f"{token_dir.name} has no installed version", path=token_dir)

    try:
        config = msgspec.json.decode(
            (token_dir / ".metadata" / "config.json").read_bytes()
        )

    except (OSError, ValueError):
        config = {}

    return stamp.parent.name, config if isinstance(config, dict) else {}


def _config_dirs(config: Mapping[str, Any]) -> dict[str, Path]:
    """The dirs an installed config moved artifacts to.

    Args:
        config: The installed `config.json`.

    Returns:
        `DEFAULT_DIRS`, overridden by the config's `default`, `env` and `explicit` parts.
    """
    dirs = {**DEFAULT_DIRS}
    for part in ("default", "env", "explicit"):
        dirs |= _dir_values(config.get(part) or {})

    return dirs


def _dir_values(part: Mapping[str, Any]) -> dict[str, Path]:
    """A config part's dirs, the keys whose values are strings.

    Args:
        part: One of a config's `default`, `env` or `explicit` parts.

    Returns:
        The dirs, as paths.
    """
    return {k: Path(v) for k, v in part.items() if isinstance(v, str)}


def _sources(url_specs: Mapping[str, Any] | None, staged: Path) -> Path:
    """Where a staged cask's artifact sources are: under a git checkout's `only_path`.

    Args:
        url_specs: The cask's `url_specs`.
        staged: The version dir.

    Returns:
        The dir artifact sources are relative to.
    """
    only_path = (url_specs or {}).get("only_path")

    return staged / only_path if only_path else staged


def _installed_specs(token_dir: Path, version: str) -> Mapping[str, Any] | None:
    """The `url_specs` an installed version's caskfile recorded.

    Args:
        token_dir: The cask's Caskroom directory.
        version: The installed version.

    Returns:
        The specs, empty if it has none; None if there's no readable JSON caskfile.
    """
    # Only the stamp varies, so the newest is the greatest
    newest = max(
        token_dir.glob(f".metadata/{version}/*/Casks/{token_dir.name}.json"),
        default=None,
    )
    if newest is None:
        return None

    try:
        caskfile = msgspec.json.decode(newest.read_bytes())

    except (OSError, ValueError):
        return None

    return (caskfile.get("url_specs") or {}) if isinstance(caskfile, dict) else None


def _cask_link(target: Path, cellar: Path) -> bool:
    """Whether a linked artifact's target is the cask's link to remove.

    Like `_link`, a formula's link is left alone.

    Args:
        target: The link's path.
        cellar: The resolved Cellar.

    Returns:
        True if it's a symlink that doesn't point into the Cellar.
    """
    return target.is_symlink() and not target.resolve().is_relative_to(cellar)


def _locate(
    key: str, args: list[Any], staged: Path, env: BreweryENV, dirs: Mapping[str, Path]
) -> tuple[Path, Path]:
    """Resolve an artifact's source and target.

    The feed's sibling `target` is computed before placeholders are expanded, so
    it is wrong for absolute targets; the target is worked out from `args` instead.

    Args:
        key: The artifact's stanza key.
        args: The stanza's value: a source, then an optional `{"target": …}`.
        staged: The version dir.
        env: The Homebrew layout.
        dirs: The dirs moved artifacts go to.

    Returns:
        Tuple of (source, target).

    Raises:
        CellarError: If the artifact names no target brew could place.
    """
    if key == "command_wrapper":  # Linked from where `_write_wrapper` writes it
        args = [f"{_WRAPPERS}/{args[0]}"]

    source = staged / _expand(args[0], env, dirs)  # Absolute source replaces `staged`
    given = args[1].get("target") if len(args) > 1 else None
    name = _expand(given, env, dirs) if given else source.name

    if key == "manpage":
        if not (section := _MANPAGE_SECTION.search(args[0])):
            raise CellarError(f"{args[0]} is not a man page name", path=source)

        return source, env.prefix / _LINKED[key] / f"man{section[1]}" / source.name

    if key == "bash_completion":
        name = Path(name).stem

    elif key == "zsh_completion" and not name.startswith("_"):
        name = f"_{Path(name).stem}"

    elif key == "fish_completion" and not name.endswith(".fish"):
        name = f"{Path(name).stem}.fish"

    elif key == "pwsh_completion" and not (
        name.startswith("_") and name.endswith(".ps1")
    ):
        name = f"_{Path(name).stem}.ps1"

    target = Path(name).expanduser()
    if target.is_absolute():
        return source, target

    if key in _LINKED:
        return source, env.prefix / _LINKED[key] / target

    if base := _MOVED[key]:
        return source, dirs[base] / target

    raise CellarError(f"{key} {args[0]} has no absolute target", path=source)


def _expand(value: str, env: BreweryENV, dirs: Mapping[str, Path]) -> str:
    """Expand the feed's path placeholders.

    Args:
        value: A string from the feed.
        env: The Homebrew layout.
        dirs: The dirs moved artifacts go to.

    Returns:
        The value with `$HOME`, `$HOMEBREW_PREFIX`, `$HOMEBREW_CELLAR` and `$APPDIR` filled in.
    """
    return (
        value.replace("/$HOME", str(Path.home()))
        .replace("$HOMEBREW_PREFIX", str(env.prefix))
        .replace("$HOMEBREW_CELLAR", str(env.cellar))
        .replace("$APPDIR", str(dirs["appdir"]))
    )


def _expand_all(value: Any, env: BreweryENV, dirs: Mapping[str, Path]) -> Any:
    """`_expand` every string in a directive or script spec.

    Args:
        value: A value from the feed, or a receipt.
        env: The Homebrew layout.
        dirs: The dirs moved artifacts go to.

    Returns:
        A copy with the placeholders filled in.
    """
    if isinstance(value, str):
        return _expand(value, env, dirs)

    if isinstance(value, list):
        return [_expand_all(v, env, dirs) for v in value]

    if isinstance(value, dict):
        return {k: _expand_all(v, env, dirs) for k, v in value.items()}

    return value


def _installer(
    specs: Sequence[Any], sources: Path, env: BreweryENV, dirs: Mapping[str, Path]
) -> list[str]:
    """Run an `installer script`, or say how to run an `installer manual`.

    Args:
        specs: The stanza's `{"manual": path}` or `{"script": spec}` dicts.
        sources: The staged dir the paths are relative to.
        env: The Homebrew layout.
        dirs: The dirs moved artifacts go to, for the script's placeholders.

    Returns:
        A manual installer's instructions, as brew prints them.

    Raises:
        CellarError: If a script is missing or fails.
    """
    notes = []
    for spec in specs:
        if isinstance(spec, dict) and isinstance(spec.get("manual"), str):
            path = shlex.quote(str(sources / spec["manual"]))
            notes.append(
                "only provides a manual installer. To run it and complete the"
                f" installation:\n  open {path}"
            )

        else:
            script = spec.get("script") if isinstance(spec, dict) else None
            run_script(_expand_all(script, env, dirs), sources, env.prefix)

    return notes


def _write_wrapper(
    path: Path, spec: Mapping[str, Any], env: BreweryENV, dirs: Mapping[str, Path]
) -> None:
    """Write a `command_wrapper`'s script.

    Either the cask's `content` as it is, or brew's `write_env_script`: the env
    as `K="V"` before an `exec` of the executable and its shell-quoted args.

    Args:
        path: The script's path, from `_locate`.
        spec: The stanza's options: `content`, or `executable` plus optional
            `args` and `env`.
        env: The Homebrew layout.
        dirs: The dirs moved artifacts go to.

    Raises:
        CellarError: If the stanza has neither `content` nor `executable`.
    """
    if "content" not in spec and "executable" not in spec:
        raise CellarError(f"{path.name} has no content or executable", path=path)

    if "content" in spec:
        script = _expand(spec["content"], env, dirs)

    else:
        assigns = "".join(
            f'{k}="{_expand(str(v), env, dirs)}" '
            for k, v in (spec.get("env") or {}).items()
        )
        argv = "".join(
            f"{shlex.quote(_expand(str(a), env, dirs))} "
            for a in spec.get("args") or []
        )
        exe = _expand(spec["executable"], env, dirs)
        script = f'#!/bin/bash\n{assigns}exec "{exe}" {argv}"$@"\n'

    path.parent.mkdir(exist_ok=True)
    path.write_text(script)
    path.chmod(0o555)


def _completion_paths(
    token: str,
    args: Sequence[Any],
    staged: Path,
    env: BreweryENV,
    dirs: Mapping[str, Path],
) -> dict[str, Path]:
    """Where a `generate_completions_from_executable` stanza writes each shell's script.

    Args:
        token: The cask's token, the base name if the executable has none.
        args: The stanza's value: the command, then its options; empty for none.
        staged: The version dir.
        env: The Homebrew layout.
        dirs: The dirs moved artifacts go to.

    Returns:
        Each shell's target.
    """
    if not args:
        return {}

    opts = args[-1] if isinstance(args[-1], dict) else {}
    fmt = opts.get("shell_parameter_format")
    shells = opts.get("shells") or [
        "bash",
        "zsh",
        "fish",
        *(["pwsh"] if fmt in ("cobra", "typer") else []),
    ]
    base = opts.get("base_name") or Path(_expand(args[0], env, dirs)).name or token

    return {
        shell: _locate(f"{shell}_completion", [base], staged, env, dirs)[1]
        for shell in shells
    }


def _generate_completions(
    token: str,
    args: Sequence[Any],
    staged: Path,
    env: BreweryENV,
    dirs: Mapping[str, Path],
) -> list[Path]:
    """Run a `generate_completions_from_executable` command for each shell, writing its output.

    A command that fails is logged and skipped, as brew does.

    Args:
        token: The cask's token.
        args: The stanza's value: the command, then its options.
        staged: The version dir, which a relative executable is in.
        env: The Homebrew layout.
        dirs: The dirs moved artifacts go to, for the command's placeholders.

    Returns:
        The scripts written.
    """
    opts = args[-1] if isinstance(args[-1], dict) else {}
    fmt = opts.get("shell_parameter_format")
    cmd = _expand_all([a for a in args if not isinstance(a, dict)], env, dirs)
    path = Path(cmd[0]).expanduser()
    executable = path if path.is_absolute() else staged / path

    if executable.exists():
        if not os.access(executable, os.X_OK):
            executable.chmod(executable.stat().st_mode | 0o111)
        cmd[0] = str(executable)  # Otherwise left for `PATH`

    written = []
    for shell, target in _completion_paths(token, args, staged, env, dirs).items():
        if target.is_symlink():  # A formula's or another cask's: not written through
            log.warning(f"{target} is a link from something else; skipping")
            continue

        extra = {"SHELL": shell}
        param = _shell_parameter(fmt, shell, cmd[0], extra)

        try:
            out = subprocess.run(
                [*cmd, *param],
                env=script_env(env.prefix) | extra,
                capture_output=True,
                check=True,
            ).stdout
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(out)

        except (OSError, subprocess.CalledProcessError) as exc:
            log.warning(f"failed to generate {shell} completions from {cmd[0]}: {exc}")
            continue

        written.append(target)

    return written


def _shell_parameter(
    fmt: str | None, shell: str, executable: str, env: dict[str, str]
) -> list[str]:
    """Shell-specific arguments to generate completions from an executable.

    Args:
        fmt: The stanza's `shell_parameter_format`.
        shell: `bash`, `zsh`, `fish` or `pwsh`.
        executable: The command's executable, which `click` names its variable after.
        env: The command's extra env, which some formats add to.

    Returns:
        The arguments to append to the command.
    """
    param = "powershell" if shell == "pwsh" else shell  # As cobra and clap take it

    match fmt:
        case None:
            return [param]
        case "arg":
            return [f"--shell={param}"]
        case "clap":
            env["COMPLETE"] = param
        case "click":
            prog = Path(executable).name.upper().replace("-", "_")
            env[f"_{prog}_COMPLETE"] = f"{param}_source"
        case "cobra":
            return ["completion", param]
        case "flag":
            return [f"--{param}"]
        case "typer":
            env["_TYPER_COMPLETE_TEST_DISABLE_SHELL_DETECTION"] = "1"
            return ["--show-completion", param]
        case "none":
            pass
        case _:  # A literal prefix, which takes the shell's own name
            return [f"{fmt}{shell}"]

    return []


def _write_script(
    staged: Path,
    name: str,
    spec: Mapping[str, Any],
    env: BreweryENV,
    dirs: Mapping[str, Path],
) -> None:
    """Write a `generated_script`'s content into the version dir, executable.

    Args:
        staged: The version dir.
        name: The script's path, relative to `staged`.
        spec: The stanza's options, with `content`.
        env: The Homebrew layout.
        dirs: The dirs moved artifacts go to, for the content's placeholders.

    Raises:
        CellarError: If the path leaves `staged`, as an absolute or `..` path or
            through a symlink.
    """
    path, parts = staged / name, Path(name).parts
    if (
        Path(name).is_absolute()
        or ".." in parts
        or any(
            staged.joinpath(*parts[:i]).is_symlink() for i in range(1, len(parts) + 1)
        )
    ):
        raise CellarError(f"generated_script {name} is outside {staged}", path=path)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_expand(spec["content"], env, dirs))
    path.chmod(0o755)


def _install_pkg(path: Path, options: Mapping[str, Any]) -> None:
    """Install a staged pkg with `installer`.

    Run without the user's environment, as Installer.app runs a pkg's scripts.

    Args:
        path: The staged pkg.
        options: The stanza's options; `choices` become `-applyChoiceChangesXML`.

    Raises:
        CellarError: If the pkg isn't there, or `installer` fails.
    """
    if not path.exists():
        raise CellarError(f"{path} is not there", path=path)

    user = getpass.getuser()
    args = ["/usr/sbin/installer", "-pkg", str(path), "-target", "/"]

    with tempfile.NamedTemporaryFile(suffix=".xml") as choices:
        if options.get("choices"):
            choices.write(plistlib.dumps(options["choices"]))
            choices.flush()
            args += ["-applyChoiceChangesXML", choices.name]

        run_sudo(*args, env={"LOGNAME": user, "USER": user, "USERNAME": user})


def _reinstall(
    old: Sequence[Mapping[str, Any]],
    sources: Path,
    row: CaskRow,
    env: BreweryENV,
    dirs: Mapping[str, Path],
) -> None:
    """Rerun the old version's installer scripts and pkgs, after a failed upgrade.

    brew's receipts leave `installer` and `pkg` out; then the new version's are
    used, if what they name is staged in the old: its scripts' executables, or
    the one pkg.

    Args:
        old: The old version's receipt artifacts.
        sources: The old version's staged dir, as `_sources` gives it.
        row: The new version's catalog row.
        env: The Homebrew layout.
        dirs: The old version's dirs, for a script's placeholders.
    """

    def stanzas(artifacts: Iterable[Mapping[str, Any]], key: str) -> list[list[Any]]:
        """Return the args of every `key` stanza in `artifacts`."""
        return [args for stanza in artifacts for k, args in stanza.items() if k == key]

    def scripts(artifacts: Iterable[Mapping[str, Any]]) -> list[Any]:
        """Return the expanded `script` of every installer stanza in `artifacts`."""
        return [
            _expand_all(i["script"], env, dirs)
            for args in stanzas(artifacts, "installer")
            for i in args
            if isinstance(i, dict) and isinstance(i.get("script"), dict)
        ]

    runs = scripts(old)
    if not stanzas(old, "installer"):
        runs = [
            s
            for s in scripts(row.artifacts or [])
            if (sources / str(s.get("executable", ""))).is_file()
        ]

    for spec in runs:
        run_script(spec, sources, env.prefix)

    pkgs: list[list[Any]] = stanzas(old, "pkg")
    if not pkgs:
        staged = [p for p in sources.rglob("*") if p.suffix in (".pkg", ".mpkg")]
        if len(staged) > 1:
            log.warning(f"can't tell which pkg to reinstall {row.token} from")

        if len(staged) != 1:
            return

        new = stanzas(row.artifacts or [], "pkg")
        options = new[0][1] if len(new) == 1 and len(new[0]) > 1 else {}
        pkgs = [[str(staged[0].relative_to(sources)), options]]

    for args in pkgs:
        _install_pkg(sources / args[0], args[1] if len(args) > 1 else {})


def _move_out(source: Path, target: Path, *, reuse: bool = False) -> None:
    """Move an artifact to its target, leaving a symlink to it at the source.

    Args:
        source: The artifact in the version dir.
        target: Where it goes.
        reuse: Whether an upgrade left the target as an empty dir to move into.

    Raises:
        LinkError: If the target is already taken.
    """
    empty = reuse and target.is_dir() and not any(target.iterdir())
    if empty and not source.is_dir():
        target.rmdir()

    elif empty:
        _fill(source, target)
        # The kept dir has the old version's quarantine; brew's `copy_xattrs`
        if quarantine := _get_xattr(source, QUARANTINE):
            with suppress(OSError):
                _set_xattr(target, QUARANTINE, quarantine)

        source.rmdir()
        source.symlink_to(target)
        _add_alt_name(target, source.name)
        return

    if os.path.lexists(target):
        raise LinkError([(str(target), describe_existing(str(target)))])

    target.parent.mkdir(parents=True, exist_ok=True)
    _relocate(source, target)
    source.symlink_to(target)
    _add_alt_name(target, source.name)


def _add_alt_name(target: Path, name: str) -> None:
    """Tell Spotlight a renamed artifact's original name.

    Best-effort, unlike brew: cosmetic, so not worth failing the install.

    Args:
        target: The moved artifact.
        name: Its name in the cask.
    """
    if name.casefold() == target.name.casefold():
        return

    names = _get_xattr(target, ALT_NAMES)
    if names.startswith("(") and names.endswith(")"):
        names = names[1:-1]

    # Some apps ship read-only, so make the top level writable first
    for path in (target, target.resolve()):
        with suppress(OSError):
            os.chmod(path, os.stat(path).st_mode | stat.S_IRUSR | stat.S_IWUSR)

    with suppress(OSError):
        _set_xattr(target, ALT_NAMES, f'({names}{", " if names else ""}"{name}")')


def _get_xattr(path: str | Path, name: str) -> str:
    """Read an xattr, following a symlink, best-effort.

    Args:
        path: The path to read.
        name: The xattr.

    Returns:
        Its value, empty if it has none or can't be read.
    """
    args = os.fsencode(path), name.encode()
    if (size := _libc.getxattr(*args, None, 0, 0, 0)) <= 0:
        return ""

    buf = ctypes.create_string_buffer(size)
    size = _libc.getxattr(*args, buf, size, 0, 0)

    return buf.raw[: max(size, 0)].decode(errors="replace")


def _set_xattr(path: str | Path, name: str, value: str, *, follow: bool = True) -> None:
    """Write an xattr.

    Args:
        path: The path to write.
        name: The xattr.
        value: Its value.
        follow: Whether to write a symlink's target rather than the link.

    Raises:
        OSError: If it can't be written.
    """
    data = value.encode()
    options = 0 if follow else _XATTR_NOFOLLOW

    if _libc.setxattr(os.fsencode(path), name.encode(), data, len(data), 0, options):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(path))


def _tree(root: Path) -> Iterator[str]:
    """A dir and everything under it, without following symlinks.

    Args:
        root: The dir.

    Yields:
        Each path, the dir first.
    """
    yield str(root)
    for dirpath, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            yield os.path.join(dirpath, name)


def _link(source: Path, target: Path, cellar: Path, *, binary: bool) -> bool:
    """Symlink `target` to `source`, as brew's `Symlinked` does.

    Args:
        source: The file in the Caskroom or an installed app.
        target: The link to create.
        cellar: The Cellar, whose formulae keep links they already own.
        binary: Whether to make the source executable.

    Returns:
        Whether a link was created: False if it was already there or a formula
        owns the target, so rollback leaves it alone.

    Raises:
        LinkError: If anything else is at the target.
    """
    if target.exists():
        real = target.resolve()
        if real == source.resolve():
            return False  # Already linked

        if target.is_symlink() and real.is_relative_to(cellar.resolve()):
            log.warning(f"{target} is from a formula; skipping link")
            return False

        raise LinkError([(str(target), describe_existing(str(target)))])

    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)  # brew's `ln -sfn` replaces a dangling link
    target.symlink_to(source)

    if binary and not os.access(source, os.X_OK):
        source.chmod(source.stat().st_mode | 0o111)

    return True


def _clear_layout_cache() -> None:
    """Delete macOS's keyboard layout caches, so the changed layouts are listed.

    Best-effort, as the layouts are already in place.
    """
    if caches := sorted(_LAYOUT_CACHES.glob("com.apple.IntlDataCache.le*")):
        try:
            run_sudo("/bin/rm", "-f", "--", *map(str, caches))

        except CellarError as exc:
            log.warning(f"couldn't clear the keyboard layout cache: {exc}")


def _relocate(source: Path, target: Path) -> None:
    """Rename `source` to `target`, copying with ditto across volumes.

    Through sudo when either parent isn't writable, such as the root-owned
    `/Library/Keyboard Layouts`.

    Args:
        source: The path to move.
        target: Its new path, which must not exist.

    Raises:
        CellarError: If `target` exists, or the move or cross-volume copy fails.
    """
    if os.path.lexists(target):
        raise CellarError(f"can't move {source} to {target}: it exists", path=target)

    if not all(os.access(p.parent, os.W_OK) for p in (source, target)):
        try:
            run_sudo("/bin/mv", "--", str(source), str(target))  # Copies across volumes

        except CellarError:
            # Whatever is at `target` is mv's partial copy
            if os.path.lexists(target):
                run_sudo("/bin/rm", "-rf", "--", str(target), check=False)
            raise

        return

    try:
        source.rename(target)

    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise CellarError(f"can't move {source} to {target}: {exc}") from exc

        try:
            _run(["ditto", str(source), str(target)])

        except ExtractionError as exc:
            # Whatever is at `target` is ditto's partial copy
            shutil.rmtree(target, ignore_errors=True)
            target.unlink(missing_ok=True)  # The file or link rmtree can't remove
            raise CellarError(f"can't move {source} to {target}: {exc}") from exc

        if source.is_dir() and not source.is_symlink():
            shutil.rmtree(source)

        else:
            source.unlink()


def _unpack(download: Path, dest: Path, *, name: str) -> None:
    """Unpack a dmg, zip or tar into `dest`, or copy any other file (a pkg) in as `name`.

    The cache names files by digest, so the container is told by its contents.

    Args:
        download: The downloaded container.
        dest: The empty directory to unpack into.
        name: The filename a bare download is staged under.

    Raises:
        ExtractionError: If the container is one brewery can't open.
    """
    with download.open("rb") as fh:
        head = fh.read(512)
        fh.seek(max(download.stat().st_size - 512, 0))
        tail = fh.read(512)

    if head.startswith(b"PK\x03\x04"):
        _run(["ditto", "-x", "-k", str(download), str(dest)])

    elif tail.startswith(b"koly"):
        _unpack_dmg(download, dest)

    elif head.startswith(_TAR_MAGIC) or head[257:262] == b"ustar":
        extract_tar(download, dest)

    elif head.startswith(b"xar!") and name.endswith((".pkg", ".mpkg")):
        clone_tree(download, dest / name)  # A flat pkg, which `installer` takes as is

    elif kind := _UNSUPPORTED.get(head[:4]):
        raise ExtractionError(f"can't unpack a {kind} archive", archive=download)

    else:
        clone_tree(download, dest / name)


def _unpack_nested(
    download: Path, dest: Path, nested: str, *, name: str, tmp: Path
) -> None:
    """Unpack `download` into a temp dir, then the container at `nested` into `dest`.

    Args:
        download: The downloaded outer container.
        dest: The empty directory to unpack into.
        nested: The inner container's path inside the outer one.
        name: The filename a bare outer download is unpacked under.
        tmp: The directory to make the temp dir in.

    Raises:
        ExtractionError: If either container can't be opened, or `nested` leaves
            the outer one.
    """
    outer = Path(tempfile.mkdtemp(prefix=".nested-", dir=tmp))
    try:
        _unpack(download, outer, name=name)
        inner = outer / nested
        if not inner.resolve().is_relative_to(outer.resolve()):
            raise ExtractionError(
                f"nested {nested} is outside the download", archive=download
            )

        _unpack(inner, dest, name=inner.name)

    finally:
        shutil.rmtree(outer, ignore_errors=True)


def _unpack_dmg(dmg: Path, dest: Path) -> None:
    """Copy a disk image's contents into `dest`, minus volume furniture.

    Args:
        dmg: The disk image.
        dest: The directory to copy into.
    """
    with tempfile.TemporaryDirectory() as mount_dir:
        # "qn" pages past and declines a licence prompt
        out = _run(
            [
                "hdiutil", "attach", "-plist", "-nobrowse", "-readonly",
                "-mountrandom", mount_dir, str(dmg),
            ],
            stdin="qn\n",
        )  # fmt: skip

        mounts = [
            Path(e["mount-point"])
            for e in plistlib.loads(out.encode())["system-entities"]
            if "mount-point" in e
        ]

        try:
            for mount in mounts:
                for entry in mount.iterdir():
                    # The `Applications` shortcut points out of the image
                    if entry.name in _DMG_METADATA or (
                        entry.is_symlink() and os.readlink(entry).startswith("/")
                    ):
                        continue

                    _run(["ditto", str(entry), str(dest / entry.name)])

        finally:
            for mount in mounts:
                subprocess.run(
                    ["hdiutil", "detach", "-force", str(mount)],
                    capture_output=True,
                    check=False,
                )


def _url_name(url: str) -> str:
    """The download's filename.

    Args:
        url: The cask's download URL.

    Returns:
        The last path segment with an extension, else the last one, else "".
    """
    parts = [unquote(p) for p in urlsplit(url).path.split("/") if p]
    for part in reversed(parts):
        # brew's `Pathname#extname`: a trailing version number isn't one
        if posixpath.splitext(part)[1] and (
            not _VERSION_TAIL.search(part) or part.endswith(".7z")
        ):
            return part

    return parts[-1] if parts else ""


def _run(cmd: list[str], *, stdin: str | None = None) -> str:
    """Run one staging tool, mapping failure to ExtractionError.

    Args:
        cmd: The command to run.
        stdin: Text to feed the command, or None for no input.

    Returns:
        The command's stdout.

    Raises:
        ExtractionError: If the command exits non-zero or is not installed.
    """
    try:
        proc = subprocess.run(
            cmd,
            input=stdin,
            capture_output=True,
            text=True,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            check=False,
        )

    except OSError as exc:
        raise ExtractionError(f"{cmd[0]} failed: {exc}") from exc

    if proc.returncode != 0:
        raise ExtractionError(f"{cmd[0]} failed: {proc.stderr.strip()}")

    return proc.stdout
