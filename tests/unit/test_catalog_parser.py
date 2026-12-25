"""Unit tests for catalog JSON parsing and platform/bottle resolution."""

from __future__ import annotations

import msgspec
import pytest

from brewery.core.catalog import Catalog
from brewery.core.catalog.parser import (
    Bottle,
    _json_text,
    _macos_tag,
    _parse_cask,
    _parse_formula,
    _parse_repo_bottle,
    candidate_tags,
    load_formulae,
    load_repo_bottles,
    platform_tag,
    resolve_bottle,
)
from brewery.core.errors import CatalogFetchError
from brewery.core.host import Platform
from brewery.core.settings import BottleSettings, Settings


class TestMacosTag:
    """Tests for _macos_tag."""

    @pytest.mark.parametrize(
        ("arch", "codename", "expected"),
        [
            pytest.param("arm64", "sonoma", "arm64_sonoma", id="arm64_prefixed"),
            pytest.param("amd64", "sonoma", "sonoma", id="intel_bare"),
            pytest.param("ppc", "sonoma", "sonoma", id="unknown_arch_as_intel"),
        ],
    )
    def test_macos_tag(self, arch, codename, expected) -> None:
        """Test macOS tag generation."""
        assert _macos_tag(arch=arch, codename=codename) == expected


class TestCandidateTags:
    """Tests for candidate_tags.

    Tags descend from the running major's codename and always end with the
    arch-independent ``all`` tag; codenames newer than the running major are
    excluded. Exact-list equality below subsumes ordering and exclusion.
    """

    @pytest.mark.parametrize(
        ("platform", "expected"),
        [
            pytest.param(
                Platform(arch="arm64", os="macos", macos_major=15),
                [
                    "arm64_sequoia",
                    "arm64_sonoma",
                    "arm64_ventura",
                    "arm64_monterey",
                    "arm64_big_sur",
                    "all",
                ],
                id="arm64_sequoia_full_descent",
            ),
            pytest.param(
                Platform(arch="arm64", os="macos", macos_major=14),
                [
                    "arm64_sonoma",
                    "arm64_ventura",
                    "arm64_monterey",
                    "arm64_big_sur",
                    "all",
                ],
                id="current_major_first_excludes_newer",
            ),
            pytest.param(
                Platform(arch="amd64", os="macos", macos_major=13),
                ["ventura", "monterey", "big_sur", "all"],
                id="intel_excludes_newer",
            ),
            pytest.param(
                Platform(arch="arm64", os="macos", macos_major=11),
                ["arm64_big_sur", "all"],
                id="oldest_known_then_any",
            ),
            pytest.param(
                Platform(arch="arm64", os="macos", macos_major=10),
                ["all"],
                id="below_known_range_only_any",
            ),
            pytest.param(
                Platform(arch="amd64", os="linux"),
                ["x86_64_linux", "all"],
                id="linux_x86_64",
            ),
            pytest.param(
                Platform(arch="arm64", os="linux"),
                ["arm64_linux", "all"],
                id="linux_arm64",
            ),
        ],
    )
    def test_candidate_tags(self, platform, expected) -> None:
        """Test candidate tag generation."""
        assert candidate_tags(platform) == expected


class TestPlatformTag:
    """Tests for platform_tag."""

    @pytest.mark.parametrize(
        ("platform", "expected"),
        [
            pytest.param(
                Platform(arch="arm64", os="macos", macos_major=14),
                "arm64_sonoma",
                id="known_major",
            ),
            pytest.param(
                Platform(arch="arm64", os="macos", macos_major=99),
                "arm64_99",
                id="unknown_major_stringified",
            ),
            pytest.param(
                Platform(arch="amd64", os="macos", macos_major=13),
                "ventura",
                id="intel_known",
            ),
            pytest.param(
                Platform(arch="amd64", os="linux"), "x86_64_linux", id="linux_x86_64"
            ),
            pytest.param(
                Platform(arch="arm64", os="linux"), "arm64_linux", id="linux_arm64"
            ),
        ],
    )
    def test_platform_tag(self, platform, expected) -> None:
        """Test platform tag generation."""
        assert platform_tag(platform) == expected


