"""Unit tests for running a formula's `post_install_steps` natively."""

from __future__ import annotations

import gzip
import os
import platform
import stat
import sys
from pathlib import Path

import pytest

from brewery.core.errors import CellarError
from brewery.providers.steps import formula as formula_steps
from brewery.providers.steps import (
    formula_context,
    formula_unsupported,
    run_steps,
    unsupported,
)


@pytest.fixture
def prefix(tmp_path):
    """A Homebrew prefix in tmp_path.

    Args:
        tmp_path: The pytest tmp_path fixture.

    Returns:
        The prefix.
    """
    return tmp_path / "hb"


def _ctx(prefix, name: str, version: str):
    """The context of a keg of `name` poured into `prefix`.

    Args:
        prefix: The Homebrew prefix.
        name: The formula name.
        version: Its version.

    Returns:
        The context, with the keg and its throwaway HOME created.
    """
    keg = prefix / "Cellar" / name / version
    keg.mkdir(parents=True)
    home = prefix.parent / "home"
    home.mkdir(exist_ok=True)

    return formula_context(name, version, keg, prefix, prefix / "Cellar", home=home)


def on(value: str) -> dict[str, str]:
    """An `on` guard.

    Args:
        value: What it matches.

    Returns:
        The guard.
    """
    return {"condition": "on", "value": value}


def test_ca_certificates_runs_its_script_with_pkg_paths(prefix) -> None:
    """Test `ca-certificates`: a `libexec` command given `pkgshare` and `pkgetc`."""
    ctx = _ctx(prefix, "ca-certificates", "2025-12-02")
    keg = ctx.roots["prefix"]
    script = keg / "libexec" / "post-install"
    script.parent.mkdir()
    script.write_text('#!/bin/sh\nmkdir -p "$(dirname "$2")" && cp "$1" "$2"\n')
    script.chmod(0o755)
    (keg / "share" / "ca-certificates").mkdir(parents=True)
    (keg / "share" / "ca-certificates" / "cacert.pem").write_text("PEM")
    steps = [
        {
            "command": {"base": "libexec", "path": "post-install"},
            "type": "run",
            "args": ["{{pkgshare}}/cacert.pem", "{{pkgetc}}/cert.pem"],
        }
    ]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    assert (prefix / "etc" / "ca-certificates" / "cert.pem").read_text() == "PEM"


def test_openssl_links_the_shared_cert(prefix) -> None:
    """Test `openssl@3`: a forced `symlink` between `etc` and `pkgetc` tokens."""
    ctx = _ctx(prefix, "openssl@3", "3.6.0")
    (prefix / "etc" / "openssl@3").mkdir(parents=True)
    (prefix / "etc" / "openssl@3" / "cert.pem").write_text("old")
    steps = [
        {
            "source": {"path": "{{etc}}/ca-certificates/cert.pem"},
            "target": {"path": "{{pkgetc}}/cert.pem"},
            "force": True,
            "type": "symlink",
        }
    ]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    link = prefix / "etc" / "openssl@3" / "cert.pem"
    assert link.readlink() == prefix / "etc" / "ca-certificates" / "cert.pem"


def test_python_sets_permissions_on_this_os_only(prefix) -> None:
    """Test `python@3.14`: `frameworks` and `version.major_minor`, under `on` guards.

    Each OS's step makes its own scripts writable and leaves the other's alone.
    """
    ctx = _ctx(prefix, "python@3.14", "3.14.2")
    keg = ctx.roots["prefix"]
    mac = keg / "Frameworks/Python.framework/Versions/3.14/lib/python3.14"
    linux = keg / "lib/python3.14"
    for root in (mac, linux):
        script = root / "venv" / "scripts" / "posix" / "activate"
        script.parent.mkdir(parents=True)
        script.write_text("")
        script.chmod(0o444)

    steps = [
        {
            "paths": [
                {
                    "base": "frameworks",
                    "path": "Python.framework/Versions/{{version.major_minor}}/lib/"
                    "python{{version.major_minor}}/venv/scripts/**/*",
                }
            ],
            "permissions": "u+w",
            "non_recursive": True,
            "guards": [{"condition": "on", "value": "macos", "id": "1"}],
            "type": "set_permissions",
        },
        {
            "paths": [
                {
                    "base": "lib",
                    "path": "python{{version.major_minor}}/venv/scripts/**/*",
                }
            ],
            "permissions": "u+w",
            "non_recursive": True,
            "guards": [{"condition": "on", "value": "linux", "id": "2"}],
            "type": "set_permissions",
        },
    ]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    def writable(root) -> bool:
        mode = (root / "venv" / "scripts" / "posix" / "activate").stat().st_mode
        return bool(mode & stat.S_IWUSR)

    on_mac = sys.platform == "darwin"
    assert (writable(mac), writable(linux)) == (on_mac, not on_mac)


