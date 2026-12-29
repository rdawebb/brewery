"""Integration tests for the Repository facade's reads over catalog + FS cache."""

from __future__ import annotations

from brewery.core.models import PackageKind, PackageStatus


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
