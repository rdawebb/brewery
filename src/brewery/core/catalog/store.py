"""SQLite-based catalog store for Homebrew formula and cask metadata."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

import msgspec

from brewery.core.config import ensure_cache_dir
from brewery.core.logging import BreweryLogger, get_logger

log: BreweryLogger = get_logger(name=__name__)

SCHEMA_VERSION = 9

_DB_FILENAME = "catalog.db"

_SCHEMA: str = """
CREATE TABLE formula (
    name           TEXT PRIMARY KEY,
    desc           TEXT,
    homepage       TEXT,
    tap            TEXT,
    version        TEXT NOT NULL,
    revision       INTEGER NOT NULL DEFAULT 0,
    version_scheme INTEGER NOT NULL DEFAULT 0,
    keg_only       INTEGER NOT NULL DEFAULT 0,
    has_service    INTEGER NOT NULL DEFAULT 0,  -- formula ships a `service` block
    post_install   INTEGER NOT NULL DEFAULT 0,  -- gates the post-install hook
    post_install_steps TEXT,                    -- JSON; run natively when known
    bottle_url     TEXT,                        -- resolved for the current platform tag
    bottle_sha256  TEXT,
    bottle_cellar  TEXT,                        -- :any_skip_relocation | :any | <path>
    bottle_rebuild INTEGER NOT NULL DEFAULT 0,
    deprecated     INTEGER NOT NULL DEFAULT 0,
    disabled       INTEGER NOT NULL DEFAULT 0,
    status_reason  TEXT,                        -- why disabled, else deprecated: brew's key or text
    replacement    TEXT,                        -- `brewery install` args, when disabled/deprecated
    disable_date   TEXT                         -- ISO date, may be in the future
);

CREATE TABLE cask (
    token        TEXT PRIMARY KEY,
    name         TEXT,
    desc         TEXT,
    homepage     TEXT,
    tap          TEXT,
    version      TEXT,            -- literal "latest" for version :latest casks
    sha256       TEXT,            -- NULL / "no_check" when unverifiable
    url          TEXT,
    auto_updates INTEGER NOT NULL DEFAULT 0,
    artifacts    TEXT,            -- JSON; enough to tell app vs pkg for later
    depends_on   TEXT,            -- JSON
    container    TEXT,            -- JSON; `nested:`/`type:` unpacking
    url_specs    TEXT,            -- JSON; git, header and POST download options
    language_variations TEXT,     -- JSON; per-locale url/sha256 overrides
    deprecated   INTEGER NOT NULL DEFAULT 0,
    disabled     INTEGER NOT NULL DEFAULT 0,
    status_reason TEXT,           -- as in `formula`
    replacement  TEXT,            -- as in `formula`
    disable_date TEXT             -- as in `formula`
);

CREATE TABLE deps (
    pkg  TEXT NOT NULL,
    dep  TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'runtime',
    PRIMARY KEY (pkg, dep, kind)
);

CREATE TABLE alias (alias TEXT PRIMARY KEY, name TEXT NOT NULL);

CREATE VIRTUAL TABLE formula_fts
    USING fts5(name, desc, content='formula', content_rowid='rowid');

CREATE VIRTUAL TABLE cask_fts
    USING fts5(token, name, desc, content='cask', content_rowid='rowid');

-- Bottles from the brewery bottle repo's index.json (Intel macOS only)
CREATE TABLE repo_bottle (
    name       TEXT PRIMARY KEY,
    version    TEXT NOT NULL,
    revision   INTEGER NOT NULL DEFAULT 0,
    rebuild    INTEGER NOT NULL DEFAULT 0,
    sha256     TEXT NOT NULL,
    cellar     TEXT,              -- :any_skip_relocation | :any | <path>
    image      TEXT NOT NULL,     -- GHCR image under the index's root_url
    source_url TEXT,
    tab        TEXT               -- JSON; BottleTabInfo fields
);

CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""

_META_SCHEMA_VERSION_KEY = "schema_version"