def test_run_takes_chdir_stdin_and_stdout(prefix) -> None:
    """Test `run`'s formula keys: it runs in `chdir`, reads `stdin_path` and
    writes its output to `stdout_path`, as `janet`, `cracklib` and `gtk+3` use."""
    ctx = _ctx(prefix, "foo", "1.0")
    (ctx.roots["libexec"] / "work").mkdir(parents=True)
    (prefix / "var" / "foo").mkdir(parents=True)
    (prefix / "var" / "foo" / "words").write_bytes(b"\xffhello\n")  # Not UTF-8
    steps = [
        {
            "command": {"path": "/bin/sh"},
            "args": ["-c", 'basename "$PWD"; cat'],
            "chdir": {"path": "{{libexec}}/work"},
            "stdin_path": {"path": "{{var}}/foo/words"},
            "stdout_path": {"path": "{{HOMEBREW_PREFIX}}/lib/foo/out"},
            "type": "run",
        }
    ]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    assert (prefix / "lib" / "foo" / "out").read_bytes() == b"work\n\xffhello\n"


def test_warn_is_kept_for_the_caller(prefix) -> None:
    """Test that a `warn` step's message is kept, with its tokens filled in."""
    ctx = _ctx(prefix, "foo", "1.0")
    run_steps([{"type": "warn", "message": "{{formula_name}} needs a look"}], ctx)

    assert ctx.notes == ["foo needs a look"]


def test_run_gets_a_throwaway_home_without_secrets(prefix, monkeypatch) -> None:
    """Test that a hook's command runs in its own HOME, and without brew's secrets."""
    monkeypatch.setenv("HOMEBREW_GITHUB_API_TOKEN", "secret")
    monkeypatch.setenv("HOMEBREW_NO_ANALYTICS", "1")
    ctx = _ctx(prefix, "foo", "1.0")
    steps = [
        {
            "command": {"path": "/bin/sh"},
            "args": ["-c", 'echo "$HOME"; pwd; env'],
            "stdout_path": {"path": "{{var}}/out"},
            "type": "run",
        }
    ]
    run_steps(steps, ctx)

    home, cwd, *env = (prefix / "var" / "out").read_text().splitlines()
    assert Path(home) == Path(cwd).resolve() == (prefix.parent / "home").resolve()
    assert "HOMEBREW_NO_ANALYTICS=1" in env
    assert not [v for v in env if "secret" in v]


def test_postgresql_links_its_dirs_and_suffixed_bins(prefix) -> None:
    """Test `postgresql@17`: `link_dir` and a suffixed `link_children` into the prefix."""
    ctx = _ctx(prefix, "postgresql@17", "17.6")
    keg = ctx.roots["prefix"]
    for rel in ("bin/psql", "include/postgresql/server/pg.h", "lib/postgresql/x.so"):
        (keg / rel).parent.mkdir(parents=True, exist_ok=True)
        (keg / rel).write_text(rel)
    (keg / "lib/postgresql/.DS_Store").write_text("")
    (keg / "lib/postgresql/y.so").symlink_to("x.so")
    stale = prefix / "include" / "postgresql@17" / "server"
    stale.parent.mkdir(parents=True)
    stale.symlink_to("/nowhere")  # Replaced by a real dir
    steps = [
        {
            "source": {"base": "prefix", "path": f"{sub}/postgresql"},
            "target": {
                "base": "homebrew_prefix",
                "path": f"{sub}/{{{{formula_name}}}}",
            },
            "type": "link_dir",
        }
        for sub in ("include", "lib")
    ] + [
        {
            "source": {"base": "prefix", "path": "bin"},
            "target": {"base": "homebrew_prefix", "path": "bin"},
            "suffix": "-{{version.major}}",
            "type": "link_children",
        }
    ]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    header = prefix / "include" / "postgresql@17" / "server" / "pg.h"
    assert header.read_text() == "include/postgresql/server/pg.h"
    assert not header.parent.is_symlink()
    assert header.readlink().parts[:3] == ("..", "..", "..")  # Relative
    lib = prefix / "lib" / "postgresql@17"
    assert sorted(p.name for p in lib.iterdir()) == ["x.so", "y.so"]
    # A link in the keg is linked to, not followed
    assert (
        lib / (lib / "y.so").readlink()
        == lib / "../../Cellar/postgresql@17/17.6/lib/postgresql/y.so"
    )
    assert (prefix / "bin" / "psql-17").read_text() == "bin/psql"


