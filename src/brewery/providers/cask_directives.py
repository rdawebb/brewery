"""Run a cask's `uninstall` and `zap` directives.

macOS-only, like native casks; `pkgutil`, a `delete` the user can't do and a
script asking for it run through sudo as brew's do; other steps that would need
root raise instead, and the cask goes to brew.
"""

# This file contains code derived from Homebrew (https://github.com/Homebrew/brew)
# Copyright (c) 2009-present, Homebrew contributors
# Licensed under BSD 2-Clause License (see LICENSE-HOMEBREW)
#
# Portions of this module reimplement Homebrew's cask uninstall directives.

from __future__ import annotations

import contextlib
import functools
import getpass
import glob
import os
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import time
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from brewery.core.errors import CellarError
from brewery.core.logging import BreweryLogger, get_logger
from brewery.core.sudo import run_sudo

log: BreweryLogger = get_logger(name=__name__)

# `ORDERED_DIRECTIVES`, less those `classify_uninstall` sends to brew
_ORDER = (
    "early_script",
    "launchctl",
    "quit",
    "signal",
    "login_item",
    "kext",
    "script",
    "pkgutil",
    "delete",
    "trash",
    "rmdir",
)

# What `bin/brew` passes on from the user's environment, besides `HOMEBREW_*`
_SCRIPT_ENV = frozenset(
    {
        "BAT_CONFIG_PATH",
        "BAT_THEME",
        "HOME",
        "SHELL",
        "TERM",
        "TERMINFO",
        "TERMINFO_DIRS",
        "COLUMNS",
        "DISPLAY",
        "LOGNAME",
        "USER",
        "CI",
        "SSH_AUTH_SOCK",
        "SUDO_ASKPASS",
        "http_proxy",
        "https_proxy",
        "ftp_proxy",
        "no_proxy",
        "all_proxy",
        "HTTPS_PROXY",
        "FTP_PROXY",
        "ALL_PROXY",
    }
)

_RUNNING_APPS_JS = """
ObjC.import('AppKit')
function run() {
  var apps = $.NSWorkspace.sharedWorkspace.runningApplications, out = []
  for (var i = 0; i < apps.count; i++) {
    var app = apps.objectAtIndex(i), id = app.bundleIdentifier
    if (!id.isNil()) out.push(app.processIdentifier + '\\t' + ObjC.unwrap(id))
  }
  return out.join('\\n')
}
"""

_QUIT_JS = """
ObjC.import('stdlib')
function run(argv) {
  var app = Application(argv[0])
  try { app.quit() } catch (err) { if (app.running()) $.exit(1) }
  $.exit(0)
}
"""

_LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework"
    "/Frameworks/LaunchServices.framework/Support/lsregister"
)

_TRASH_JS = """
ObjC.import('Foundation')
function run(argv) {
  var fm = $.NSFileManager.defaultManager, failed = []
  argv.forEach(function (p) {
    var url = $.NSURL.fileURLWithPath(p)
    if (!fm.trashItemAtURLResultingItemURLError(url, null, null)) failed.push(p)
  })
  return failed.join('\\n')
}
"""


def run_directives(
    stanzas: Sequence[Mapping[str, Any]],
    *,
    deferred: bool,
    upgrade: bool = False,
    apps: Sequence[Path] = (),
    staged: Path | None = None,
    prefix: Path | None = None,
    force: bool = False,
) -> list[str]:
    """Run the stanzas' directives, one directive at a time across all of them.

    Args:
        stanzas: The `uninstall` (and with `--zap`, `zap`) directive dicts, in
            order, with path placeholders filled in.
        deferred: True for `rmdir`, which runs once the artifacts are removed.
        upgrade: Skip `login_item`, and `signal` unless the stanza's `on_upgrade`
            lists it.
        apps: The cask's installed apps, whose login items `login_item` removes too.
        staged: The installed version's sources, which a script's relative
            executable is in; needed for `script` and `early_script`.
        prefix: The Homebrew prefix, whose `bin` and `sbin` lead a script's PATH.
        force: Log a directive that fails and carry on with the rest.

    Returns:
        The bundle ids `quit` closed, for an upgrade to reopen.

    Raises:
        CellarError: If a step needs root, or a path can't be deleted.
    """
    closed: list[str] = []
    for name in _ORDER:
        if (name == "rmdir") != deferred:
            continue

        for stanza in stanzas:
            if name not in stanza:
                continue

            # `on_upgrade` only takes quit and signal
            if upgrade and (
                name == "login_item"
                or (
                    name == "signal" and name not in _flat(stanza.get("on_upgrade", []))
                )
            ):
                continue

            with tolerate(force, f"`{name}`"):
                if name == "login_item":
                    _login_item(_flat(stanza[name]), apps)

                elif name in ("script", "early_script"):
                    if staged is None or prefix is None:
                        raise CellarError(f"`{name}` needs the staged dir and prefix")

                    run_script(stanza[name], staged, prefix)
                    time.sleep(1)  # Lets whatever the uninstaller started finish

                else:
                    closed += _RUNNERS[name](_flat(stanza[name])) or []

    return closed