class TestResolveBottle:
    """Tests for resolve_bottle."""

    def _files(self) -> dict:
        """Get the files map for bottle resolution.

        Returns:
            A dictionary mapping bottle tags to their metadata.
        """
        return {
            "arm64_sonoma": {
                "url": "https://example/arm64_sonoma",
                "sha256": "aaa",
                "cellar": ":any",
            },
            "ventura": {
                "url": "https://example/ventura",
                "sha256": "bbb",
                "cellar": "/usr/local",
            },
            "all": {
                "url": "https://example/all",
                "sha256": "ccc",
                "cellar": ":any_skip_relocation",
            },
        }

    def test_no_files_returns_none(self) -> None:
        """Test that an empty files map returns None."""
        assert resolve_bottle(files={}, platform=Platform("arm64", "macos", 14)) is None

    def test_no_platform_returns_none(self) -> None:
        """Test that a None platform (source-only) returns None."""
        assert resolve_bottle(files=self._files(), platform=None) is None

    def test_picks_first_matching_candidate(self) -> None:
        """Test that the highest-preference matching tag is chosen.

        On arm64 Sonoma the exact arm64_sonoma bottle wins over the all tag.
        """
        bottle = resolve_bottle(
            files=self._files(), platform=Platform("arm64", "macos", 14)
        )
        assert bottle == Bottle(
            url="https://example/arm64_sonoma",
            sha256="aaa",
            cellar=":any",
            tag="arm64_sonoma",
        )

    def test_falls_back_to_any_tag(self, monkeypatch) -> None:
        """Test that the arch-independent tag is used when no arch tag matches."""
        files = {
            "all": {"url": "u", "sha256": "s", "cellar": ":any"},
        }
        bottle = resolve_bottle(files=files, platform=Platform("arm64", "macos", 14))
        assert bottle == Bottle(url="u", sha256="s", cellar=":any", tag="all")

    def test_no_matching_tag_returns_none(self) -> None:
        """Test that a files map with no candidate tag returns None."""
        files = {"linux": {"url": "u", "sha256": "s", "cellar": ":any"}}
        assert (
            resolve_bottle(files=files, platform=Platform("arm64", "macos", 14)) is None
        )

    def test_empty_entry_is_skipped(self) -> None:
        """Test that a falsy (empty-dict) entry is skipped, not selected.

        files.get(tag) is truthiness-checked, so an empty dict under the only
        candidate tag yields no match rather than an all-None Bottle.
        """
        files = {"all": {}}
        assert (
            resolve_bottle(files=files, platform=Platform("arm64", "macos", 14)) is None
        )

    def test_partial_entry_fills_missing_with_none(self) -> None:
        """Test that a truthy entry missing some keys maps them to None."""
        files = {"all": {"url": "u"}}
        bottle = resolve_bottle(files=files, platform=Platform("arm64", "macos", 14))
        assert bottle == Bottle(url="u", sha256=None, cellar=None, tag="all")


def _parsed_formula(obj: dict, platform: Platform | None) -> tuple:
    """Parse a formula the test expects to be well formed."""
    parsed = _parse_formula(obj, platform=platform)
    assert parsed is not None

    return parsed