def test_bazel_unpacks_its_gzipped_executable(prefix) -> None:
    """Test `bazel`: the gzipped binary is unpacked executable and the archive removed.

    Run again, with the archive gone, it does nothing.
    """
    ctx = _ctx(prefix, "bazel", "8.4.2")
    gz = ctx.roots["libexec"] / "bin" / "bazel-real.gz"
    gz.parent.mkdir(parents=True)
    gz.write_bytes(gzip.compress(b"#!/bin/sh\n"))
    steps = [
        {
            "source": {"base": "libexec", "path": "bin/bazel-real.gz"},
            "target": {"base": "libexec", "path": "bin/bazel-real"},
            "type": "install_gzipped_executable",
        }
    ]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)
    run_steps(steps, ctx)

    real = gz.with_name("bazel-real")
    assert real.read_bytes() == b"#!/bin/sh\n"
    assert real.stat().st_mode & 0o777 == 0o755
    assert sorted(p.name for p in gz.parent.iterdir()) == ["bazel-real"]


def test_a_truncated_gzip_fails_the_step(prefix) -> None:
    """Test that a truncated archive fails the step, leaving the source in place."""
    ctx = _ctx(prefix, "bazel", "8.4.2")
    gz = ctx.roots["prefix"] / "x.gz"
    gz.write_bytes(gzip.compress(b"x" * 1000)[:-12])
    step = {
        "source": {"base": "prefix", "path": "x.gz"},
        "target": {"base": "prefix", "path": "bin/x"},
        "type": "install_gzipped_executable",
    }

    with pytest.raises(CellarError):
        run_steps([step], ctx)

    assert sorted(p.name for p in gz.parent.iterdir()) == ["bin", "x.gz"]


def test_ruby_changes_its_dylib_id(prefix, monkeypatch) -> None:
    """Test `ruby`: the resolved dylib gets its new id, then is re-signed."""
    calls: list = []
    monkeypatch.setattr(
        formula_steps, "_run_install_name_tool", lambda p, a: calls.append(("id", p, a))
    )
    monkeypatch.setattr(
        formula_steps, "_codesign", lambda ps: calls.append(("sign", ps))
    )
    ctx = _ctx(prefix, "ruby", "3.4.7")
    lib = ctx.roots["lib"]
    lib.mkdir()
    (lib / "libruby.3.4.dylib").write_text("")
    (lib / "libruby.dylib").symlink_to("libruby.3.4.dylib")
    steps = [
        {
            "source": {"base": "prefix", "path": "lib/libruby.dylib"},
            "id": "{{HOMEBREW_PREFIX}}/opt/ruby@{{version.major_minor}}/lib/"
            "libruby.{{version.major_minor}}.dylib",
            "resolve_source": True,
            "type": "change_dylib_id",
        }
    ]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    real = (lib / "libruby.3.4.dylib").resolve()
    new_id = f"{prefix}/opt/ruby@3.4/lib/libruby.3.4.dylib"
    assert calls == [("id", real, ["-id", new_id]), ("sign", [real])]