_FORMULA_COLUMNS: tuple[str, ...] = (
    "name",
    "desc",
    "homepage",
    "tap",
    "version",
    "revision",
    "version_scheme",
    "keg_only",
    "has_service",
    "post_install",
    "post_install_steps",
    "bottle_url",
    "bottle_sha256",
    "bottle_cellar",
    "bottle_rebuild",
    "deprecated",
    "disabled",
    "status_reason",
    "replacement",
    "disable_date",
)
_CASK_COLUMNS: tuple[str, ...] = (
    "token",
    "name",
    "desc",
    "homepage",
    "tap",
    "version",
    "sha256",
    "url",
    "auto_updates",
    "artifacts",
    "depends_on",
    "container",
    "url_specs",
    "language_variations",
    "deprecated",
    "disabled",
    "status_reason",
    "replacement",
    "disable_date",
)

_REPO_BOTTLE_COLUMNS: tuple[str, ...] = (
    "name",
    "version",
    "revision",
    "rebuild",
    "sha256",
    "cellar",
    "image",
    "source_url",
    "tab",
)


def _upsert_sql(table: str, columns: tuple[str, ...]) -> str:
    """Build an `INSERT OR REPLACE` with named placeholders for a table.

    Args:
        table: The table name to insert into.
        columns: The columns to insert or replace.

    Returns:
        The SQL string with named placeholders.
    """
    cols: str = ", ".join(columns)
    named: str = ", ".join(f":{c}" for c in columns)

    return f"INSERT OR REPLACE INTO {table} ({cols}) VALUES ({named})"


@dataclass(frozen=True, slots=True)
class FormulaRow:
    """A single formula row from the catalog, with booleans already decoded."""

    name: str
    desc: str | None
    homepage: str | None
    tap: str | None
    version: str
    revision: int
    version_scheme: int
    keg_only: bool
    has_service: bool
    post_install: bool
    bottle_url: str | None
    bottle_sha256: str | None
    bottle_cellar: str | None
    bottle_rebuild: int
    deprecated: bool
    disabled: bool
    post_install_steps: Any | None = None  # parsed JSON (list) or None
    repo_bottle: bool = False  # The bottle repo's bottle stands in for core's
    status_reason: str | None = (
        None  # Why disabled, else deprecated: brew's key or text
    )
    replacement: str | None = None  # `brewery install` args, when either
    disable_date: str | None = None  # ISO date, may be in the future


@dataclass(frozen=True, slots=True)
class CaskRow:
    """A single cask row from the catalog, with JSON/booleans already decoded."""

    token: str
    name: str | None
    desc: str | None
    homepage: str | None
    tap: str | None
    version: str | None
    sha256: str | None
    url: str | None
    auto_updates: bool
    artifacts: Any | None  # parsed JSON (list/dict) or None
    depends_on: Any | None  # parsed JSON (dict) or None
    container: Any | None
    url_specs: Any | None
    language_variations: Any | None
    deprecated: bool
    disabled: bool
    status_reason: str | None = None  # As in `FormulaRow`
    replacement: str | None = None
    disable_date: str | None = None


@dataclass(frozen=True, slots=True)
class RepoBottleRow:
    """A bottle from the brewery bottle repo, with its blob URL resolved."""

    name: str
    version: str
    revision: int
    rebuild: int
    sha256: str
    cellar: str | None
    url: str  # <root_url>/<image>/blobs/sha256:<sha256>
    tag: str  # The bottle tag the repo builds for, e.g. "sequoia"
    tab: Any | None  # Parsed JSON (dict) or None


def _json_or_none(value: str | None) -> Any | None:
    """Decode a stored JSON TEXT column, tolerating NULL and malformed data.

    Args:
        value: The JSON string to decode, or None if the field is NULL.

    Returns:
        The parsed JSON value if valid, None otherwise.
    """
    if not value:
        return None

    try:
        return msgspec.json.decode(value)

    except msgspec.DecodeError:
        log.warning(event="catalog_json_decode_failed", raw=value[:120])
        return None