class TestParseFormula:
    """Tests for _parse_formula."""

    def _obj(self, **overrides) -> dict:
        """Get the base object for formula parsing tests.

        Args:
            **overrides: Optional keyword arguments to override default values.

        Returns:
            A dictionary representing the formula object.
        """
        obj = {
            "name": "wget",
            "desc": "retrieves files",
            "homepage": "https://example",
            "tap": "homebrew/core",
            "versions": {"stable": "1.21.4"},
            "revision": 2,
            "version_scheme": 1,
            "keg_only": True,
            "service": {"run": "wget"},
            "post_install_defined": True,
            "deprecated": True,
            "disabled": False,
            "dependencies": ["openssl", "libidn2"],
            "aliases": ["wngt"],
            "oldnames": ["wget2"],
            "bottle": {
                "stable": {
                    "rebuild": 3,
                    "files": {"all": {"url": "u", "sha256": "s", "cellar": ":any"}},
                }
            },
        }
        obj.update(overrides)

        return obj

    def test_row_field_mapping(self) -> None:
        """Test that scalar fields map onto the catalog row."""
        row, _, _ = _parsed_formula(
            self._obj(), platform=Platform("arm64", "macos", 14)
        )
        assert row["name"] == "wget"
        assert row["desc"] == "retrieves files"
        assert row["version"] == "1.21.4"
        assert row["revision"] == 2
        assert row["version_scheme"] == 1

    def test_boolean_coercion(self) -> None:
        """Test that truthy source values are coerced to real bools."""
        row, _, _ = _parsed_formula(
            self._obj(), platform=Platform("arm64", "macos", 14)
        )
        assert row["keg_only"] is True
        assert row["has_service"] is True  # Derived from non-empty service dict
        assert row["post_install"] is True
        assert row["deprecated"] is True
        assert row["disabled"] is False

    def test_post_install_set_by_declarative_steps(self) -> None:
        """Test that post_install_steps alone gates the hook."""
        row, _, _ = _parsed_formula(
            self._obj(
                post_install_defined=False,
                post_install_steps=[{"type": "mkdir_p", "path": {"path": "var/pkg"}}],
            ),
            platform=Platform("arm64", "macos", 14),
        )
        assert row["post_install"] is True

    def test_post_install_false_without_steps_or_flag(self) -> None:
        """Test that an empty step list with no flag leaves the hook off."""
        row, _, _ = _parsed_formula(
            self._obj(post_install_defined=False, post_install_steps=[]),
            platform=Platform("arm64", "macos", 14),
        )
        assert row["post_install"] is False

    def test_has_service_false_when_absent(self) -> None:
        """Test that has_service is False when no service block is present."""
        row, _, _ = _parsed_formula(
            self._obj(service=None), platform=Platform("arm64", "macos", 14)
        )
        assert row["has_service"] is False

    def test_missing_stable_version_becomes_empty(self) -> None:
        """Test that a missing stable version defaults to the empty string."""
        row, _, _ = _parsed_formula(
            self._obj(versions={}), platform=Platform("arm64", "macos", 14)
        )
        assert row["version"] == ""

    def test_bottle_resolved_into_row(self) -> None:
        """Test that a resolved bottle's fields populate the row."""
        row, _, _ = _parsed_formula(
            self._obj(), platform=Platform("arm64", "macos", 14)
        )
        assert row["bottle_url"] == "u"
        assert row["bottle_sha256"] == "s"
        assert row["bottle_cellar"] == ":any"
        assert row["bottle_rebuild"] == 3

    def test_no_platform_yields_no_bottle(self) -> None:
        """Test that a None platform leaves bottle fields unset."""
        row, _, _ = _parsed_formula(self._obj(), platform=None)
        assert row["bottle_url"] is None
        assert row["bottle_sha256"] is None
        assert row["bottle_cellar"] is None

    def test_deps_are_runtime_rows(self) -> None:
        """Test that dependencies become runtime dep rows keyed by package."""
        _, deps, _ = _parsed_formula(
            self._obj(), platform=Platform("arm64", "macos", 14)
        )
        assert deps == [
            {"pkg": "wget", "dep": "openssl", "kind": "runtime"},
            {"pkg": "wget", "dep": "libidn2", "kind": "runtime"},
        ]

    def test_host_variation_replaces_deps(self) -> None:
        """Test that the host tag's variation replaces the top-level deps."""
        obj = self._obj(variations={"sequoia": {"dependencies": ["libffi"]}})
        _, deps, _ = _parsed_formula(obj, platform=Platform("amd64", "macos", 15))
        assert [d["dep"] for d in deps] == ["libffi"]

    def _umf_obj(self, files: dict) -> dict:
        """A formula with bounded, unbounded, build and test uses_from_macos."""
        return self._obj(
            dependencies=[],
            uses_from_macos=[
                "sqlite",
                {"jq": "no_linkage"},
                "zlib",
                {"python": "build"},
                {"ruby": ["build", "test"]},
            ],
            uses_from_macos_bounds=[
                {"since": "sequoia"},
                {"since": "sequoia"},
                {},
                {"since": "sequoia"},
                {"since": "sequoia"},
            ],
            bottle={"stable": {"files": files}},
        )

    def test_since_newer_than_bottle_tag_adds_dep(self) -> None:
        """Test that a pour of an older-macOS bottle needs the bounded deps.

        Unbounded and test entries are skipped, and so are build ones: they go by
        the host, which is new enough here.
        """
        obj = self._umf_obj({"sonoma": {"url": "u"}})
        _, deps, _ = _parsed_formula(obj, platform=Platform("amd64", "macos", 15))
        assert [d["dep"] for d in deps] == ["sqlite", "jq"]

    def test_build_deps_are_build_rows(self) -> None:
        """Test that build deps, and macOS ones the host is too old for, are kept apart.

        A dep tagged build and test is a build dep; a test-only one is dropped.
        """
        obj = self._obj(
            dependencies=["openssl"],
            build_dependencies=["cmake", "openssl"],
            test_dependencies=["curl"],
            uses_from_macos=[
                {"python": "build"},
                {"ruby": ["build", "test"]},
                {"perl": "test"},
                {"flex": "build"},
            ],
            uses_from_macos_bounds=[
                {"since": "sequoia"},
                {"since": "sequoia"},
                {"since": "sequoia"},
                {},
            ],
        )
        _, deps, _ = _parsed_formula(obj, platform=Platform("amd64", "macos", 14))
        assert [(d["dep"], d["kind"]) for d in deps] == [
            ("openssl", "runtime"),
            ("cmake", "build"),
            ("openssl", "build"),
            ("python", "build"),
            ("ruby", "build"),
        ]

    @pytest.mark.parametrize(
        ("files", "major", "expected"),
        [
            ({}, 15, []),
            ({}, 14, ["sqlite", "jq"]),
            ({"all": {"url": "u"}}, 14, ["sqlite", "jq"]),
        ],
    )
    def test_no_bottle_or_all_uses_host(self, files, major, expected) -> None:
        """Test that with no bottle, or an `all` one, the host OS decides."""
        obj = self._umf_obj(files)
        _, deps, _ = _parsed_formula(obj, platform=Platform("amd64", "macos", major))
        assert [d["dep"] for d in deps if d["kind"] == "runtime"] == expected

    @pytest.mark.parametrize(
        ("files", "platform", "repo_url", "expected"),
        [
            pytest.param({}, ("amd64", 26), "https://r", ["sqlite"], id="tahoe"),
            pytest.param({}, ("amd64", 15), "https://r", ["sqlite"], id="sequoia"),
            pytest.param({}, ("amd64", 14), "https://r", ["jq", "sqlite"], id="sonoma"),
            pytest.param({}, ("amd64", 26), "", [], id="repo_off"),
            pytest.param({}, ("arm64", 26), "https://r", [], id="arm"),
            pytest.param(
                {"all": {"url": "u"}}, ("amd64", 26), "https://r", [], id="core_bottle"
            ),
        ],
    )
    def test_repo_tag_bounds_deps_without_a_core_bottle(
        self, tmp_path, monkeypatch, files, platform, repo_url, expected
    ) -> None:
        """Test that a formula the repo may pour gets the deps its bottle needs.

        The repo's index isn't loaded. Build deps still go by the host.
        """
        monkeypatch.setattr(
            "brewery.core.catalog.parser.load_settings",
            lambda: Settings(bottles=BottleSettings(repo_url=repo_url)),
        )
        obj = self._obj(
            dependencies=[],
            uses_from_macos=["sqlite", "jq", {"flex": "build"}],
            uses_from_macos_bounds=[
                {"since": "tahoe"},
                {"since": "sequoia"},
                {"since": "tahoe"},
            ],
            bottle={"stable": {"files": files}},
        )
        arch, major = platform
        with Catalog(tmp_path / "catalog.db") as cat:
            load_formulae(
                cat, msgspec.json.encode([obj]), Platform(arch, "macos", major)
            )
            assert sorted(cat.runtime_deps("wget")) == expected
            assert cat.build_deps("wget") == ([] if major == 26 else ["flex"])

    def test_linux_needs_every_uses_from_macos_entry(self) -> None:
        """Test that Linux, with no macOS to provide them, keeps all but test ones."""
        obj = self._umf_obj({"x86_64_linux": {"url": "u"}})
        _, deps, _ = _parsed_formula(obj, platform=Platform("amd64", "linux"))
        assert [(d["dep"], d["kind"]) for d in deps] == [
            ("sqlite", "runtime"),
            ("jq", "runtime"),
            ("zlib", "runtime"),
            ("python", "build"),
            ("ruby", "build"),
        ]

    def test_aliases_and_oldnames_both_resolve_to_canonical(self) -> None:
        """Test that aliases and oldnames both map to the canonical name."""
        _, _, aliases = _parsed_formula(
            self._obj(), platform=Platform("arm64", "macos", 14)
        )
        assert aliases == [
            {"alias": "wngt", "name": "wget"},
            {"alias": "wget2", "name": "wget"},
        ]

    def test_missing_collections_default_empty(self) -> None:
        """Test that absent deps/aliases/oldnames produce empty lists."""
        obj = {"name": "bare", "versions": {"stable": "1.0"}}
        row, deps, aliases = _parsed_formula(obj, platform=None)
        assert deps == []
        assert aliases == []
        assert row["revision"] == 0
        assert row["version_scheme"] == 0

    @pytest.mark.parametrize(
        "overrides",
        [
            {"revision": None},
            {"version_scheme": "1"},
            {"revision": True},
            {"bottle": {"stable": {"rebuild": None, "files": {}}}},
        ],
    )
    def test_non_int_integer_field_is_skipped(self, overrides) -> None:
        """Test that a non-int revision, version_scheme or rebuild yields no row."""
        assert _parse_formula(self._obj(**overrides), platform=None) is None