def reopen(bundle_ids: Sequence[str], apps: Iterable[Path]) -> None:
    """Reopen any apps an upgrade quit.

    Args:
        bundle_ids: The bundle ids `run_directives` returned.
        apps: The new version's apps, registered with Launch Services first.
    """
    if not bundle_ids:
        return

    for app in apps:
        if app.exists():
            _run(_LSREGISTER, "-f", str(app))

    for bundle_id in bundle_ids:
        _run("open", "-b", bundle_id)


@contextlib.contextmanager
def tolerate(force: bool, what: str) -> Generator[None]:
    """Log and carry on past a failure when forced, as `uninstall --force` does.

    Args:
        force: Carry on rather than raise.
        what: What failed, for the warning.

    Yields:
        Nothing.
    """
    try:
        yield

    except (CellarError, OSError) as exc:
        if not force:
            raise

        log.warning(f"--force: carried on past {what}: {exc}")


def remove(path: Path, *, sudo: bool = False) -> None:
    """Remove a file, link or directory tree, if it's there.

    Args:
        path: The path to remove.
        sudo: On a denial, clear its flags, mode and ACLs and retry, then finish
            through sudo, as brew's `gain_permissions_remove` does for a cask's
            artifacts.

    Raises:
        PermissionError: If the user can't remove it and `sudo` is false.
        CellarError: If it can't be removed even with sudo.
    """
    try:
        _remove(path)

    except PermissionError:
        if not sudo:
            raise

        target = str(path)
        flags = ["-h"] if path.is_symlink() else ["-R"] if path.is_dir() else []
        for cmd in (
            ("/usr/bin/chflags", *flags, "--", "000", target),
            ("/bin/chmod", *flags, "--", "u+rwx", target),
            ("/bin/chmod", *flags, "-N", target),
        ):
            with contextlib.suppress(OSError):  # No chflags off macOS
                _run(*cmd)

        try:
            _remove(path)

        except PermissionError:
            # Root's rm ignores mode and ACLs; only flags like `uchg` stop it
            run_sudo("/usr/bin/chflags", *flags, "--", "000", target, check=False)
            run_sudo("/bin/rm", "-r", "-f", "--", target)


def _remove(path: Path) -> None:
    """Remove a file, link or directory tree, if it's there, as the user.

    Args:
        path: The path to remove.
    """
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)

    else:
        path.unlink(missing_ok=True)


def _flat(value: Any) -> list[str]:
    """A directive's value as a flat list of strings.

    Args:
        value: The directive's value, possibly a nested list.

    Returns:
        The value as a flat list of strings.
    """
    if isinstance(value, list):
        return [s for v in value for s in _flat(v)]

    return [str(value)]


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    """Run a command, capturing its output and ignoring its exit status.

    Args:
        *args: The command and its arguments.

    Returns:
        The completed process, with text stdout and stderr.
    """
    return subprocess.run(args, capture_output=True, text=True, check=False)