def _formula_from_row(row: sqlite3.Row) -> FormulaRow:
    """Map a raw formula row to a typed FormulaRow.

    Args:
        row: The raw formula row from the database.

    Returns:
        The parsed formula row as a typed FormulaRow.
    """
    return FormulaRow(
        name=row["name"],
        desc=row["desc"],
        homepage=row["homepage"],
        tap=row["tap"],
        version=row["version"],
        revision=row["revision"],
        version_scheme=row["version_scheme"],
        keg_only=bool(row["keg_only"]),
        has_service=bool(row["has_service"]),
        post_install=bool(row["post_install"]),
        post_install_steps=_json_or_none(row["post_install_steps"]),
        bottle_url=row["bottle_url"],
        bottle_sha256=row["bottle_sha256"],
        bottle_cellar=row["bottle_cellar"],
        bottle_rebuild=row["bottle_rebuild"],
        deprecated=bool(row["deprecated"]),
        disabled=bool(row["disabled"]),
        status_reason=row["status_reason"],
        replacement=row["replacement"],
        disable_date=row["disable_date"],
    )


def _cask_from_row(row: sqlite3.Row) -> CaskRow:
    """Map a raw cask row to a typed CaskRow.

    Args:
        row: The raw cask row from the database.

    Returns:
        The parsed cask row as a typed CaskRow.
    """
    return CaskRow(
        token=row["token"],
        name=row["name"],
        desc=row["desc"],
        homepage=row["homepage"],
        tap=row["tap"],
        version=row["version"],
        sha256=row["sha256"],
        url=row["url"],
        auto_updates=bool(row["auto_updates"]),
        artifacts=_json_or_none(row["artifacts"]),
        depends_on=_json_or_none(row["depends_on"]),
        container=_json_or_none(row["container"]),
        url_specs=_json_or_none(row["url_specs"]),
        language_variations=_json_or_none(row["language_variations"]),
        deprecated=bool(row["deprecated"]),
        disabled=bool(row["disabled"]),
        status_reason=row["status_reason"],
        replacement=row["replacement"],
        disable_date=row["disable_date"],
    )


def _fts_match(query: str) -> str:
    """Build a safe FTS5 MATCH expression from free-text input.

    Each whitespace-separated token is wrapped as a quoted phrase with a prefix
    star, which neutralises FTS operator characters and supports partial typing.
    Embedded double quotes are dropped so the expression can never be malformed.

    Args:
        query: Raw user search text.

    Returns:
        An FTS5 MATCH string, or "" when there is nothing to search for.
    """
    tokens: list[str] = [t for t in query.replace('"', " ").split() if t]
    return " ".join(f'"{t}"*' for t in tokens)


