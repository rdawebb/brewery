"""Unit tests for staging and moving cask artifacts."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from _layout import Brew

from brewery.core.errors import CellarError, LinkError
from brewery.providers import caskroom
from brewery.providers.caskroom import _move_out

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin", reason="native casks are macOS-only"
)


def test_move_out_names_a_links_destination(tmp_path) -> None:
    """Test that a symlink in the target's way is reported by what it points at."""
    source = tmp_path / "Foo.app"
    source.mkdir()
    target = tmp_path / "apps" / "Foo.app"
    target.parent.mkdir()
    target.symlink_to("/elsewhere/Foo.app")

    with pytest.raises(LinkError) as err:
        _move_out(source, target)

    assert str(target) in str(err.value)
    assert "/elsewhere/Foo.app" in str(err.value)
    assert source.is_dir()


def test_signer_reads_the_requirement_without_verifying(monkeypatch) -> None:
    """Test that the old app's signer takes one `codesign -d`, not a deep verify too."""
    calls: list[list[str]] = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        out = "Executable=/x\ndesignated => identifier foo and anchor apple generic\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(caskroom.subprocess, "run", run)

    signer = caskroom._signer(Path("/Applications/Foo.app"))

    assert signer == "identifier foo and anchor apple generic"
    assert calls == [["codesign", "-d", "-r-", "--", "/Applications/Foo.app"]]


def test_relocate_moves_through_sudo_into_a_locked_dir(tmp_path, monkeypatch) -> None:
    """Test that a move into a dir the user can't write, like `/Library/Keyboard
    Layouts`, goes through `sudo mv`, and a move into a writable one doesn't."""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(caskroom, "run_sudo", lambda *a, **_: calls.append(a))
    source = tmp_path / "Foo.bundle"
    source.mkdir()
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o555)

    caskroom._relocate(source, locked / "Foo.bundle")
    caskroom._relocate(source, tmp_path / "Bar.bundle")

    assert calls == [("/bin/mv", "--", str(source), str(locked / "Foo.bundle"))]
    assert (tmp_path / "Bar.bundle").is_dir()


def test_relocate_clears_a_failed_sudo_moves_partial_copy(
    tmp_path, monkeypatch
) -> None:
    """Test that a `sudo mv` that fails partway has its partial copy removed."""
    calls: list[tuple[str, ...]] = []
    target = tmp_path / "locked" / "Foo.bundle"

    def fake_sudo(*args: str, **_) -> None:
        calls.append(args)
        if args[0] == "/bin/mv":
            target.mkdir(parents=True)  # The partial copy
            raise caskroom.CellarError("mv failed")

    monkeypatch.setattr(caskroom, "run_sudo", fake_sudo)
    monkeypatch.setattr(caskroom.os, "access", lambda *_: False)

    with pytest.raises(caskroom.CellarError):
        caskroom._relocate(tmp_path / "Foo.bundle", target)

    assert calls[1] == ("/bin/rm", "-rf", "--", str(target))


def test_relocate_refuses_an_existing_target(tmp_path) -> None:
    """Test that a move onto an existing path fails rather than replacing it."""
    (tmp_path / "a").write_text("a")
    (tmp_path / "b").write_text("b")

    with pytest.raises(caskroom.CellarError, match="it exists"):
        caskroom._relocate(tmp_path / "a", tmp_path / "b")

    assert (tmp_path / "b").read_text() == "b"


def test_write_script_writes_an_executable_with_placeholders(tmp_path) -> None:
    """Test that a `generated_script` is written into the version dir, mode 0755,
    with its content's placeholders expanded."""
    env = Brew(tmp_path / "brew").env
    spec = {"content": "#!/bin/sh\nls '$APPDIR'\n"}

    caskroom._write_script(tmp_path, "sub/run.sh", spec, env, {"appdir": Path("/A")})

    script = tmp_path / "sub" / "run.sh"
    assert script.read_text() == "#!/bin/sh\nls '/A'\n"
    assert script.stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize("name", ["/tmp/run.sh", "../run.sh", "out/run.sh"])
def test_write_script_refuses_a_path_outside_the_version_dir(tmp_path, name) -> None:
    """Test that an absolute, `..` or through-a-symlink path raises, writing nothing."""
    staged = tmp_path / "1.0"
    staged.mkdir()
    (staged / "out").symlink_to(tmp_path)
    env = Brew(tmp_path / "brew").env

    with pytest.raises(CellarError, match="outside"):
        caskroom._write_script(
            staged, name, {"content": "x"}, env, {"appdir": tmp_path}
        )

    assert not (tmp_path / "run.sh").exists()
