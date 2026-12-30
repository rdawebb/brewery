"""Unit tests for the derived brew-passthrough command set."""

from __future__ import annotations

import pytest
import typer
from typer.core import TyperGroup
from typer_extensions import ExtendedTyper

from brewery.cli.main import KNOWN_COMMANDS, _derive_known_commands, app

# Every command and sub-app brewery owns, with its aliases
# Kept explicit so a dropped/renamed command or alias is caught as a regression
EXPECTED_ALIASES = {
    "list": ("ls", "l"),
    "info": ("i", "in"),
    "search": ("s", "find"),
    "install": ("add",),
    "uninstall": ("rm", "del"),
    "outdated": ("o", "out"),
    "upgrade": ("u", "up"),
    "cleanup": ("c", "clean"),
    "pin": ("p",),
    "unpin": ("unp",),
    "link": ("ln",),
    "unlink": ("ul",),
    "daemon": ("d",),
    "config": ("cfg",),
}

# Same for the sub-apps' commands, which aren't top-level tokens
EXPECTED_SUB_ALIASES = {
    "daemon start": ("a", "add"),
    "daemon stop": ("d", "rm"),
    "daemon restart": ("r",),
    "daemon status": ("st", "stat"),
    "config show": ("s",),
    "config path": ("p",),
}


class TestKnownCommands:
    """Tests for the KNOWN_COMMANDS derivation."""

    def test_derived_set_matches_expected(self) -> None:
        """The real app derives exactly the expected command/alias tokens."""
        assert KNOWN_COMMANDS == {*EXPECTED_ALIASES}.union(*EXPECTED_ALIASES.values())

    @pytest.mark.parametrize(
        ("alias", "canonical"),
        [
            (alias, name)
            for name, aliases in (EXPECTED_ALIASES | EXPECTED_SUB_ALIASES).items()
            for alias in aliases
        ],
    )
    def test_alias_resolves_to_the_canonical_command(self, alias, canonical) -> None:
        """Test that the real app dispatches each alias to the named command."""
        *sub_apps, name = canonical.split()
        group = typer.main.get_group(app)
        for sub_app in sub_apps:
            group = group.get_command(typer.Context(group), sub_app)
            assert isinstance(group, TyperGroup)

        command = group.get_command(typer.Context(group), alias)

        assert command is not None
        assert command.name == name

    def test_derivation_covers_commands_groups_and_aliases(self) -> None:
        """Derivation picks up command names, sub-app names, and aliases alike."""
        synthetic = ExtendedTyper()

        @synthetic.command(name="foo", aliases=["f", "fo"])
        def foo() -> None: ...

        @synthetic.command(aliases=["li"])
        def list_it() -> None: ...

        sub = ExtendedTyper()

        @sub.callback()
        def _sub_cb() -> None: ...

        synthetic.add_typer(sub, name="bar", aliases=["b"])

        assert _derive_known_commands(synthetic) == {
            "foo", "f", "fo",       # command + aliases
            "list_it", "li",        # underscore name kept verbatim + alias
            "bar", "b",             # sub-app + alias
        }  # fmt: skip