def script_env(prefix: Path) -> dict[str, str]:
    """Brew's filtered environment, which a cask's commands run in.

    Args:
        prefix: The Homebrew prefix, whose `bin` and `sbin` lead PATH.

    Returns:
        The allowed and `HOMEBREW_*` variables brewery has, with brew's PATH.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if v and (k in _SCRIPT_ENV or k.startswith("HOMEBREW_"))
    }
    env["PATH"] = f"{prefix}/bin:{prefix}/sbin:/usr/bin:/bin:/usr/sbin:/sbin"

    return env


def run_script(
    spec: Any,
    staged: Path,
    prefix: Path,
    *,
    extra_env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    stdin: bytes | None = None,
    env: Mapping[str, str] | None = None,
) -> bytes:
    """Run an `installer script`, or an uninstall `script`, as brew does.

    The script sees brew's filtered environment rather than brewery's, with the
    prefix's `bin` and `sbin` leading PATH; it gets `input` on stdin, and its
    output is kept for the error if it fails.

    Args:
        spec: The stanza's value: an executable, or a dict of `executable`,
            `args`, `input`, `sudo` and `must_succeed`.
        staged: Where a relative executable is; one not there is looked up on PATH.
        prefix: The Homebrew prefix.
        extra_env: Variables to set on top, as a `run` step's `env`.
        cwd: The dir to run it in, as a `run` step's `chdir`; not with `sudo`.
        stdin: Bytes to send in place of `input`, as a `run` step's `stdin_path`.
        env: The environment to start from in place of `script_env`'s.

    Returns:
        Its stdout.

    Raises:
        CellarError: If there's no such executable, or it fails and `must_succeed`
            isn't false.
    """
    spec = {"executable": spec} if isinstance(spec, str) else spec
    given = spec.get("executable") if isinstance(spec, Mapping) else None
    if not isinstance(given, str) or not given:
        raise CellarError("script has no executable")

    env = dict(script_env(prefix) if env is None else env) | dict(extra_env or {})

    exe = staged / os.path.expanduser(given)  # An absolute path replaces `staged`
    if exe.exists():
        if not os.access(exe, os.X_OK):
            with contextlib.suppress(OSError):  # Root's: running it says why
                exe.chmod(exe.stat().st_mode | 0o111)

    elif found := "/" not in given and shutil.which(given, path=env["PATH"]):
        exe = Path(found)

    else:
        raise CellarError(f"script {given} does not exist")

    args = [str(exe), *map(str, spec.get("args") or [])]
    if stdin is None:
        stdin = "".join(_flat(spec.get("input", []))).encode()
    if spec.get("sudo") is True:
        proc = run_sudo(*args, stdin=stdin, env=env, check=False)

    else:
        try:
            proc = subprocess.run(
                args, input=stdin, env=env, cwd=cwd, capture_output=True, check=False
            )

        except OSError as exc:
            raise CellarError(f"can't run {given}: {exc}") from exc

    if proc.returncode and spec.get("must_succeed") is not False:
        out = (proc.stderr or proc.stdout).decode(errors="replace").strip()
        tail = "\n".join(out.splitlines()[-5:])
        raise CellarError(f"{given} failed ({proc.returncode}): {tail}")

    return proc.stdout or b""


def _wildcard(pattern: str) -> re.Pattern[str]:
    """A `*` wildcard as an anchored, case-insensitive pattern.

    Args:
        pattern: The pattern, possibly with `*` wildcards.

    Returns:
        The compiled pattern, to use with `fullmatch`.
    """
    return re.compile(".*".join(map(re.escape, pattern.split("*"))), re.IGNORECASE)


def _running_apps() -> list[tuple[int, str]]:
    """The running applications, as (pid, bundle id).

    Returns:
        A (pid, bundle id) pair for each running app that has a bundle id.
    """
    out = _run("osascript", "-l", "JavaScript", "-e", _RUNNING_APPS_JS).stdout
    rows = (line.partition("\t") for line in out.splitlines())

    return [(int(pid), bid) for pid, _, bid in rows if pid.isdigit() and bid]


def _expand(bundle_id: str, apps: list[tuple[int, str]]) -> list[str]:
    """A bundle id, or the running apps' ids its `*` wildcard matches.

    Args:
        bundle_id: The bundle id, possibly with `*` wildcards.
        apps: The running apps, as (pid, bundle id).

    Returns:
        The bundle ids that match the pattern.
    """
    if "*" not in bundle_id:
        return [bundle_id]

    pattern = _wildcard(bundle_id)

    return [bid for _, bid in apps if pattern.fullmatch(bid)]


def _hosting(bundle_id: str, apps: list[tuple[int, str]]) -> bool:
    """Whether the app is one this process runs inside, such as its terminal.

    Args:
        bundle_id: The app's bundle id.
        apps: The running apps, as (pid, bundle id).

    Returns:
        True if this process is a descendant of one of the app's processes.
    """
    ancestors = _ancestors()

    return any(p in ancestors and b.lower() == bundle_id.lower() for p, b in apps)


@functools.cache
def _ancestors() -> frozenset[int]:
    """This process and its ancestors, which don't change during a run.

    Returns:
        The pids of the process and its ancestors.
    """
    out = _run("ps", "-A", "-o", "pid=,ppid=").stdout
    parent = {int(p): int(pp) for p, pp in (line.split() for line in out.splitlines())}
    ancestors, pid = set(), os.getpid()
    while pid > 1 and pid not in ancestors:
        ancestors.add(pid)
        pid = parent.get(pid, 0)

    return frozenset(ancestors)


def _gui() -> bool:
    """Whether this user is logged in at the console.

    Returns:
        True if `who` lists this user on the console.
    """
    user = getpass.getuser()

    return any(
        line.split()[:2] == [user, "console"]
        for line in _run("who").stdout.splitlines()
    )


def _is_running(bundle_id: str) -> bool:
    """Whether an app with this bundle id is running.

    Args:
        bundle_id: The app's bundle id, matched case-insensitively.

    Returns:
        True if a running app has this bundle id.
    """
    return any(b.lower() == bundle_id.lower() for _, b in _running_apps())


def _quit(bundle_ids: list[str]) -> list[str]:
    """Ask each app to quit, waiting up to 10 seconds.

    Args:
        bundle_ids: Bundle ids, possibly with `*` wildcards.

    Returns:
        The bundle ids that quit.
    """
    closed: list[str] = []
    apps = _running_apps()
    running = {b.lower() for _, b in apps}
    gui: bool | None = None  # `who`, run for the first running app
    for bundle_id in [b for pattern in bundle_ids for b in _expand(pattern, apps)]:
        if bundle_id.lower() not in running:
            continue

        if gui is None:
            gui = _gui()

        if not gui:
            log.warning(f"Not logged into a GUI; skipping quitting {bundle_id}")
            continue

        if _hosting(bundle_id, apps):
            log.warning(f"Skipping quitting {bundle_id}: brewery is running inside it")
            continue

        deadline = time.monotonic() + 10
        while _run(
            "osascript", "-l", "JavaScript", "-e", _QUIT_JS, bundle_id
        ).returncode or (_is_running(bundle_id)):
            if time.monotonic() > deadline:
                log.warning(f"{bundle_id} did not quit")
                break

            time.sleep(0.5)  # Let it shut down before asking again

        else:
            closed.append(bundle_id)
            running.discard(bundle_id.lower())  # Listed twice: don't quit it again

    return closed


def _launchctl_list() -> list[tuple[int, str]]:
    """launchd's jobs in this user's domain, as (pid, label); pid 0 if not running.

    Returns:
        A (pid, label) pair for each job `launchctl list` shows.
    """
    rows = (
        line.split("\t") for line in _run("launchctl", "list").stdout.splitlines()[1:]
    )

    return [(int(r[0]) if r[0].isdigit() else 0, r[2]) for r in rows if len(r) == 3]


def _signal(values: list[str]) -> None:
    """Send each (signal, bundle id) pair to the app's processes.

    Only processes this user owns are signalled.

    Args:
        values: Signal names and bundle ids, alternating.

    Raises:
        CellarError: If a signal name is unknown or has no bundle id with it.
    """
    try:
        pairs = [
            (
                int(n)
                if n.isdigit()
                else signal.Signals[f"SIG{n.removeprefix('SIG')}"],
                p,
            )
            for n, p in zip(values[::2], values[1::2], strict=True)
        ]

    except (KeyError, ValueError) as exc:
        raise CellarError(f"bad signal directive {values}: {exc}") from exc

    apps, jobs = _running_apps(), _launchctl_list()
    uid = str(os.getuid())
    for signum, pattern in pairs:
        for bundle_id in _expand(pattern, apps):
            label = re.compile(
                rf"(?:application\.)?{re.escape(bundle_id)}(?:\.\d+){{0,2}}"
            )
            pids = [pid for pid, job in jobs if pid and label.fullmatch(job)]
            if not pids:
                continue

            if _hosting(bundle_id, apps):
                log.warning(
                    f"Skipping signalling {bundle_id}: brewery is running inside it"
                )
                continue

            # brewery may run as root, so only this user's own processes
            out = _run("ps", "-o", "pid=,uid=", "-p", ",".join(map(str, pids))).stdout
            rows = (line.split() for line in out.splitlines())
            for pid in [int(row[0]) for row in rows if row[1:] == [uid]]:
                try:
                    os.kill(pid, signum)

                except OSError as exc:
                    log.warning(f"Failed to signal {bundle_id} ({pid}): {exc}")

            time.sleep(3)


def _login_item(names: list[str], apps: Sequence[Path]) -> None:
    """Remove the login items for the cask's apps, then those it names.

    Best-effort: a failure just warns.

    Args:
        names: The login items' names.
        apps: The cask's installed apps.
    """
    items = [*(("path", str(app)) for app in apps), *(("name", n) for n in names)]
    for kind, item in items:
        quoted = item.replace("\\", "\\\\").replace('"', '\\"')
        result = _run(
            "osascript",
            "-e",
            'tell application "System Events" to delete every login item '
            f'whose {kind} is "{quoted}"',
        )

        if result.returncode:
            log.warning(f"Removal of login item {item} failed. {result.stderr.strip()}")


def _launchctl(services: list[str]) -> None:
    """Remove launchd services and their plists.

    Args:
        services: Service labels, possibly with `*` wildcards.

    Raises:
        CellarError: If a service is in the system domain, which needs root.
    """
    jobs = _launchctl_list() if any("*" in s for s in services) else []
    labels: list[str] = []

    for service in services:
        if "*" not in service:
            labels.append(service)
            continue

        pattern = _wildcard(service)
        labels += [job for pid, job in jobs if pid and pattern.fullmatch(job)]

    uid = os.getuid()
    for label in labels:
        system = [
            Path("/Library") / d / f"{label}.plist"
            for d in ("LaunchAgents", "LaunchDaemons")
        ]
        if (
            any(p.exists() for p in system)
            or not _run("launchctl", "print", f"system/{label}").returncode
        ):
            raise CellarError(f"launchctl service {label} needs root")

        found = any(
            not _run("launchctl", "print", f"{domain}/{uid}/{label}").returncode
            for domain in ("gui", "user")
        ) or bool(
            (r := _run("launchctl", "list", label)).stdout.strip() and not r.returncode
        )

        if found and not _run("launchctl", "remove", label).returncode:
            time.sleep(1)

        for d in ("LaunchAgents", "LaunchDaemons"):
            (Path.home() / "Library" / d / f"{label}.plist").unlink(missing_ok=True)

        if label.startswith("/") and Path(label).exists():  # A path to a plist
            _run("launchctl", "unload", "-w", "--", label)
            Path(label).unlink(missing_ok=True)
            time.sleep(1)


def braces(pattern: str) -> list[str]:
    """Expand `{a,b}` alternatives.

    Args:
        pattern: A glob pattern, possibly with `{a,b}` alternatives.

    Returns:
        The pattern once for each combination of alternatives.
    """
    if not (m := re.search(r"\{([^{}]*)\}", pattern)):
        return [pattern]

    head, tail = pattern[: m.start()], pattern[m.end() :]

    return [p for alt in m[1].split(",") for p in braces(head + alt + tail)]


def _resolve(action: str, paths: Iterable[str]) -> Iterator[list[Path]]:
    """Resolve each path's glob matches.

    Relative paths, `.`/`..` segments and the paths brew never deletes are skipped.

    Args:
        action: The directive, for warnings.
        paths: The directive's paths, `~` meaning the home dir.

    Yields:
        The matches for each path that wasn't skipped.
    """
    home = str(Path.home())
    for raw in paths:
        path = re.sub(r"^~(?=/|$)", lambda _: home, raw)
        if not os.path.isabs(path) or {".", ".."} & set(path.split("/")):
            log.warning(f"Skipping {action} for {raw}: not an absolute path")
            continue

        matches = [
            Path(m) for p in braces(path) for m in sorted(glob.glob(p, recursive=True))
        ]

        kept: list[Path] = []
        for m in matches:
            if undeletable(m, home):
                log.warning(f"Skipping {action} for undeletable path {m}")

            else:
                kept.append(m)

        yield kept


def _delete(paths: list[str]) -> None:
    """Remove the paths' matches, through sudo for those the user can't.

    Args:
        paths: The `delete` paths.

    Raises:
        CellarError: If one can't be removed, even with sudo.
    """
    denied: list[Path] = []
    for matches in _resolve("delete", paths):
        for path in matches:
            try:
                remove(path)

            except PermissionError:
                denied.append(path)  # brew always deletes with sudo

            except OSError as exc:
                raise CellarError(f"can't delete {path}: {exc}", path=path) from exc

    sudo_each(denied, "/bin/rm", "-r", "-f")


def _pkgutil(patterns: list[str]) -> None:
    """Remove the files of each installed package an ID pattern matches.

    Args:
        patterns: Package ID regexes, as `pkgutil --pkgs` takes them.

    Raises:
        CellarError: If a package can't be read, or its files removed or forgotten.
    """
    for pattern in patterns:
        proc = _run("pkgutil", f"--pkgs={pattern}")
        if proc.returncode and (err := proc.stderr.strip()):  # A bare exit 1: no match
            log.warning(f"Couldn't list packages matching {pattern}: {err}")

        for pkg_id in proc.stdout.split():
            _remove_pkg(pkg_id)


def _remove_pkg(pkg_id: str) -> None:
    """Remove a package's files and the dirs they leave empty.

    Args:
        pkg_id: The installed package's ID.

    Raises:
        CellarError: If the package can't be read, or its files removed or forgotten.
    """
    proc = subprocess.run(
        ["pkgutil", "--export-plist", pkg_id], capture_output=True, check=False
    )
    try:
        info = plistlib.loads(proc.stdout)
        root = Path(info["volume"]) / info["install-location"]
        paths = list(info.get("paths") or {})  # None for a payload-free package

    except (plistlib.InvalidFileException, KeyError, TypeError) as exc:
        raise CellarError(f"can't read package {pkg_id}") from exc

    home = Path.home()
    files: list[Path] = []
    dirs: list[Path] = []
    for rel in paths:
        path = root / rel
        if ".." in rel.split("/") or undeletable(path, home):
            continue

        try:
            mode = path.lstat().st_mode

        except OSError:
            continue  # Gone or unreadable to the user

        if stat.S_ISDIR(mode):
            dirs.append(path)

        elif stat.S_IFMT(mode) in (
            stat.S_IFREG,
            stat.S_IFLNK,
            stat.S_IFCHR,
            stat.S_IFBLK,
        ):
            files.append(path)

    sudo_each(files, "/bin/rm", "-f")

    # Deepest first, so a dir's emptied subdirs are gone before it is tried
    dirs.sort(key=lambda d: len(d.parts), reverse=True)
    if not undeletable(root, home):
        dirs.append(root)

    junk: list[Path] = []
    for d in dirs:
        try:
            with os.scandir(d) as entries:
                junk += [
                    Path(e.path)
                    for e in entries
                    if e.name == ".DS_Store"
                    or (e.is_symlink() and not os.path.exists(e.path))
                ]

        except OSError:
            continue

    sudo_each(junk, "/bin/rm", "-f")
    sudo_each(dirs, "/bin/rmdir", check=False)  # A dir still holding files stays
    run_sudo("/usr/sbin/pkgutil", "--forget", pkg_id)


def _kext(bundle_ids: list[str]) -> None:
    """Unload each kernel extension that's loaded, then remove its bundles.

    Args:
        bundle_ids: The kexts' bundle ids; a path among them is passed on as one.

    Raises:
        CellarError: If a kext can't be listed, unloaded or removed.
    """
    for bundle_id in bundle_ids:
        if len(run_sudo("/usr/sbin/kextstat", "-l", "-b", bundle_id).stdout) > 1:
            run_sudo("/sbin/kextunload", "-b", bundle_id)
            time.sleep(1)

        found = run_sudo("/usr/sbin/kextfind", "-b", bundle_id).stdout
        sudo_each(
            [Path(os.fsdecode(p)) for p in found.splitlines() if p],
            "/bin/rm",
            "-r",
            "-f",
        )


def sudo_each(paths: Sequence[Path], *cmd: str, check: bool = True) -> None:
    """Run `cmd` as root over the paths, fed to xargs so any number fits.

    Args:
        paths: The paths, appended to `cmd` in order.
        *cmd: The command and its options.
        check: Raise if it fails.
    """
    if paths:
        run_sudo(
            "/usr/bin/xargs",
            "-0",
            "--",
            *cmd,
            "--",
            stdin=b"\0".join(map(os.fsencode, paths)),
            check=check,
        )


def _trash(paths: list[str]) -> None:
    """Move the paths' matches to the Trash, warning about any that fail.

    Args:
        paths: The `trash` paths.
    """
    matches = [str(p) for group in _resolve("trash", paths) for p in group]
    if not matches:
        return

    proc = _run("osascript", "-l", "JavaScript", "-e", _TRASH_JS, *matches)
    failed = matches if proc.returncode else proc.stdout.splitlines()
    if failed:
        log.warning(f"Couldn't trash these, please do so manually: {', '.join(failed)}")


def _rmdir(paths: list[str]) -> None:
    """Remove each path's matching dirs where they hold nothing but empty dirs.

    Args:
        paths: The `rmdir` paths.
    """
    for matches in _resolve("rmdir", paths):
        if all(p.is_dir() for p in matches):
            _rmdir_all(matches)


def _rmdir_all(dirs: Iterable[Path]) -> bool:
    """Remove empty dir trees, stopping at the first that isn't.

    A `.DS_Store` doesn't count against a dir being empty.

    Args:
        dirs: The dirs to remove.

    Returns:
        Whether all of them were removed.
    """
    for d in dirs:
        try:
            if d.is_symlink():
                return False

            children = list(d.iterdir())
            if not all(c.is_dir() or c.name == ".DS_Store" for c in children):
                return False

            if (ds_store := d / ".DS_Store") in children:
                ds_store.unlink()
                children.remove(ds_store)

            if not _rmdir_all(children):
                return False

            d.rmdir()

        except OSError:
            return False  # brew retries an unreadable dir with sudo; leaving it is safe

    return True


_RUNNERS = {
    "launchctl": _launchctl,
    "quit": _quit,
    "signal": _signal,
    "kext": _kext,
    "pkgutil": _pkgutil,
    "delete": _delete,
    "trash": _trash,
    "rmdir": _rmdir,
}


def undeletable(path: Path, home: str | Path | None = None) -> bool:
    """Whether brew would refuse to remove this path.

    Checked as given with its parent's symlinks resolved.

    Args:
        path: An absolute path.
        home: The home dir, for callers checking many paths; `Path.home()` if None.

    Returns:
        True for system and home dirs no cask may remove, and anything in a
        protected home container.
    """
    given = os.path.abspath(path)
    parent, name = os.path.split(given)
    home = os.path.abspath(home or Path.home())
    containers = _containers(home)

    for candidate in {given, os.path.join(_realpath(parent), name)}:
        if candidate in _SYSTEM_DIRS or any(
            candidate == c or candidate.startswith(f"{c}/") for c in containers
        ):
            return True

        if os.path.relpath(candidate, home) in _HOME_DIRS:  # Never "../…"
            return True

    return False


@functools.lru_cache(maxsize=1)
def _containers(home: str) -> frozenset[str]:
    """The protected home containers, as given and resolved, for this home.

    Args:
        home: The absolute home dir.

    Returns:
        Each container's path, plus its symlink-resolved path.
    """
    joined = {os.path.join(home, c) for c in _HOME_CONTAINERS}

    return frozenset(joined | {_realpath(c) for c in joined})


@functools.lru_cache(maxsize=4096)
def _realpath(path: str) -> str:
    """`os.path.realpath`, cached: a package's paths share far fewer parents.

    Args:
        path: An absolute path.

    Returns:
        The path with its symlinks resolved.
    """
    return os.path.realpath(path)


# `UNDELETABLE_CONTAINERS` (cask/macos.rb): nothing under them may be removed
_HOME_CONTAINERS = (
    "Library/Application Support/com.apple.TCC",
    "Library/Keychains",
    "Library/Messages",
)


# `SYSTEM_DIRS` and `UNDELETABLE_PATHS` (cask/macos.rb); home dirs are under ~
_SYSTEM_DIRS = frozenset(
    """
