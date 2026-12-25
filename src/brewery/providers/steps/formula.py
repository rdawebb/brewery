"""The steps only a formula's `post_install_steps` can use."""

# This file contains code derived from Homebrew (https://github.com/Homebrew/brew)
# Copyright (c) 2009-present, Homebrew contributors
# Licensed under BSD 2-Clause License (see LICENSE-HOMEBREW)
#
# Portions of this module reimplement Homebrew's install steps.

from __future__ import annotations

import glob
import gzip
import os
import platform
import re
import shutil
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from brewery.core.errors import CellarError
from brewery.core.host import current_platform
from brewery.core.logging import BreweryLogger, get_logger
from brewery.providers.cask_directives import run_script
from brewery.providers.linker import make_relative_symlink
from brewery.providers.relocator.macho import _run_install_name_tool
from brewery.providers.relocator.tools import _codesign

from .context import Context, _expand, _path
from .files import _atomic_write

log: BreweryLogger = get_logger(name=__name__)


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
