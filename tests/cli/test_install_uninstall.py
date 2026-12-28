"""Tests the install and uninstall commands end to end through CliRunner."""

from __future__ import annotations

import asyncio
import os
from io import StringIO

import pytest
from rich.console import Console
from rich.status import Status

from brewery.cli import output as output_mod
from brewery.cli.commands import install as install_mod
from brewery.cli.commands import uninstall as uninstall_mod
from brewery.core import sudo as sudo_mod
from brewery.core.errors import (
    EXIT_TRANSIENT_ERROR,
    EXIT_USER_ERROR,
    AlreadyInstalledWarning,
    TransientError,
)
from brewery.core.models import Package, PackageKind


def _pkg(name: str, version: str = "1.0") -> Package:
    """A minimal installed Package for the result renderers.

    Args:
        name: The package name.
        version: The installed version.

    Returns:
        A Package the output helpers can format.
    """
    return Package(name=name, kind=PackageKind.FORMULA, versions=[version])


@pytest.fixture
def installs(monkeypatch):
    """Stub install_packages and record the arguments it was handed.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        A callable taking the (installed, failures) result and caveats to report,
        and returning the list that accumulates one call record per invocation.
    """

    def _arrange(installed=(), failures=(), caveats=(), raises=None):
        calls: list[dict] = []

        async def _install(repo, names, kind, *, progress=None, **kwargs):
            calls.append(
                {
                    "names": names,
                    "kind": kind,
                    "progress": progress,
                    "build": kwargs.get("build"),
                    "hold": kwargs.get("hold"),
                }
            )
            kwargs["caveats"].extend(caveats)  # Kept even by a run that then fails
            if raises is not None:
                raise raises

            return list(installed), list(failures)

        monkeypatch.setattr(install_mod, "install_packages", _install)

        return calls

    return _arrange


@pytest.fixture
def uninstalls(monkeypatch):
    """Stub uninstall_packages and record the arguments it was handed.

    Args:
        monkeypatch: The pytest monkeypatch fixture.

    Returns:
        A callable taking the (removed, failures) result to report, and
        returning the list that accumulates one call record per invocation.
    """

    def _arrange(removed=(), failures=()):
        calls: list[dict] = []

        async def _uninstall(repo, names, kind, *, zap=False, force=False):
            calls.append({"names": names, "kind": kind, "zap": zap, "force": force})

            return list(removed), list(failures)

        monkeypatch.setattr(uninstall_mod, "uninstall_packages", _uninstall)

        return calls

    return _arrange