/
/Applications
/Applications/Utilities
/Incompatible Software
/Library
/Library/Application Support
/Library/Audio
/Library/Caches
/Library/ColorPickers
/Library/ColorSync
/Library/Components
/Library/Compositions
/Library/Contextual Menu Items
/Library/CoreMediaIO
/Library/Desktop Pictures
/Library/Developer
/Library/Dictionaries
/Library/DirectoryServices
/Library/Documentation
/Library/Extensions
/Library/Filesystems
/Library/Fonts
/Library/Frameworks
/Library/Graphics
/Library/Image Capture
/Library/Input Methods
/Library/Internet Plug-Ins
/Library/Java
/Library/Java/Extensions
/Library/Java/JavaVirtualMachines
/Library/Keyboard Layouts
/Library/Keychains
/Library/LaunchAgents
/Library/LaunchDaemons
/Library/Logs
/Library/Messages
/Library/Modem Scripts
/Library/OpenDirectory
/Library/PDF Services
/Library/Perl
/Library/PreferencePanes
/Library/Preferences
/Library/Printers
/Library/PrivilegedHelperTools
/Library/Python
/Library/QuickLook
/Library/QuickTime
/Library/Receipts
/Library/Ruby
/Library/Sandbox
/Library/Screen Savers
/Library/ScriptingAdditions
/Library/Scripts
/Library/Security
/Library/Speech
/Library/Spelling
/Library/Spotlight
/Library/StartupItems
/Library/SystemProfiler
/Library/Updates
/Library/User Pictures
/Library/Video
/Library/WebServer
/Library/Widgets
/Library/iTunes
/Network
/System
/System/Library
/System/Library/Accessibility
/System/Library/Accounts
/System/Library/Address Book Plug-Ins
/System/Library/Assistant
/System/Library/Automator
/System/Library/BridgeSupport
/System/Library/Caches
/System/Library/ColorPickers
/System/Library/ColorSync
/System/Library/Colors
/System/Library/Components
/System/Library/Compositions
/System/Library/CoreServices
/System/Library/DTDs
/System/Library/DirectoryServices
/System/Library/Displays
/System/Library/Extensions
/System/Library/Filesystems
/System/Library/Filters
/System/Library/Fonts
/System/Library/Frameworks
/System/Library/Graphics
/System/Library/IdentityServices
/System/Library/Image Capture
/System/Library/Input Methods
/System/Library/InternetAccounts
/System/Library/Java
/System/Library/KerberosPlugins
/System/Library/Keyboard Layouts
/System/Library/Keychains
/System/Library/LaunchAgents
/System/Library/LaunchDaemons
/System/Library/LinguisticData
/System/Library/LocationBundles
/System/Library/LoginPlugins
/System/Library/Messages
/System/Library/Metadata
/System/Library/MonitorPanels
/System/Library/OpenDirectory
/System/Library/OpenSSL
/System/Library/Password Server Filters
/System/Library/PerformanceMetrics
/System/Library/Perl
/System/Library/PreferencePanes
/System/Library/Printers
/System/Library/PrivateFrameworks
/System/Library/QuickLook
/System/Library/QuickTime
/System/Library/QuickTimeJava
/System/Library/Recents
/System/Library/SDKSettingsPlist
/System/Library/Sandbox
/System/Library/Screen Savers
/System/Library/ScreenReader
/System/Library/ScriptingAdditions
/System/Library/ScriptingDefinitions
/System/Library/Security
/System/Library/Services
/System/Library/Sounds
/System/Library/Speech
/System/Library/Spelling
/System/Library/Spotlight
/System/Library/StartupItems
/System/Library/SyncServices
/System/Library/SystemConfiguration
/System/Library/SystemProfiler
/System/Library/Tcl
/System/Library/TextEncodings
/System/Library/User Template
/System/Library/UserEventPlugins
/System/Library/Video
/System/Library/WidgetResources
/User Information
/Users
/Volumes
/bin
/boot
/cores
/dev
/etc
/etc/X11
/etc/opt
/etc/sgml
/etc/xml
/home
/libexec
/lost+found
/media
/mnt
/net
/opt
/private
/private/etc
/private/tftpboot
/private/tmp
/private/var
/proc
/root
/sbin
/srv
/tmp
/usr
/usr/X11R6
/usr/bin
/usr/etc
/usr/include
/usr/lib
/usr/libexec
/usr/libexec/cups
/usr/local
/usr/local/Cellar
/usr/local/Frameworks
/usr/local/Library
/usr/local/bin
/usr/local/etc
/usr/local/include
/usr/local/lib
/usr/local/libexec
/usr/local/opt
/usr/local/share
/usr/local/share/man
/usr/local/share/man/man1
/usr/local/share/man/man2
/usr/local/share/man/man3
/usr/local/share/man/man4
/usr/local/share/man/man5
/usr/local/share/man/man6
/usr/local/share/man/man7
/usr/local/share/man/man8
/usr/local/share/man/man9
/usr/local/share/man/mann
/usr/local/var
/usr/local/var/lib
/usr/local/var/lock
/usr/local/var/run
/usr/sbin
/usr/share
/usr/share/man
/usr/share/man/man1
/usr/share/man/man2
/usr/share/man/man3
/usr/share/man/man4
/usr/share/man/man5
/usr/share/man/man6
/usr/share/man/man7
/usr/share/man/man8
/usr/share/man/man9
/usr/share/man/mann
/usr/src
/var
/var/cache
/var/lib
/var/lock
/var/log
/var/mail
/var/run
/var/spool
/var/spool/mail
/var/tmp
""".strip().splitlines()
)

_HOME_DIRS = frozenset(
    """