class TestParseCask:
    """Tests for _parse_cask."""

    def _obj(self, **overrides) -> dict:
        """Get the base object for formula parsing tests.

        Args:
            **overrides: Optional keyword arguments to override default values.

        Returns:
            A dictionary representing the formula object.
        """
        obj = {
            "token": "firefox",
            "name": ["Firefox", "Firefox Browser"],
            "desc": "web browser",
            "homepage": "https://example",
            "tap": "homebrew/cask",
            "version": "120.0",
            "sha256": "abc",
            "url": "https://example/dmg",
            "auto_updates": True,
            "artifacts": [{"app": "Firefox.app"}],
            "depends_on": {"macos": ">= 11"},
            "deprecated": False,
            "disabled": False,
        }
        obj.update(overrides)

        return obj

    def test_display_name_is_first_of_list(self) -> None:
        """Test that the display name is the first entry of the name list."""
        row = _parse_cask(self._obj())
        assert row["name"] == "Firefox"

    def test_empty_name_list_yields_none(self) -> None:
        """Test that an empty name list resolves the display name to None."""
        row = _parse_cask(self._obj(name=[]))
        assert row["name"] is None

    def test_non_list_name_yields_none(self) -> None:
        """Test that a non-list name field resolves to None."""
        row = _parse_cask(self._obj(name="Firefox"))
        assert row["name"] is None

    def test_scalar_field_mapping(self) -> None:
        """Test that scalar cask fields map onto the row."""
        row = _parse_cask(self._obj())
        assert row["token"] == "firefox"
        assert row["version"] == "120.0"
        assert row["sha256"] == "abc"
        assert row["auto_updates"] is True

    def test_artifacts_and_depends_on_are_json_text(self) -> None:
        """Test that nested artifacts/depends_on are encoded as JSON text."""
        row = _parse_cask(self._obj())
        assert msgspec.json.decode(row["artifacts"]) == [{"app": "Firefox.app"}]
        assert msgspec.json.decode(row["depends_on"]) == {"macos": ">= 11"}

    def test_absent_nested_fields_become_none(self) -> None:
        """Test that absent artifacts/depends_on encode to None."""
        row = _parse_cask(self._obj(artifacts=None, depends_on=None))
        assert row["artifacts"] is None
        assert row["depends_on"] is None

    def test_download_options_are_json_text(self) -> None:
        """Test that container, url_specs and language_variations are kept for classify.

        A variation can set its own `container`, so it's read after the host's
        variation is merged.
        """
        variations = {"sonoma": {"container": {"nested": "Foo.dmg"}}}
        language_variations = [{"languages": ["de"], "default": False, "url": "u"}]
        row = _parse_cask(
            self._obj(
                url_specs={"user_agent": ":fake"},
                language_variations=language_variations,
                variations=variations,
            ),
            tag="sonoma",
        )

        assert msgspec.json.decode(row["container"]) == {"nested": "Foo.dmg"}
        assert msgspec.json.decode(row["url_specs"]) == {"user_agent": ":fake"}
        assert msgspec.json.decode(row["language_variations"]) == language_variations
        assert _parse_cask(self._obj())["container"] is None

    @pytest.mark.parametrize(
        ("tag", "url"),
        [
            pytest.param("sonoma", "https://example/intel.dmg", id="matching_tag"),
            pytest.param("arm64_sonoma", "https://example/dmg", id="other_tag"),
            pytest.param(None, "https://example/dmg", id="no_tag"),
        ],
    )
    def test_host_variation_overrides_top_level(self, tag, url) -> None:
        """Test that only the host's exact-tag variation overrides the top level."""
        variations = {"sonoma": {"url": "https://example/intel.dmg", "sha256": "def"}}
        row = _parse_cask(self._obj(variations=variations), tag=tag)
        assert row["url"] == url
        assert row["sha256"] == ("def" if tag == "sonoma" else "abc")
        assert row["version"] == "120.0"


