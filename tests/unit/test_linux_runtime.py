"""Unit tests for a Linux prefix's `ld.so` and GCC runtime links."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from brewery.core.errors import CellarError
from brewery.core.host import Platform
from brewery.providers import linux_runtime
from brewery.providers.linux_runtime import set_up_linux_runtime


def _exe(path: Path, body: str = "") -> Path:
    """An executable shell script.

    Args:
        path: Where it goes.
        body: Its body, after the shebang.

    Returns:
        The path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)

    return path


@pytest.fixture
def system_ld_so(tmp_path, monkeypatch) -> Path:
    """A fake Linux host, with a system linker.

    Args:
        tmp_path: The pytest tmp_path fixture.
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        The linker.
    """
    ld_so = _exe(tmp_path / "sys" / "ld-linux.so")
    host = Platform(arch="arm64", os="linux")
    monkeypatch.setattr(linux_runtime, "current_platform", lambda: host)
    monkeypatch.setattr(linux_runtime, "_SYSTEM_LD_SO", {"arm64": ld_so})

    return ld_so


@pytest.fixture
def prefix(tmp_path) -> Path:
    """An empty prefix.

    Args:
        tmp_path: The pytest tmp_path fixture.

    Returns:
        The prefix.
    """
    return tmp_path / "hb"


def _gcc(prefix: Path) -> Path:
    """Install a fake gcc, without `libatomic`.

    Args:
        prefix: The Homebrew prefix.

    Returns:
        Its runtime lib dir.
    """
    libs = prefix / "opt/gcc/lib/gcc/current"
    libs.mkdir(parents=True)
    for name in ("libgcc_s.so.1", "libgomp.so.1", "libstdc++.so.6"):
        (libs / name).touch()

    return libs


def _glibc(prefix: Path, status: int = 0) -> Path:
    """Install a fake glibc, whose `ldconfig` logs each run.

    Args:
        prefix: The Homebrew prefix.
        status: What `ldconfig` exits with.

    Returns:
        The log.
    """
    log = prefix.parent / "log"
    _exe(prefix / "opt/glibc/bin/ld.so")
    _exe(prefix / "opt/glibc/sbin/ldconfig", f"echo run >> {log}; exit {status}")

    return log


def test_without_glibc_links_the_system_linker_and_gcc(prefix, system_ld_so) -> None:
    """Test the links on a plain host, and that a second run leaves them alone."""
    libs = _gcc(prefix)
    set_up_linux_runtime(prefix)

    lib = prefix / "lib"
    links = {p.name: p.readlink() for p in lib.iterdir()}
    names = ("libgcc_s.so.1", "libgomp.so.1", "libstdc++.so.6")
    assert links == {"ld.so": system_ld_so} | {n: libs / n for n in names}
    assert not (prefix / "etc").exists()

    before = {p.name: p.lstat().st_ino for p in lib.iterdir()}
    set_up_linux_runtime(prefix)

    assert {p.name: p.lstat().st_ino for p in lib.iterdir()} == before


def test_glibc_takes_over_from_the_system_linker(prefix, system_ld_so) -> None:
    """Test that a first glibc moves `ld.so` over, and GCC's libs into its config."""
    libs = _gcc(prefix)
    set_up_linux_runtime(prefix)
    log = _glibc(prefix)
    cache = prefix / "etc/ld.so.cache"
    cache.parent.mkdir()
    cache.touch()

    set_up_linux_runtime(prefix)
    set_up_linux_runtime(prefix)

    lib = prefix / "lib"
    assert [p.name for p in lib.iterdir()] == ["ld.so"]
    assert (lib / "ld.so").readlink() == prefix / "opt/glibc/bin/ld.so"
    conf = prefix / "etc/ld.so.conf.d/50-homebrew-preferred-gcc.conf"
    assert conf.read_text().splitlines()[1:] == [str(libs)]
    assert stat.S_IMODE(conf.stat().st_mode) == 0o644
    assert not cache.exists()
    assert log.read_text() == "run\n"  # Not again for an unchanged config


def test_a_failed_ldconfig_is_tried_again(prefix, system_ld_so) -> None:
    """Test that `ldconfig` failing doesn't raise, and the next run repeats it."""
    _gcc(prefix)
    log = _glibc(prefix, status=1)

    set_up_linux_runtime(prefix)
    set_up_linux_runtime(prefix)

    assert log.read_text() == "run\nrun\n"


def test_a_missing_ldconfig_is_tried_again(prefix, system_ld_so) -> None:
    """Test that `ldconfig` not running at all doesn't leave the config behind."""
    _gcc(prefix)
    log = _glibc(prefix)
    ldconfig = prefix / "opt/glibc/sbin/ldconfig"
    ldconfig.chmod(0o644)
    set_up_linux_runtime(prefix)

    ldconfig.chmod(0o755)
    set_up_linux_runtime(prefix)

    assert log.read_text() == "run\n"


def test_no_linker_fails_unless_one_is_linked(prefix, system_ld_so) -> None:
    """Test that a host with no known linker needs a working `lib/ld.so`."""
    other = system_ld_so.rename(system_ld_so.with_name("other"))

    with pytest.raises(CellarError, match="no dynamic linker"):
        set_up_linux_runtime(prefix)

    (prefix / "lib").mkdir(parents=True)
    (prefix / "lib/ld.so").symlink_to(other)
    set_up_linux_runtime(prefix)

    assert (prefix / "lib/ld.so").readlink() == other


def test_does_nothing_on_macos(prefix, monkeypatch) -> None:
    """Test that a macOS prefix is left alone."""
    host = Platform(arch="arm64", os="macos", macos_major=15)
    monkeypatch.setattr(linux_runtime, "current_platform", lambda: host)
    _gcc(prefix)
    set_up_linux_runtime(prefix)

    assert not (prefix / "lib").exists()