def _tool(path: Path, log: Path) -> None:
    """A fake tool at `path` that appends its name and args to `log`.

    Args:
        path: Where the tool goes.
        log: The file it appends to.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\necho "${{0##*/}} $*" >> {log}\n')
    path.chmod(0o755)


@pytest.mark.parametrize(
    ("kind", "formula", "tool", "args"),
    [
        ("compile_gsettings_schemas", "glib", "glib-compile-schemas", ""),
        ("gtk_update_icon_cache", "gtk4", "gtk4-update-icon-cache", "-q -t -f "),
        ("update_mime_database", "shared-mime-info", "update-mime-database", ""),
        (
            "update_desktop_database",
            "desktop-file-utils",
            "update-desktop-database",
            "",
        ),
    ],
)
def test_rebuild_actions_run_the_owning_formulas_tool(
    prefix, kind, formula, tool, args
) -> None:
    """Test that a rebuild action runs its formula's opt tool on the prefix path."""
    log = prefix.parent / "log"
    _tool(prefix / "opt" / formula / "bin" / tool, log)
    ctx = _ctx(prefix, "baobab", "49.0")
    steps = [{"type": kind, "path": {"base": "homebrew_prefix", "path": "share/x"}}]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    assert log.read_text() == f"{tool} {args}{prefix}/share/x\n"


def test_icon_cache_falls_back_to_gtk3(prefix) -> None:
    """Test that the icon cache uses gtk+3's tool when gtk4 isn't installed."""
    log = prefix.parent / "log"
    _tool(prefix / "opt" / "gtk+3" / "bin" / "gtk3-update-icon-cache", log)
    ctx = _ctx(prefix, "aravis", "0.8")
    path = {"base": "homebrew_prefix", "path": "share/icons/hicolor"}

    run_steps([{"type": "gtk_update_icon_cache", "path": path}], ctx)

    want = f"gtk3-update-icon-cache -q -t -f {prefix}/share/icons/hicolor\n"
    assert log.read_text() == want


def test_gdk_pixbuf_updates_its_loader_cache(prefix) -> None:
    """Test that `gdk_pixbuf_query_loaders` takes no path."""
    log = prefix.parent / "log"
    _tool(prefix / "opt" / "gdk-pixbuf" / "bin" / "gdk-pixbuf-query-loaders", log)
    ctx = _ctx(prefix, "gdk-pixbuf", "2.42")
    steps = [{"type": "gdk_pixbuf_query_loaders"}]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    assert log.read_text() == "gdk-pixbuf-query-loaders --update-cache\n"


def test_a_missing_tool_fails_the_step(prefix) -> None:
    """Test that a rebuild action without its tool installed fails, for a note."""
    ctx = _ctx(prefix, "baobab", "49.0")
    path = {"base": "homebrew_prefix", "path": "share/glib-2.0/schemas"}

    with pytest.raises(CellarError, match="glib-compile-schemas"):
        run_steps([{"type": "compile_gsettings_schemas", "path": path}], ctx)


@pytest.mark.parametrize(
    ("name", "using", "tool", "args"),
    [
        (
            "postgresql@17",
            "postgresql_initdb",
            "initdb",
            "--locale=en_US.UTF-8 -E UTF-8 {d}",
        ),
        (
            "mysql",
            "mysql_initialize",
            "mysqld",
            "--initialize-insecure --user={u} --basedir={k} --datadir={d} --tmpdir=/tmp",
        ),
        (
            "mariadb",
            "mariadb_install_db",
            "mysql_install_db",
            "--verbose --user={u} --basedir={k} --datadir={d} --tmpdir=/tmp",
        ),
    ],
)
def test_init_data_dir_runs_its_initialiser_once(
    prefix, monkeypatch, name, using, tool, args
) -> None:
    """Test that the data dir is made and initialised, and skipped once it has been."""
    monkeypatch.delenv("HOMEBREW_GITHUB_ACTIONS", raising=False)
    log = prefix.parent / "log"
    ctx = _ctx(prefix, name, "1.0")
    keg = ctx.roots["prefix"]
    _tool(keg / "bin" / tool, log)
    step = {
        "type": "init_data_dir",
        "path": {"base": "var", "path": name},
        "using": using,
    }

    assert formula_unsupported([step], ctx) == ""
    run_steps([step], ctx)

    data = prefix / "var" / name
    want = args.format(d=data, u=ctx.values["user"], k=keg)
    assert data.is_dir()
    assert log.read_text() == f"{tool} {want}\n"

    marker = data / formula_steps._DATA_MARKERS[using]
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    run_steps([step], ctx)

    assert log.read_text().count("\n") == 1