.
Applications
Applications/.localized
Desktop
Desktop/.localized
Documents
Documents/.localized
Downloads
Downloads/.localized
Mail
Movies
Movies/.localized
Music
Music/.localized
Music/iTunes
Music/iTunes/iTunes Music
Music/iTunes/Album Artwork
News
Pictures
Pictures/.localized
Pictures/Desktops
Pictures/Photo Booth
Pictures/iChat Icons
Pictures/iPhoto Library
Public
Public/.localized
Sites
Sites/.localized
Library
Library/.localized
Library/Accessibility
Library/Accounts
Library/Address Book Plug-Ins
Library/Application Scripts
Library/Application Support
Library/Application Support/Apple
Library/Application Support/com.apple.AssistiveControl
Library/Application Support/com.apple.QuickLook
Library/Application Support/com.apple.TCC
Library/Assistants
Library/Audio
Library/Automator
Library/Autosave Information
Library/Caches
Library/Calendars
Library/ColorPickers
Library/ColorSync
Library/Colors
Library/Components
Library/Compositions
Library/Containers
Library/Contextual Menu Items
Library/Cookies
Library/DTDs
Library/Desktop Pictures
Library/Developer
Library/Dictionaries
Library/DirectoryServices
Library/Displays
Library/Documentation
Library/Extensions
Library/Favorites
Library/FileSync
Library/Filesystems
Library/Filters
Library/FontCollections
Library/Fonts
Library/Frameworks
Library/GameKit
Library/Graphics
Library/Group Containers
Library/Icons
Library/IdentityServices
Library/Image Capture
Library/Images
Library/Input Methods
Library/Internet Plug-Ins
Library/InternetAccounts
Library/iTunes
Library/KeyBindings
Library/Keyboard Layouts
Library/Keychains
Library/LaunchAgents
Library/LaunchDaemons
Library/LocationBundles
Library/LoginPlugins
Library/Logs
Library/Mail
Library/Mail Downloads
Library/Messages
Library/Metadata
Library/Mobile Documents
Library/MonitorPanels
Library/OpenDirectory
Library/PDF Services
Library/PhonePlugins
Library/Phones
Library/PreferencePanes
Library/Preferences
Library/Printers
Library/PrivateFrameworks
Library/PubSub
Library/QuickLook
Library/QuickTime
Library/Receipts
Library/Recent Servers
Library/Recents
Library/Safari
Library/Saved Application State
Library/Screen Savers
Library/ScreenReader
Library/ScriptingAdditions
Library/ScriptingDefinitions
Library/Scripts
Library/Security
Library/Services
Library/Sounds
Library/Speech
Library/Spelling
Library/Spotlight
Library/StartupItems
Library/StickiesDatabase
Library/Sync Services
Library/SyncServices
Library/SyncedPreferences
Library/TextEncodings
Library/User Pictures
Library/Video
Library/Voices
Library/WebKit
Library/WidgetResources
Library/Widgets
Library/Workflows
""".strip().splitlines()
)