class TestInstall:
    """Tests the install command's confirmation, reporting, and exit code."""

    def test_a_clean_install_exits_zero_and_lists_what_landed(
        self, run, installs
    ) -> None:
        """Test the happy path: names forwarded, results printed, exit 0."""
        calls = installs(installed=[_pkg("wget", "1.25.0")])

        result = run(["install", "wget", "--yes"])

        assert result.exit_code == 0
        assert calls[0]["names"] == ["wget"]
        assert "Installed 1 package(s)" in result.output
        assert "wget 1.25.0" in result.output

    def test_a_failure_exits_user_error_and_names_the_reason(
        self, run, installs
    ) -> None:
        """Test brew's ofail semantics: report the failure, then exit non-zero."""
        installs(installed=[_pkg("curl")], failures=[("wget", "404 not found")])

        result = run(["install", "wget", "curl", "--yes"])

        assert result.exit_code == EXIT_USER_ERROR
        assert "Failed to install 1 package(s)" in result.output
        assert "wget - 404 not found" in result.output

    def test_caveats_follow_the_summary(self, run, installs) -> None:
        """Test that a step left to the user prints after the summary, as plain text."""
        installs(installed=[_pkg("foo")], caveats=[("foo", "open [/tmp/Foo.app]")])

        result = run(["install", "foo", "--yes"])

        assert result.exit_code == 0
        summary = result.output.index("Installed 1 package(s)")
        assert result.output.index("foo open [/tmp/Foo.app]") > summary

    def test_a_failed_run_still_prints_the_caveats_it_kept(self, run, installs) -> None:
        """Test that a cask installed before a run fails still shows its caveat."""
        installs(raises=RuntimeError("bug"), caveats=[("foo", "open /tmp/Foo.app")])

        result = run(["install", "foo", "--yes"])

        assert result.exit_code != 0
        assert "foo open /tmp/Foo.app" in result.output

    def test_declining_the_prompt_installs_nothing(self, run, installs) -> None:
        """Test that answering no exits 0 without reaching the service."""
        calls = installs()

        result = run(["install", "wget"], input="n\n")

        assert result.exit_code == 0
        assert calls == []
        assert "Cancelled" in result.output

    def test_the_prompt_lists_the_deps_it_would_add_or_upgrade(
        self, run, installs, monkeypatch
    ) -> None:
        """Test that the missing deps an install pulls in are shown before asking."""
        installs(installed=[_pkg("wget")])
        upgrades = [_pkg("openssl@3")]
        upgrades[0].metadata["latest_version"] = "3.6.1"
        monkeypatch.setattr(
            install_mod,
            "install_extras",
            lambda repo, names, kind: (["libidn2"], upgrades, {}),
        )

        result = run(["install", "wget"], input="y\n")

        assert "Would also install 1 package(s)" in result.output
        assert "Would also upgrade 1 package(s)" in result.output
        assert "openssl@3 → 3.6.1" in result.output
        assert result.output.index("libidn2") < result.output.index("Install wget?")

    @pytest.mark.parametrize(("answer", "build"), [("y\n", True), ("n\n", False)])
    def test_source_builds_are_confirmed_once_after_the_install(
        self, run, installs, monkeypatch, answer, build
    ) -> None:
        """Test that the unbottled formulae are listed and asked about; no still installs."""
        calls = installs(installed=[_pkg("wget")])
        monkeypatch.setattr(
            install_mod,
            "install_extras",
            lambda repo, names, kind: (
                ["libidn2"],
                [],
                {"libidn2": [], "wget": ["cmake", "llvm"]},
            ),
        )

        result = run(["install", "wget"], input="y\n" + answer)

        assert "No bottle for 2 package(s)" in result.output
        assert "- libidn2\n" in result.output
        assert "- wget (needs cmake, llvm)\n" in result.output
        assert "Build 2 from source?" in result.output
        assert calls[0]["build"] is build

    def test_nothing_to_build_asks_nothing(self, run, installs, monkeypatch) -> None:
        """Test that an empty preview asks nothing and tells the run so."""
        calls = installs(installed=[_pkg("wget")])
        monkeypatch.setattr(
            install_mod, "install_extras", lambda repo, names, kind: ([], [], {})
        )

        result = run(["install", "wget"], input="y\n")

        assert "from source?" not in result.output
        assert calls[0]["build"] is None

    def test_yes_builds_without_asking_but_holds_pending(
        self, run, installs, monkeypatch
    ) -> None:
        """Test that --yes builds unasked, bar what the bottle repo is about to publish."""
        calls = installs(installed=[_pkg("wget")])
        monkeypatch.setattr(
            install_mod,
            "install_extras",
            lambda *a: (["node"], [], {"node": [], "wget": []}),
        )
        monkeypatch.setattr(
            install_mod, "pending_bottles", lambda b, **k: {"node": "26.15.0"}
        )

        result = run(["install", "--yes", "wget"])

        assert "from source?" not in result.output
        assert "Would also install" not in result.output
        assert calls[0]["build"] is True
        assert calls[0]["hold"] == {"node"}

    @pytest.mark.parametrize(
        ("answer", "hold"), [("y\n", set()), ("n\n", {"node"}), ("\n", {"node"})]
    )
    def test_pending_bottles_get_their_own_prompt(
        self, run, installs, monkeypatch, answer, hold
    ) -> None:
        """Test that a build the repo's bottle would spare is asked about apart."""
        calls = installs(installed=[_pkg("wget")])
        monkeypatch.setattr(
            install_mod,
            "install_extras",
            lambda *a: (["node"], [], {"node": [], "wget": []}),
        )
        monkeypatch.setattr(
            install_mod, "pending_bottles", lambda b, **k: {"node": "26.15.0"}
        )

        result = run(["install", "wget"], input="y\ny\n" + answer)

        assert "Build 1 from source?" in result.output
        assert "node (bottle repo has 26.15.0)" in result.output
        assert "Build 1 anyway?" in result.output
        assert calls[0]["build"] is True
        assert calls[0]["hold"] == hold

    def test_accepting_the_prompt_proceeds(self, run, installs) -> None:
        """Test that answering yes reaches the service."""
        calls = installs(installed=[_pkg("wget")])

        result = run(["install", "wget"], input="y\n")

        assert result.exit_code == 0
        assert calls[0]["names"] == ["wget"]

    def test_the_prompt_defaults_to_proceeding(self, run, installs) -> None:
        """Test that a bare Enter installs, since install is not destructive."""
        calls = installs(installed=[_pkg("wget")])

        result = run(["install", "wget"], input="\n")

        assert result.exit_code == 0
        assert calls[0]["names"] == ["wget"]

    def test_no_flag_leaves_the_kind_to_the_service(self, run, installs) -> None:
        """Test that an unqualified install lets the service pick formula or cask."""
        calls = installs(installed=[_pkg("wget")])

        run(["install", "wget", "--yes"])

        assert calls[0]["kind"] is None

    def test_the_cask_flag_is_forwarded(self, run, installs) -> None:
        """Test that --cask reaches the service as the cask kind."""
        calls = installs(installed=[_pkg("iina")])

        run(["install", "iina", "--cask", "--yes"])

        assert calls[0]["kind"] is PackageKind.CASK

    def test_formula_and_cask_are_mutually_exclusive(self, run, installs) -> None:
        """Test that passing both flags is refused before anything is installed."""
        calls = installs(installed=[_pkg("wget")])

        result = run(["install", "wget", "-f", "-c", "--yes"])

        assert result.exit_code == EXIT_USER_ERROR
        assert "mutually exclusive" in result.output
        assert calls == []

    def test_progress_is_suppressed_when_output_is_captured(
        self, run, installs
    ) -> None:
        """Test that a non-tty run passes no reporter into the pipeline.

        Live-display control codes would corrupt piped output, so `make_reporter`
        returns None and the command has to hand that through rather than
        constructing its own.
        """
        calls = installs(installed=[_pkg("wget")])

        run(["install", "wget", "--yes"])

        assert calls[0]["progress"] is None

    def test_an_already_installed_warning_is_advisory(self, run, installs) -> None:
        """Test that re-installing exits 0 with a warning, not an error.

        `@command_error(warnings=(AlreadyInstalledWarning,))` makes this the one
        exception that prints and succeeds.
        """
        installs(raises=AlreadyInstalledWarning(package="wget"))

        result = run(["install", "wget", "--yes"])

        assert result.exit_code == 0
        assert "already installed" in result.output

    def test_a_raised_error_decides_the_exit_code(self, run, installs) -> None:
        """Test that install maps a raised error to its class's exit code.

        A transient error, as its code is one an unhandled exception can't give.
        """
        installs(raises=TransientError("network"))

        assert run(["install", "wget", "--yes"]).exit_code == EXIT_TRANSIENT_ERROR

    def test_an_interrupt_exits_with_the_shell_convention(self, run, installs) -> None:
        """Test that Ctrl-C exits 130 and says how to resume."""
        installs(raises=KeyboardInterrupt)

        result = run(["install", "wget", "--yes"])

        assert result.exit_code == 130
        assert "Interrupted. Re-run brewery install <name>" in result.output

    def test_the_add_alias_reaches_the_same_command(self, run, installs) -> None:
        """Test that `brewery add` is `brewery install`."""
        calls = installs(installed=[_pkg("wget")])

        run(["add", "wget", "--yes"])

        assert calls[0]["names"] == ["wget"]