def test_init_data_dir_skips_on_github_actions(prefix, monkeypatch) -> None:
    """Test that brew's CI switch skips initialising, after making the dir."""
    monkeypatch.setenv("HOMEBREW_GITHUB_ACTIONS", "1")
    ctx = _ctx(prefix, "mysql", "9.0")
    step = {
        "type": "init_data_dir",
        "path": {"base": "var", "path": "mysql"},
        "using": "mysql_initialize",
    }

    run_steps([step], ctx)  # No mysqld: running it would fail

    assert (prefix / "var" / "mysql").is_dir()


def _script(path: Path, body: str) -> None:
    """An executable shell script.

    Args:
        path: Where it goes.
        body: Its body, after the shebang.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_gcc_runtime_is_a_no_op_on_macos(prefix) -> None:
    """Test that GCC's runtime set-up does nothing on macOS."""
    ctx = _ctx(prefix, "gcc", "16.2.0")
    steps = [{"type": "configure_gcc_runtime"}]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    assert not (prefix / "lib").exists()


@pytest.mark.parametrize(
    ("name", "version", "brewed"),
    [("gcc", "16.2.0", False), ("gcc@15", "15.3.0", True), ("gcc@9", "9.5.0", False)],
)
def test_gcc_specs_point_at_the_prefix(
    prefix, monkeypatch, name, version, brewed
) -> None:
    """Test the Linux specs file and startup links, with and without brewed glibc.

    Args:
        prefix: The Homebrew prefix.
        monkeypatch: The pytest monkeypatch fixture.
        name: The formula.
        version: Its version.
        brewed: Whether glibc is installed.
    """
    monkeypatch.setattr(sys, "platform", "linux")
    ctx = _ctx(prefix, name, version)
    major = version.split(".")[0]
    libgcc = ctx.roots["lib"] / "gcc"
    libgcc.mkdir(parents=True)
    glibc = prefix / "opt" / "glibc"
    crt = glibc / "lib" if brewed else prefix.parent / "sys"
    crt.mkdir(parents=True)
    (crt / "crti.o").touch()
    (crt / "libc.so").touch()
    gcc = ctx.roots["bin"] / f"gcc-{major}"
    default = "*link_command:\nld %o %D\n\n"

    def run_tool(exe, args, _ctx) -> str:
        flag = args[0]
        if flag == "-print-file-name=crti.o":
            assert exe == Path("/usr/bin/cc")
            return f"{crt}/crti.o\n"

        assert exe == gcc
        if flag == "-dumpspecs":
            assert not (libgcc / "specs").exists()  # GCC would read it back
            return default

        return {
            "-print-libgcc-file-name": f"{libgcc}/libgcc.a\n",
            "-print-multiarch": "x86_64-linux-gnu\n",
        }[flag]

    monkeypatch.setattr(formula_steps, "_run_tool", run_tool)
    steps = [{"type": "configure_gcc_runtime"}]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)
    first = (libgcc / "specs").read_text()
    run_steps(steps, ctx)

    lib = f"{prefix}/lib"
    libdir = f"{lib}/gcc/{'current' if name == 'gcc' else major}"
    after = (
        f"-idirafter {glibc}/include"
        if brewed
        else "-idirafter /usr/include/x86_64-linux-gnu -idirafter /usr/include"
    )
    link = f"-nostdlib -L{libgcc} -L{glibc}/lib" if brewed else "+"
    new = int(major) >= 11
    want = (
        f"*link_command:\nld %o {'%(homebrew_rpath) ' if new else ''}%D\n\n"
        f"*cpp_unique_options:\n+ -isysroot {prefix}/nonexistent"
        f" -idirafter {prefix}/include {after}\n\n"
        f"*link_libgcc:\n{link} -L{libdir} -L{lib}\n\n"
        f"*link:\n+ --dynamic-linker {lib}/ld.so -rpath {libdir}"
        + (f"\n\n*homebrew_rpath:\n-rpath {lib}\n\n" if new else f" -rpath {lib}\n\n")
    )
    assert first == (libgcc / "specs").read_text() == want
    assert (libgcc / "specs.orig").read_text() == default
    assert (libgcc / "crti.o").readlink() == crt / "crti.o"
    assert not (libgcc / "libc.so").exists()


