"""Integration tests for the Repository facade's reads over catalog + FS cache."""

from __future__ import annotations

from brewery.core.models import PackageKind, PackageStatus


class TestGetAllInstalled:
    """Tests for the get_all_installed method."""

    async def test_refresh_returns_all_kinds_sorted(self, repo) -> None:
        """Test that get_all_installed returns all kinds sorted by (kind.value, name)."""
        pkgs = repo.get_all_installed()

        # Sorted by (kind.value, name) -> None: casks before formulae, then by name
        assert [p.name for p in pkgs] == ["iina", "act", "yazi"]
        assert [p.kind for p in pkgs] == [
            PackageKind.CASK,
            PackageKind.FORMULA,
            PackageKind.FORMULA,
        ]

    async def test_second_call_is_served_from_cache(self, repo, monkeypatch) -> None:
        """Test that get_all_installed serves from FS cache on subsequent calls."""
        repo.get_all_installed()

        import brewery.core.cache as cache_mod

        def _boom(env=None) -> None:
            """Raise AssertionError to simulate scan_installed not being called on a cache hit.

            Args:
                env: Environment variable (unused)

            Raises:
                AssertionError: Always raised to simulate scan_installed not being called on a cache hit
            """
            raise AssertionError("scan_installed should not be called on a cache hit")

        monkeypatch.setattr(cache_mod, "scan_installed", _boom)

        pkgs = repo.get_all_installed()
        assert {p.name for p in pkgs} == {"iina", "act", "yazi"}

    async def test_kind_filter_returns_only_formulae(self, repo) -> None:
        """Test that get_all_installed returns only formulae when kind_filter is set to FORMULA."""
        pkgs = repo.get_all_installed(kind_filter=PackageKind.FORMULA)
        assert [p.name for p in pkgs] == ["act", "yazi"]


class TestOutdatedDerivation:
    """Outdated detection: act is installed at 0.2.88 but the catalog reports
    0.2.89 as the latest. OUTDATED is derived from the catalog comparison in the
    merge, so get_outdated() is a pure read over cached records with no network.
    Reconciling against a fresh catalog is the caller's job: await
    refresh_catalog(...) then call get_outdated()."""

    async def test_act_outdated_against_catalog(self, repo) -> None:
        """Test that Catalog 0.2.89 > installed 0.2.88 → act is OUTDATED."""
        outdated = repo.get_outdated()

        assert {p.name for p in outdated} == {"act"}
        act = outdated[0]
        assert PackageStatus.OUTDATED in act.status
        assert act.metadata["latest_version"] == "0.2.89"

    async def test_non_outdated_packages_keep_clean_status(self, repo) -> None:
        """Test that non-outdated packages stay clean."""
        repo.get_outdated()
        all_pkgs = repo.get_all_installed()
        yazi = next(p for p in all_pkgs if p.name == "yazi")
        assert PackageStatus.OUTDATED not in yazi.status

    def test_auto_updating_cask_is_outdated_only_when_greedy(self, repo) -> None:
        """Test that iina (1.4.1,160 → 1.4.3, auto_updates) needs greedy to show."""
        assert "iina" not in {p.name for p in repo.get_outdated()}
        assert {p.name for p in repo.get_outdated(greedy=True)} == {"act", "iina"}


class TestGetDetails:
    """Test cases for Repository.get_details."""

    async def test_details_from_cache_after_refresh(self, repo) -> None:
        """Test that get_details serves from cache after refresh."""
        repo.get_all_installed()
        pkg = repo.get_details("yazi", PackageKind.FORMULA)
        assert pkg.name == "yazi"
        assert pkg.metadata["latest_version"] == "26.5.6"


class TestSearch:
    """Tests for Repository.search."""

    async def test_search_finds_catalog_formula(self, repo) -> None:
        """Test that a catalog formula is returned by a name search."""
        results = repo.search("yazi")
        assert any(p.name == "yazi" for p in results)

    async def test_installed_result_is_enriched(self, repo) -> None:
        """Test that an installed hit carries installed status, not catalog-only.

        act is installed (0.2.88) and outdated against the catalog (0.2.89), so a
        search hit for it should be the merged installed package flagged OUTDATED,
        not a bare catalog entry.
        """
        results = repo.search("act")
        act = next(p for p in results if p.name == "act")
        assert act.versions == ["0.2.88"]
        assert PackageStatus.OUTDATED in act.status

    async def test_no_match_returns_empty(self, repo) -> None:
        """Test that a non-matching term returns no results.

        Args:
            repo: The Repository instance to test with
        """
        assert repo.search("zzzznomatch") == []