class Catalog:
    """Typed accessor over the Homebrew catalog sqlite store.

    Callers never touch SQL directly. The connection runs in WAL mode so a
    reader sees a consistent snapshot while daemon updates the contents in a single
    transaction.

    Threading: the connection is owned by the thread that constructed it
    (`check_same_thread` is left at its default, so a cross-thread call raises
    `sqlite3.ProgrammingError`). Resolve catalog data on the event-loop thread
    before dispatching work to `asyncio.to_thread`. If genuinely concurrent access
    is ever needed, open a connection per thread — WAL supports several readers —
    rather than sharing one behind a lock.
    """

    def __init__(self, db_path: Path | None = None) -> None:
        """Open (creating if needed) the catalog database.

        Args:
            db_path: Override for the database location (useful for tests)
        """
        self.db_path: Path = db_path or (ensure_cache_dir() / _DB_FILENAME)
        self._conn: sqlite3.Connection = self._connect()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        """Open the connection and apply pragmas.

        Returns:
            A configured sqlite3 connection with a Row factory.
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row

        # Allows the daemon to write while readers stay on the previous snapshot
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")

        return conn

    def _ensure_schema(self) -> None:
        """Create the schema on a fresh database, or recreate on a version mismatch."""
        exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
        ).fetchone()

        if exists is None:
            self._create_schema()
            return

        found: int | None = self.schema_version()
        if found != SCHEMA_VERSION:
            log.warning(
                event="catalog_schema_version_mismatch",
                found=found,
                expected=SCHEMA_VERSION,
            )

            # Drop tables and recreate the schema on version mismatch
            self._drop_all()
            self._create_schema()

    def _drop_all(self) -> None:
        """Drop every catalog object so _create_schema can rebuild from clean.

        `meta` goes with the rest, and that is required rather than incidental:
        keeping the stored ETags across a rebuild would make the next conditional
        fetch return 304 against an empty catalog, leaving it empty until the feed
        changes upstream. Do not preserve `meta` here.
        """
        objects = self._conn.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE type IN ('table', 'index') AND name NOT LIKE 'sqlite_%'"
        ).fetchall()

        with self._conn:
            for obj in objects:
                self._conn.execute(f'DROP {obj["type"]} IF EXISTS "{obj["name"]}"')

    def _create_schema(self) -> None:
        """Build all tables/indexes and stamp the schema version."""
        with self._conn:
            self._conn.executescript(_SCHEMA)
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?)",
                (_META_SCHEMA_VERSION_KEY, str(SCHEMA_VERSION)),
            )

        log.info(
            event="catalog_schema_created",
            version=SCHEMA_VERSION,
            path=str(self.db_path),
        )

    def is_empty(self) -> bool:
        """Return True when the catalog holds no formulae.

        True on a first run and after a schema-version rebuild, both of which need
        a foreground refresh before the catalog is usable.

        Returns:
            True if the formula table has no rows.
        """
        return self._conn.execute("SELECT 1 FROM formula LIMIT 1").fetchone() is None

    def get_formula(self, name: str) -> FormulaRow | None:
        """Fetch a single formula by canonical name.

        Args:
            name: Canonical formula name (resolve aliases via the alias table
                first if the input may be an alias).

        Returns:
            The FormulaRow, or None if not present.
        """
        row = self._conn.execute(
            "SELECT * FROM formula WHERE name = ?", (name,)
        ).fetchone()

        return _formula_from_row(row) if row else None

    def get_formulae(self, names: list[str]) -> dict[str, FormulaRow]:
        """Batch fetch formulae, keyed by name.

        Args:
            names: Canonical formula names.

        Returns:
            Mapping of name to FormulaRow for those that exist. Missing names are ignored.
        """
        if not names:
            return {}

        placeholders: str = ",".join("?" * len(names))
        rows = self._conn.execute(
            f"SELECT * FROM formula WHERE name IN ({placeholders})", names
        ).fetchall()

        return {row["name"]: _formula_from_row(row) for row in rows}

    def get_cask(self, token: str) -> CaskRow | None:
        """Fetch a single cask by token.

        Args:
            token: Cask token (the canonical identifier).

        Returns:
            The CaskRow, or None if not present.
        """
        row = self._conn.execute(
            "SELECT * FROM cask WHERE token = ?", (token,)
        ).fetchone()

        return _cask_from_row(row) if row else None

    def get_casks(self, tokens: list[str]) -> dict[str, CaskRow]:
        """Batch fetch casks, keyed by name.

        Args:
            tokens: Cask tokens.

        Returns:
            Mapping of token to CaskRow for those that exist.
        """
        if not tokens:
            return {}

        placeholders: str = ",".join("?" * len(tokens))
        rows = self._conn.execute(
            f"SELECT * FROM cask WHERE token IN ({placeholders})", tokens
        ).fetchall()

        return {row["token"]: _cask_from_row(row) for row in rows}

    def runtime_deps(self, name: str) -> list[str]:
        """Return the direct runtime dependency names of a formula.

        Args:
            name: Formula name.

        Returns:
            Sorted list of runtime dependency names (empty if none/unknown).
        """
        return self._deps(name, kind="runtime")

    def build_deps(self, name: str) -> list[str]:
        """Return the direct build dependency names of a formula.

        Args:
            name: Formula name.

        Returns:
            Sorted list of build dependency names (empty if none/unknown).
        """
        return self._deps(name, kind="build")

    def _deps(self, name: str, *, kind: str) -> list[str]:
        """Return the direct dependency names of one kind.

        Args:
            name: Formula name.
            kind: The kind of dependency, "runtime" or "build".

        Returns:
            Sorted list of dependency names (empty if none/unknown).
        """
        rows = self._conn.execute(
            "SELECT dep FROM deps WHERE pkg = ? AND kind = ? ORDER BY dep",
            (name, kind),
        ).fetchall()

        return [row["dep"] for row in rows]

    def resolve_alias(self, name: str) -> str:
        """Resolve a possible alias to its canonical formula name.

        Args:
            name: A formula name or alias.

        Returns:
            The canonical name if an alias mapping exists, otherwise the input
            unchanged.
        """
        row = self._conn.execute(
            "SELECT name FROM alias WHERE alias = ?", (name,)
        ).fetchone()

        return row["name"] if row else name

    def aliases_of(self, name: str) -> list[str]:
        """List all aliases of a formula name

        Args:
            name: A formula name.

        Returns:
            A list of aliases for a given formula name (empty if None)
        """
        rows = self._conn.execute(
            "SELECT alias FROM alias WHERE name = ? ORDER BY alias", (name,)
        ).fetchall()

        return [row["alias"] for row in rows]

    def search(self, query: str, limit: int = 50) -> list[FormulaRow | CaskRow]:
        """Full-text search over formula and cask name and description.

        Both FTS tables are queried and the results concatenated, formulae
        first then casks. Relevance rank is per-table in FTS5 and not comparable
        across tables, so this does not attempt a global ranking — and for the
        same reason 'limit' applies to each kind independently. A shared budget
        would simply let formulae starve casks by virtue of being queried first.

        Args:
            query: Free-text search string.
            limit: Maximum number of results of each kind.

        Returns:
            Formula and cask rows matching the query. Empty when the query has
            no usable tokens.
        """
        match: str = _fts_match(query)
        if not match:
            return []

        formula_rows = self._conn.execute(
            "SELECT f.* FROM formula_fts "
            "JOIN formula f ON f.rowid = formula_fts.rowid "
            "WHERE formula_fts MATCH ? "
            "ORDER BY rank LIMIT ?",
            (match, limit),
        ).fetchall()

        results: list[FormulaRow | CaskRow] = [
            _formula_from_row(row) for row in formula_rows
        ]

        cask_rows = self._conn.execute(
            "SELECT c.* FROM cask_fts "
            "JOIN cask c ON c.rowid = cask_fts.rowid "
            "WHERE cask_fts MATCH ? "
            "ORDER BY rank LIMIT ?",
            (match, limit),
        ).fetchall()
        results.extend(_cask_from_row(row) for row in cask_rows)

        return results

    def write_formulae(
        self,
        formulae: list[dict[str, Any]],
        deps: list[dict[str, Any]],
        aliases: list[dict[str, Any]],
    ) -> None:
        """Replace the formula catalog in one atomic transaction and rebuild FTS.

        Args:
            formulae: Formula column dicts (keys = formula columns).
            deps: Dep edge dicts with keys `pkg`, `dep`, `kind`.
            aliases: Alias dicts with keys `alias`, `name`.
        """
        formula_sql: str = _upsert_sql("formula", _FORMULA_COLUMNS)
        with self._conn:
            # Full-feed load: drop rows absent from the new feed
            self._conn.execute("DELETE FROM formula")
            self._conn.executemany(formula_sql, formulae)
            self._conn.execute("DELETE FROM deps")
            self._conn.executemany(
                "INSERT OR IGNORE INTO deps (pkg, dep, kind) "
                "VALUES (:pkg, :dep, :kind)",
                deps,
            )
            self._conn.execute("DELETE FROM alias")
            self._conn.executemany(
                "INSERT OR REPLACE INTO alias (alias, name) VALUES (:alias, :name)",
                aliases,
            )
            self._conn.execute("INSERT INTO formula_fts(formula_fts) VALUES('rebuild')")

        log.info(
            event="catalog_formulae_written",
            formulae=len(formulae),
            deps=len(deps),
            aliases=len(aliases),
        )

    def write_casks(self, casks: list[dict[str, Any]]) -> None:
        """Replace the cask catalog in one atomic transaction and rebuild FTS.

        Args:
            casks: Cask column dicts (keys = cask columns).
        """
        cask_sql: str = _upsert_sql("cask", _CASK_COLUMNS)
        with self._conn:
            # Full-feed load: drop rows absent from the new feed
            self._conn.execute("DELETE FROM cask")
            self._conn.executemany(cask_sql, casks)
            self._conn.execute("INSERT INTO cask_fts(cask_fts) VALUES('rebuild')")

        log.info(event="catalog_casks_written", casks=len(casks))

    def write_repo_bottles(
        self, bottles: list[dict[str, Any]], root_url: str, tag: str
    ) -> None:
        """Replace the bottle repo's rows and its index-level values atomically.

        Args:
            bottles: Repo bottle column dicts (keys = repo_bottle columns).
            root_url: The GHCR base the index's images live under.
            tag: The bottle tag the repo builds for, e.g. "sequoia".
        """
        sql: str = _upsert_sql("repo_bottle", _REPO_BOTTLE_COLUMNS)
        upsert_meta = (
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        with self._conn:
            self._conn.execute("DELETE FROM repo_bottle")
            self._conn.executemany(sql, bottles)
            self._conn.execute(upsert_meta, ("bottles_root_url", root_url))
            self._conn.execute(upsert_meta, ("bottles_tag", tag))

        log.info(event="catalog_repo_bottles_written", bottles=len(bottles))

    def get_repo_bottle(self, name: str) -> RepoBottleRow | None:
        """Get the bottle repo's entry for a formula.

        Args:
            name: The canonical formula name.

        Returns:
            The repo bottle, or None if the repo holds none for the formula.
        """
        row = self._conn.execute(
            "SELECT * FROM repo_bottle WHERE name = ?", (name,)
        ).fetchone()
        root_url = self.get_meta("bottles_root_url")
        tag = self.get_meta("bottles_tag")
        if row is None or root_url is None or tag is None:
            return None

        return RepoBottleRow(
            name=row["name"],
            version=row["version"],
            revision=row["revision"],
            rebuild=row["rebuild"],
            sha256=row["sha256"],
            cellar=row["cellar"],
            url=f"{root_url}/{row['image']}/blobs/sha256:{row['sha256']}",
            tag=tag,
            tab=_json_or_none(row["tab"]),
        )

    def get_meta(self, key: str) -> str | None:
        """Read a value from the meta table.

        Args:
            key: Meta key (e.g. "etag", "last_modified", "fetched_at").

        Returns:
            The stored value, or None if the key is absent.
        """
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()

        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        """Upsert a value into the meta table.

        Args:
            key: Meta key.
            value: Value to store.
        """
        with self._conn:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def schema_version(self) -> int | None:
        """Return the stored schema version, or None if unset/unparseable.

        Returns:
            The schema version as an integer, or None if not set or unparseable.
        """
        raw: str | None = self.get_meta(_META_SCHEMA_VERSION_KEY)
        if raw is None:
            return None

        try:
            return int(raw)

        except ValueError:
            log.warning(event="catalog_schema_version_unparseable", raw=raw)
            return None

    def close(self) -> None:
        """Checkpoint the WAL and close the underlying connection."""
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        except sqlite3.Error as e:
            log.debug(event="catalog_checkpoint_failed", error=str(e))

        self._conn.close()

    def __enter__(self) -> Self:
        """Context manager entry point.

        Returns:
            The catalog instance.
        """
        return self

    def __exit__(self, *exc: object) -> None:
        """Context manager exit point.

        Args:
            exc: Exception details, if any.
        """
        self.close()