@pytest.mark.parametrize(
    ("name", "c_locale"),
    [("glibc", ["-i C -f UTF-8 C.UTF-8"]), ("glibc@2.17", [])],
)
def test_glibc_builds_the_users_locales(prefix, monkeypatch, name, c_locale) -> None:
    """Test that glibc builds the environment's locales, and links the timezone data.

    Args:
        prefix: The Homebrew prefix.
        monkeypatch: The pytest monkeypatch fixture.
        name: The formula.
        c_locale: The `localedef` call for `C.UTF-8`, which only a new glibc has.
    """
    for key in [k for k in os.environ if k == "LANG" or k.startswith("LC_")]:
        monkeypatch.delenv(key)

    for key, value in {
        "LANG": "de_DE.utf8",
        "LC_TIME": "en_GB",
        "LC_CTYPE": "C.UTF-8",
        "LC_NUMERIC": "C",
        "LC_MONETARY": "de_DE.UTF-8@euro",
        "LC_PAPER": "bad_XX.UTF-8",
    }.items():
        monkeypatch.setenv(key, value)

    ctx = _ctx(prefix, name, "2.39")
    calls = []

    def run_tool(exe, args, _ctx) -> str:
        assert exe == ctx.roots["bin"] / "localedef"
        calls.append(" ".join(args))
        if "bad_XX" in args:
            raise CellarError("localedef failed")

        return ""

    monkeypatch.setattr(formula_steps, "_run_tool", run_tool)
    steps = [{"type": "configure_glibc_runtime"}]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)
    run_steps(steps, ctx)  # The timezone links are there already

    assert calls == 2 * [
        *c_locale,
        "-i bad_XX -f UTF-8 bad_XX.UTF-8",  # Fails, and the rest are still built
        "-i de_DE@euro -f UTF-8 de_DE.UTF-8@euro",
        "-i de_DE -f UTF-8 de_DE.utf8",
        "-i en_GB en_GB",
        "-i en_US -f UTF-8 en_US.UTF-8",
    ]
    assert (ctx.roots["lib"] / "locale").is_dir()
    for link, source in (
        (prefix / "etc" / "localtime", Path("/etc/localtime")),
        (ctx.roots["share"] / "zoneinfo", Path("/usr/share/zoneinfo")),
    ):
        assert link.is_symlink() == source.exists()
        if source.exists():
            assert link.readlink() == source


def test_glibc_fails_without_the_default_locale(prefix, monkeypatch) -> None:
    """Test that failing to build `en_US.UTF-8` fails the step."""
    for key in [k for k in os.environ if k == "LANG" or k.startswith("LC_")]:
        monkeypatch.delenv(key)

    ctx = _ctx(prefix, "glibc", "2.39")
    _script(ctx.roots["bin"] / "localedef", "exit 1")

    with pytest.raises(CellarError, match="localedef failed"):
        run_steps([{"type": "configure_glibc_runtime"}], ctx)


def test_clang_points_at_the_clt_sdk(prefix) -> None:
    """Test that llvm's clang config names the CLT SDK for each arch and system."""
    ctx = _ctx(prefix, "llvm@21", "21.1.8")
    steps = [{"type": "configure_clang_system"}]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    config = prefix / "etc" / "clang"
    if sys.platform != "darwin":
        assert not config.exists()
        return

    macos = platform.mac_ver()[0].split(".")[0]
    kernel = os.uname().release.split(".")[0]
    want = f"-isysroot /Library/Developer/CommandLineTools/SDKs/MacOSX{macos}.sdk\n"
    names = {
        f"{a}-apple-{s}.cfg"
        for a in ("arm64", "x86_64", "aarch64")
        for s in (f"darwin{kernel}", f"macosx{macos}")
    }
    assert {p.name for p in config.iterdir()} == names
    assert {p.read_text() for p in config.iterdir()} == {want}


