"""Unit tests for running a formula's `post_install_steps` natively."""

from __future__ import annotations

import stat
import sys

import pytest

from brewery.core.errors import CellarError
from brewery.providers.cask_steps import formula_context, formula_unsupported, run_steps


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
        The context, with the keg created.
    """
    keg = prefix / "Cellar" / name / version
    keg.mkdir(parents=True)

    return formula_context(name, version, keg, prefix, prefix / "Cellar")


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


@pytest.mark.parametrize(
    ("steps", "reason"),
    [
        ([{"type": "compile_gsettings_schemas"}], "step `compile_gsettings_schemas`"),
        (
            [{"type": "mkdir_p", "path": {"path": "x", "base": "staged_path"}}],
            "base `staged_path`",
        ),
        ([{"type": "touch", "path": {"path": "{{token}}"}}], "template `{{token}}`"),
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