class TestUninstall:
    """Tests the uninstall command, whose prompt default is load-bearing."""

    def test_the_prompt_defaults_to_cancelling(self, run, uninstalls) -> None:
        """Test that a bare Enter cancels rather than deleting.

        uninstall is the only caller passing default=False to confirm_or_cancel,
        to prevent accidental uninstalls.
        """
        calls = uninstalls()

        result = run(["uninstall", "wget"], input="\n")

        assert result.exit_code == 0
        assert calls == [], "a bare Enter reached the uninstall service"
        assert "Cancelled" in result.output

    def test_a_closed_stdin_cancels(self, run, uninstalls) -> None:
        """Test that a non-interactive uninstall does not delete anything.

        `confirm_or_cancel`'s EOFError branch is what makes piping into
        `brewery uninstall` safe.
        """
        calls = uninstalls()

        result = run(["uninstall", "wget"], input="")

        assert result.exit_code == 0
        assert calls == []

    def test_an_explicit_yes_proceeds(self, run, uninstalls) -> None:
        """Test that answering yes does reach the service."""
        calls = uninstalls(removed=["wget"])

        result = run(["uninstall", "wget"], input="y\n")

        assert result.exit_code == 0
        assert calls[0]["names"] == ["wget"]
        assert "Uninstalled 1 package(s)" in result.output

    def test_the_yes_flag_skips_the_prompt(self, run, uninstalls) -> None:
        """Test that --yes needs no stdin at all."""
        calls = uninstalls(removed=["wget"])

        result = run(["uninstall", "wget", "--yes"])

        assert result.exit_code == 0
        assert calls[0]["names"] == ["wget"]

    def test_a_failure_exits_user_error(self, run, uninstalls) -> None:
        """Test that a failed removal reports and exits non-zero."""
        uninstalls(removed=[], failures=[("wget", "still linked")])

        result = run(["uninstall", "wget", "--yes"])

        assert result.exit_code == EXIT_USER_ERROR
        assert "wget - still linked" in result.output

    def test_the_kind_is_left_unset_by_default(self, run, uninstalls) -> None:
        """Test that uninstall auto-detects rather than assuming formula."""
        calls = uninstalls(removed=["iina"])

        run(["uninstall", "iina", "--yes"])

        assert (calls[0]["kind"], calls[0]["zap"]) == (None, False)

    @pytest.mark.parametrize("flag", ["zap", "force"])
    def test_flag_reaches_the_service(self, run, uninstalls, flag) -> None:
        """Test that --zap and --force are passed on."""
        calls = uninstalls(removed=["iina"])

        run(["uninstall", "iina", f"--{flag}", "--yes"])

        assert calls[0][flag] is True

    def test_the_spinner_pauses_for_a_sudo_prompt(self, run, monkeypatch) -> None:
        """Test that a sudo prompt mid-uninstall stops the spinner, then restarts it."""
        events: list[str] = []

        class Spinner(Status):
            """A fake spinner that records its stops and starts."""

            def __init__(self) -> None:
                """Skip Status's live display."""

            def stop(self) -> None:
                """Record that the spinner was stopped."""
                events.append("stop")

            def start(self) -> None:
                """Record that the spinner was started."""
                events.append("start")

        def fake_getpass(prompt: str) -> str:
            events.append(prompt)
            return "hunter2"

        async def _uninstall(repo, names, kind, *, zap=False, force=False):
            # As sudo does: run the askpass helper, which asks brewery
            helper = await asyncio.create_subprocess_exec(
                os.environ["SUDO_ASKPASS"],
                "Password:",
                stdout=asyncio.subprocess.DEVNULL,
            )
            assert await asyncio.wait_for(helper.wait(), 10) == 0
            return list(names), []

        monkeypatch.setattr(uninstall_mod, "spinner", lambda message: Spinner())
        monkeypatch.setattr(uninstall_mod, "uninstall_packages", _uninstall)
        monkeypatch.setattr(
            output_mod, "console", Console(file=StringIO(), force_terminal=True)
        )
        monkeypatch.setattr(output_mod.getpass, "getpass", fake_getpass)
        monkeypatch.setattr(
            sudo_mod, "_is_sudo", lambda _pid: True
        )  # Stands in for sudo

        run(["uninstall", "iina", "--yes"])

        assert events == ["start", "stop", "Password:", "start", "stop"]

    @pytest.mark.parametrize("alias", ["rm", "del"])
    def test_the_aliases_reach_the_same_command(self, run, uninstalls, alias) -> None:
        """Test that `brewery rm` and `brewery del` are `brewery uninstall`."""
        calls = uninstalls(removed=["wget"])

        run([alias, "wget", "--yes"])

        assert calls[0]["names"] == ["wget"]