def test_php_sets_up_pear_and_pecl(prefix, monkeypatch) -> None:
    """Test that `configure_php` links PECL, copies and configures PEAR, and OPcache."""
    ctx = _ctx(prefix, "php@8.4", "8.4.29")
    keg = ctx.roots["prefix"]
    calls = []

    def run_tool(exe, args, _ctx) -> str:
        if exe == keg / "bin" / "php-config":
            assert args == ["--extension-dir"]
            return "/x/lib/php/20240924\n"

        assert exe == keg / "bin" / "pear"
        calls.append(" ".join(map(str, args)))
        return ""

    monkeypatch.setattr(formula_steps, "_run_tool", run_tool)
    pear = keg / "share" / "php@8.4" / "pear"
    (pear / ".channels").mkdir(parents=True)
    (pear / ".channels" / "pecl.php.net.reg").write_text("c")
    (pear / ".lock").write_text("")
    (pear / ".lock").chmod(0o600)
    opt = prefix / "opt" / "php@8.4"
    opt.parent.mkdir(parents=True)
    opt.symlink_to(keg)
    (keg / "lib/php/20240924").mkdir(parents=True)
    (keg / "lib/php/20240924/opcache.so").touch()
    steps = [{"type": "configure_php"}]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    shared = prefix / "share" / "pear@8.4"
    assert (keg / "pecl").readlink() == prefix / "lib/php/pecl"
    assert (prefix / "lib/php/pecl/20240924").is_dir()
    assert (shared / ".channels" / "pecl.php.net.reg").read_text() == "c"
    assert stat.S_IMODE((pear / ".lock").stat().st_mode) == 0o644
    assert (shared / "doc").is_dir()
    assert not (prefix / "share/man").exists()  # `man_dir` isn't made
    assert calls[0] == f"config-set php_ini {prefix}/etc/php/8.4/php.ini system"
    assert f"config-set php_bin {opt}/bin/php system" in calls
    assert calls[-1] == "update-channels"
    ini = prefix / "etc/php/8.4/conf.d/ext-opcache.ini"
    line = f'zend_extension="{opt}/lib/php/20240924/opcache.so"'
    assert ini.read_text() == f"[opcache]\n{line}\n"

    ini.write_text('[opcache]\nzend_extension="/old/opcache.so"\nopcache.jit=1\n')
    run_steps(steps, ctx)

    assert ini.read_text() == f"[opcache]\n{line}\nopcache.jit=1\n"


def test_cpython_shares_site_packages_and_installs_pip(prefix) -> None:
    """Test that `bootstrap_cpython` links site-packages and installs pip's wheels."""
    log = prefix.parent / "log"
    ctx = _ctx(prefix, "python@3.11", "3.11.18")
    keg = ctx.roots["prefix"]
    lib = (
        keg / "Frameworks/Python.framework/Versions/3.11/lib/python3.11"
        if sys.platform == "darwin"
        else keg / "lib/python3.11"
    )
    (lib / "site-packages").mkdir(parents=True)
    bundled = lib / "ensurepip/_bundled"
    bundled.mkdir(parents=True)
    (bundled / "setuptools-65.5.0-py3-none-any.whl").touch()
    (bundled / "pip-24.0-py3-none-any.whl").touch()
    (keg / "libexec").mkdir()
    (keg / "libexec/wheel-0.45.1-py3-none-any.whl").touch()
    venv = lib / "venv/scripts/common/activate"
    venv.parent.mkdir(parents=True)
    venv.write_text("")
    venv.chmod(0o444)
    site = prefix / "lib/python3.11/site-packages"
    (site / "pip-23.0.dist-info").mkdir(parents=True)
    (site / "keep.py").touch()
    pip_bins = "pip pip3 pip3.11 wheel"
    _script(
        keg / "bin/python3.11",
        f'echo "$*" >> {log}\n'
        f'[ "$2" = pip ] && mkdir -p {site}/bin && (cd {site}/bin && touch {pip_bins})\n'
        "true",
    )
    steps = [{"type": "bootstrap_cpython"}]

    assert formula_unsupported(steps, ctx) == ""
    run_steps(steps, ctx)

    assert (lib / "site-packages").resolve() == site.resolve()
    assert not (lib / "site-packages").readlink().is_absolute()
    assert sorted(p.name for p in site.iterdir()) == ["keep.py"]
    calls = log.read_text().splitlines()
    assert calls[0] == "-Im ensurepip"
    assert calls[1].endswith(
        f"--target={site} {bundled}/setuptools-65.5.0-py3-none-any.whl"
        f" {bundled}/pip-24.0-py3-none-any.whl {keg}/libexec/wheel-0.45.1-py3-none-any.whl"
    )
    bins = sorted(p.name for p in (keg / "bin").iterdir())
    assert bins == ["pip3.11", "python3.11", "wheel3.11"]
    assert (keg / "libexec/bin/pip").readlink() == Path("../../bin/pip3.11")
    assert (keg / "libexec/bin/wheel3").readlink() == Path("../../bin/wheel3.11")
    assert (prefix / "bin/pip3.11").resolve() == (keg / "bin/pip3.11").resolve()
    assert venv.stat().st_mode & stat.S_IWUSR