class TestJsonText:
    """Tests for _json_text."""

    def test_none_for_empty_values(self) -> None:
        """Test that empty/falsy values encode to None."""
        assert _json_text(None) is None
        assert _json_text([]) is None
        assert _json_text({}) is None
        assert _json_text("") is None

    def test_encodes_dict(self) -> None:
        """Test that a non-empty dict is encoded to JSON text."""
        assert msgspec.json.decode(str(_json_text({"a": 1}))) == {"a": 1}

    def test_encodes_list(self) -> None:
        """Test that a non-empty list is encoded to JSON text."""
        assert msgspec.json.decode(str(_json_text([1, 2]))) == [1, 2]


class TestLoadRepoBottles:
    """Tests for loading the bottle repo's index.json."""

    def test_loads_rows_and_index_values(self, tmp_path, fixture_text) -> None:
        """Test that each bottle becomes a row and root_url/tag land in meta."""
        with Catalog(db_path=tmp_path / "c.db") as cat:
            assert load_repo_bottles(cat, fixture_text["index"].encode()) == 2

            row = cat._conn.execute(
                "SELECT * FROM repo_bottle WHERE name = 'openssl@4'"
            ).fetchone()
            assert row["version"] == "4.1.1"
            assert row["image"] == "openssl/4"
            assert row["cellar"] == "/usr/local/Cellar"
            assert msgspec.json.decode(row["tab"])["arch"] == "x86_64"
            assert cat.get_meta("bottles_root_url") == (
                "https://ghcr.io/v2/rdawebb/brewery-bottles"
            )
            assert cat.get_meta("bottles_tag") == "sequoia"

    def test_reload_drops_bottles_gone_from_the_index(
        self, tmp_path, fixture_json
    ) -> None:
        """Test that a full-index load replaces, not merges, the previous rows."""
        index = fixture_json["index"]
        with Catalog(db_path=tmp_path / "c.db") as cat:
            load_repo_bottles(cat, msgspec.json.encode(index))
            del index["bottles"]["cmake"]
            load_repo_bottles(cat, msgspec.json.encode(index))

            names = [r[0] for r in cat._conn.execute("SELECT name FROM repo_bottle")]
            assert names == ["openssl@4"]

    @pytest.mark.parametrize(
        "body",
        [
            b"not json",
            b"[]",
            b'{"schema": 2, "root_url": "u", "tag": "t", "bottles": {"a": {}}}',
            b'{"schema": 1, "root_url": "u", "tag": "t", "bottles": {}}',
            b'{"schema": 1, "tag": "t", "bottles": {"a": {}}}',
        ],
    )
    def test_refuses_a_bad_index(self, tmp_path, body) -> None:
        """Test that an unknown schema, a missing field or no bottles never loads."""
        with (
            Catalog(db_path=tmp_path / "c.db") as cat,
            pytest.raises(CatalogFetchError),
        ):
            load_repo_bottles(cat, body)

    @pytest.mark.parametrize(
        "obj",
        [
            None,
            {"version": "1", "image": "x"},  # No sha256
            {"version": "1", "sha256": "", "image": "x"},
            {"version": 1, "sha256": "a", "image": "x"},
            {"version": "1", "sha256": "a", "image": "x", "revision": None},
            {"version": "1", "sha256": "a", "image": "x", "rebuild": "1"},
            {"version": "1", "sha256": "a", "image": "x", "rebuild": True},
            {"version": "1", "sha256": "a", "image": "x"},  # No tab
            {"version": "1", "sha256": "a", "image": "x", "tab": []},
            {
                "version": "1",
                "sha256": "a",
                "image": "x",
                "tab": {"source_modified_time": 1, "compiler": "clang"},
            },
        ],
    )
    def test_entry_missing_a_pour_field_is_skipped(self, obj) -> None:
        """Test that an entry the pour couldn't use yields no row."""
        assert _parse_repo_bottle(name="x", obj=obj) is None


@pytest.mark.parametrize("status", ["disable", "deprecation"])
@pytest.mark.parametrize(
    ("formula", "cask", "want"),
    [
        (None, None, None),
        ("mise", None, "mise"),
        (None, "affinity", "--cask affinity"),
        ("both", "both", "both"),
    ],
)
def test_status_reason_and_replacement(status, formula, cask, want) -> None:
    """Test that a disabled or deprecated package keeps its reason and replacement.

    A disabled one is deprecated too, but keeps why it was disabled.

    Args:
        status: The prefix of the feed's fields for the status in force.
        formula: The replacement formula.
        cask: The replacement cask.
        want: The args stored.
    """
    obj = {
        "deprecated": True,
        "deprecation_reason": "repo_archived",
        "disabled": status == "disable",
        "disable_date": "2027-01-05",
        f"{status}_reason": "unmaintained",
        f"{status}_replacement_formula": formula,
        f"{status}_replacement_cask": cask,
    }
    parsed = _parse_formula({"name": "old", **obj}, platform=None)
    assert parsed is not None

    for row in (parsed[0], _parse_cask({"token": "old", **obj})):
        assert (row["status_reason"], row["replacement"]) == ("unmaintained", want)
        assert row["disable_date"] == "2027-01-05"