def test_written_files_get_a_readable_mode(prefix) -> None:
    """Test that a written file gets the umask's mode, or keeps the one it had."""
    ctx = _ctx(prefix, "foo", "1.0")
    old = prefix / "etc" / "old"
    old.parent.mkdir()
    old.write_text("old")
    old.chmod(0o640)
    umask = os.umask(0o022)
    try:
        run_steps(
            [
                {
                    "type": "write",
                    "path": {"base": "etc", "path": name},
                    "content": "new",
                    "overwrite": True,
                }
                for name in ("old", "new")
            ],
            ctx,
        )

    finally:
        os.umask(umask)

    assert old.read_text() == "new"
    assert stat.S_IMODE(old.stat().st_mode) == 0o640
    assert stat.S_IMODE((prefix / "etc" / "new").stat().st_mode) == 0o644
    assert sorted(p.name for p in old.parent.iterdir()) == ["new", "old"]


@pytest.mark.parametrize("kind", ["link_dir", "configure_php", "bootstrap_cpython"])
def test_a_cask_does_not_take_a_formula_only_step(kind) -> None:
    """Test that a cask using a formula's step type goes to brew.

    Args:
        kind: The step type.
    """
    artifacts = [{"postflight_steps": [{"steps": [{"type": kind}]}]}]

    assert unsupported(artifacts) == f"`postflight_steps` step `{kind}`"


@pytest.mark.parametrize(
    ("steps", "reason"),
    [
        ([{"type": "bootstrap_pypy"}], "step `bootstrap_pypy`"),
        (
            [{"type": "mkdir_p", "path": {"path": "x", "base": "staged_path"}}],
            "base `staged_path`",
        ),
        ([{"type": "touch", "path": {"path": "{{token}}"}}], "template `{{token}}`"),
        (
            [{"type": "init_data_dir", "path": {"path": "x"}, "using": "redis"}],
            "data dir initialiser `redis`",
        ),
        (
            [{"type": "run", "command": {"path": "x"}, "sudo": True}],
            "`run` step's `sudo`",
        ),
        (
            [{"type": "touch", "path": {"path": "x"}, "guards": [on("sonoma")]}],
            "`on` guard `sonoma`",
        ),
        ({"type": "touch"}, "unrecognised `post_install_steps`"),
    ],
)
def test_anything_unknown_goes_to_brew(prefix, steps, reason) -> None:
    """Test that an unknown type, base, token, sudo, or shape is gated to brew."""
    assert formula_unsupported(steps, _ctx(prefix, "foo", "1.0")) == reason


def test_a_failing_step_raises(prefix) -> None:
    """Test that a step that fails raises, for the caller to note."""
    ctx = _ctx(prefix, "foo", "1.0")
    step = {
        "type": "inreplace",
        "path": {"path": "{{prefix}}/no"},
        "before": "a",
        "after": "b",
    }

    with pytest.raises(CellarError):
        run_steps([step], ctx)
