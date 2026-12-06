"""Graph database for symbol definitions, call hierarchies, and centrality."""

import contextlib
import math
import sqlite3
from collections.abc import Sequence
from dataclasses import astuple
from pathlib import Path
from typing import Any

from ..models.schema import CallEdge, Symbol
from .cochange_store import CoChangeStore
from .contract_analyzer import ContractAnalyzer

_SYMBOL_COLUMNS = (
    "symbol_id, repo_id, name, kind, file_path, line_number, "
    "signature, docstring, parent_symbol"
)

_CORE_SCHEMA_DDL: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS call_edges (edge_id TEXT PRIMARY KEY, "
    "source_repo TEXT NOT NULL, source_file TEXT NOT NULL, "
    "source_symbol TEXT NOT NULL, target_repo TEXT, target_file TEXT, "
    "target_symbol TEXT NOT NULL, edge_type TEXT NOT NULL, "
    "line_number INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_sym_name ON symbols(name)",
    "CREATE INDEX IF NOT EXISTS idx_sym_repo ON symbols(repo_id)",
    "CREATE INDEX IF NOT EXISTS idx_sym_file ON symbols(repo_id, file_path)",
    "CREATE INDEX IF NOT EXISTS idx_sym_parent_name ON symbols(parent_symbol, name)",
    "CREATE INDEX IF NOT EXISTS idx_edge_target ON call_edges(target_symbol)",
    "CREATE INDEX IF NOT EXISTS idx_edge_source "
    "ON call_edges(source_repo, source_symbol)",
    "CREATE INDEX IF NOT EXISTS idx_edge_type ON call_edges(edge_type)",
    "CREATE TABLE IF NOT EXISTS co_change_edges (repo_id TEXT NOT NULL, "
    "file_a TEXT NOT NULL, file_b TEXT NOT NULL, co_change_count INTEGER NOT NULL, "
    "coupling_strength REAL NOT NULL, last_co_changed_at INTEGER NOT NULL, "
    "PRIMARY KEY (repo_id, file_a, file_b))",
    "CREATE INDEX IF NOT EXISTS idx_cochange_a ON co_change_edges(repo_id, file_a)",
    "CREATE INDEX IF NOT EXISTS idx_cochange_b ON co_change_edges(repo_id, file_b)",
    "CREATE TABLE IF NOT EXISTS file_activity (repo_id TEXT NOT NULL, "
    "file_path TEXT NOT NULL, commit_count INTEGER NOT NULL, "
    "last_commit_ts INTEGER NOT NULL, PRIMARY KEY (repo_id, file_path))",
    "CREATE TABLE IF NOT EXISTS commit_tickets (repo_id TEXT NOT NULL, "
    "ticket_id TEXT NOT NULL, file_path TEXT NOT NULL, commit_ts INTEGER NOT NULL, "
    "PRIMARY KEY (repo_id, ticket_id, file_path))",
    "CREATE INDEX IF NOT EXISTS idx_commit_tickets_ticket ON commit_tickets(ticket_id)",
    "CREATE INDEX IF NOT EXISTS idx_commit_tickets_repo ON commit_tickets(repo_id)",
    "CREATE TABLE IF NOT EXISTS cross_repo_co_change (repo_a TEXT NOT NULL, "
    "file_a TEXT NOT NULL, repo_b TEXT NOT NULL, file_b TEXT NOT NULL, "
    "shared_ticket_count INTEGER NOT NULL, coupling_strength REAL NOT NULL, "
    "last_co_changed_at INTEGER NOT NULL, ticket_ids TEXT NOT NULL, "
    "PRIMARY KEY (repo_a, file_a, repo_b, file_b))",
    "CREATE INDEX IF NOT EXISTS idx_xcochange_a "
    "ON cross_repo_co_change(repo_a, file_a)",
    "CREATE INDEX IF NOT EXISTS idx_xcochange_b "
    "ON cross_repo_co_change(repo_b, file_b)",
)

_SYM_PREFIX = (
    "SELECT symbol_id, repo_id, name, kind, file_path, line_number, "
    "signature, docstring, parent_symbol FROM symbols "
)
_EXACT_SQL: dict[bool, str] = {
    True: _SYM_PREFIX + "WHERE name = ? AND repo_id = ?",
    False: _SYM_PREFIX + "WHERE name = ?",
}
_QUAL_SQL: dict[bool, str] = {
    True: _SYM_PREFIX + "WHERE parent_symbol = ? AND name = ? AND repo_id = ?",
    False: _SYM_PREFIX + "WHERE parent_symbol = ? AND name = ?",
}
_PARTIAL_LIKE = (
    r"WHERE (LOWER(name) LIKE ? ESCAPE '\' OR LOWER(CASE WHEN parent_symbol "
    "IS NOT NULL AND parent_symbol != '' THEN parent_symbol || '.' || name "
    r"ELSE name END) LIKE ? ESCAPE '\')"
)
_PARTIAL_ORDER = (
    r"ORDER BY CASE WHEN LOWER(name) LIKE ? ESCAPE '\' THEN 0 ELSE 1 END, "
    "LENGTH(name), line_number LIMIT 25"
)
_PARTIAL_SQL: dict[bool, str] = {
    True: f"{_SYM_PREFIX}{_PARTIAL_LIKE} AND repo_id = ? {_PARTIAL_ORDER}",
    False: f"{_SYM_PREFIX}{_PARTIAL_LIKE} {_PARTIAL_ORDER}",
}
_CENTRALITY_SQL: dict[tuple[bool, bool], str] = {
    (True, True): (
        "SELECT centrality_score FROM symbols "
        "WHERE (name = ? OR (parent_symbol = ? AND name = ?)) "
        "AND repo_id = ? ORDER BY centrality_score DESC LIMIT 1"
    ),
    (True, False): (
        "SELECT centrality_score FROM symbols "
        "WHERE name = ? OR (parent_symbol = ? AND name = ?) "
        "ORDER BY centrality_score DESC LIMIT 1"
    ),
    (False, True): (
        "SELECT centrality_score FROM symbols "
        "WHERE name = ? AND repo_id = ? ORDER BY centrality_score DESC LIMIT 1"
    ),
    (False, False): (
        "SELECT centrality_score FROM symbols "
        "WHERE name = ? ORDER BY centrality_score DESC LIMIT 1"
    ),
}


def _compute_centrality_score(total_calls: int, has_external: bool) -> float:
    """Compute calibrated symbol centrality capped inside RRF tie-breaker range."""
    if total_calls <= 0:
        return 0.0
    cross_mult = 1.6 if has_external else 1.0
    return min(0.006, math.log(1.0 + total_calls) * 0.0015 * cross_mult)


def _ensure_symbols_table_and_migration(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS symbols (symbol_id TEXT PRIMARY KEY, "
        "repo_id TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, "
        "file_path TEXT NOT NULL, line_number INTEGER NOT NULL, signature TEXT, "
        "docstring TEXT, parent_symbol TEXT, centrality_score REAL DEFAULT 0.0)"
    )
    cursor.execute("PRAGMA table_info(symbols)")
    if "centrality_score" not in {row[1] for row in cursor.fetchall()}:
        cursor.execute(
            "ALTER TABLE symbols ADD COLUMN centrality_score REAL DEFAULT 0.0"
        )


def _query_exact_symbols(
    cursor: sqlite3.Cursor, name: str, repo_id: str | None
) -> list[Symbol]:
    params: tuple[Any, ...] = (name, repo_id) if repo_id else (name,)
    rows = cursor.execute(_EXACT_SQL[bool(repo_id)], params).fetchall()
    return [Symbol(*r[:9]) for r in rows]


def _query_qualified_symbols(
    cursor: sqlite3.Cursor, name: str, repo_id: str | None
) -> list[Symbol]:
    if "." not in name:
        return []
    parent_part, member_part = name.rsplit(".", 1)
    if not parent_part or not member_part:
        return []
    params: tuple[Any, ...] = (
        (parent_part, member_part, repo_id) if repo_id else (parent_part, member_part)
    )
    rows = cursor.execute(_QUAL_SQL[bool(repo_id)], params).fetchall()
    return [Symbol(*r[:9]) for r in rows]


def _query_partial_symbols(
    cursor: sqlite3.Cursor, name: str, repo_id: str | None
) -> list[Symbol]:
    escaped = name.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pat = f"%{escaped}%"
    params: tuple[Any, ...] = (pat, pat, repo_id, pat) if repo_id else (pat, pat, pat)
    rows = cursor.execute(_PARTIAL_SQL[bool(repo_id)], params).fetchall()
    return [Symbol(*r[:9]) for r in rows]


def _collect_edges_by_target(cursor: sqlite3.Cursor) -> dict[str, dict[str, int]]:
    cursor.execute(
        "SELECT target_symbol, source_repo, COUNT(*) "
        "FROM call_edges GROUP BY target_symbol, source_repo"
    )
    edges_by_target: dict[str, dict[str, int]] = {}
    for target_symbol, source_repo, cnt in cursor.fetchall():
        repo_counts = edges_by_target.setdefault(target_symbol, {})
        repo_counts[source_repo] = repo_counts.get(source_repo, 0) + cnt
    return edges_by_target


def _compute_centrality_updates(
    cursor: sqlite3.Cursor, edges_by_target: dict[str, dict[str, int]]
) -> list[tuple[float, str]]:
    cursor.execute("SELECT symbol_id, repo_id, name, parent_symbol FROM symbols")
    updates: list[tuple[float, str]] = []
    for symbol_id, repo_id, name, parent_symbol in cursor.fetchall():
        merged: dict[str, int] = {}
        keys = [name]
        if parent_symbol:
            qual = f"{parent_symbol}.{name}"
            if qual != name:
                keys.append(qual)
        for t_key in keys:
            for src_repo, cnt in edges_by_target.get(t_key, {}).items():
                merged[src_repo] = merged.get(src_repo, 0) + cnt
        total_calls = sum(merged.values())
        has_external = any(src_repo != repo_id for src_repo in merged)
        updates.append(
            (_compute_centrality_score(total_calls, has_external), symbol_id)
        )
    return updates


def _fetch_persisted_centrality(
    cursor: sqlite3.Cursor, symbol_name: str, owning_repo: str | None
) -> float | None:
    has_dot = "." in symbol_name
    if has_dot:
        parent_part, member_part = symbol_name.rsplit(".", 1)
        base_params: tuple[Any, ...] = (symbol_name, parent_part, member_part)
    else:
        base_params = (symbol_name,)
    params = (*base_params, owning_repo) if owning_repo else base_params
    row = cursor.execute(
        _CENTRALITY_SQL[(has_dot, bool(owning_repo))], params
    ).fetchone()
    if row is None:
        return None
    return min(0.006, max(0.0, float(row[0] or 0.0)))


def _fallback_edge_centrality(
    cursor: sqlite3.Cursor, symbol_name: str, owning_repo: str | None
) -> float:
    rows = cursor.execute(
        "SELECT source_repo, COUNT(*) FROM call_edges "
        "WHERE target_symbol = ? GROUP BY source_repo",
        (symbol_name,),
    ).fetchall()
    if not rows:
        return 0.0
    total_calls = sum(row[1] for row in rows)
    has_external = (
        any(row[0] != owning_repo for row in rows) if owning_repo else len(rows) > 1
    )
    return _compute_centrality_score(total_calls, has_external)


def _query_edge_dicts(
    conn: sqlite3.Connection,
    sql: str,
    params: tuple[Any, ...],
    keys: tuple[str, ...],
) -> list[dict[str, Any]]:
    rows = conn.execute(sql, params).fetchall()
    return [dict(zip(keys, r, strict=True)) for r in rows]


class GraphStore:
    """SQLite persistence for symbols, call edges, centrality, and delegates."""

    def __init__(self, data_dir: str = "./data") -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "graph.db"
        self._init_db()
        self._cochange = CoChangeStore(self._connect)
        self._contracts = ContractAnalyzer(self._connect, self.get_symbol_definition)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.execute("PRAGMA busy_timeout=30000;")
        return conn

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            cursor = conn.cursor()
            _ensure_symbols_table_and_migration(cursor)
            for stmt in _CORE_SCHEMA_DDL:
                cursor.execute(stmt)
            conn.commit()

    def add_symbols_and_edges(
        self, symbols: Sequence[Symbol], edges: Sequence[CallEdge]
    ) -> None:
        """Persist symbol definitions and call edges in a single transaction."""
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            if symbols:
                cursor.executemany(
                    "INSERT OR REPLACE INTO symbols ("
                    "symbol_id, repo_id, name, kind, file_path, "
                    "line_number, signature, docstring, parent_symbol"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [astuple(s) for s in symbols],
                )
            if edges:
                cursor.executemany(
                    "INSERT OR REPLACE INTO call_edges ("
                    "edge_id, source_repo, source_file, source_symbol, "
                    "target_repo, target_file, target_symbol, edge_type, line_number"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [astuple(e) for e in edges],
                )
            conn.commit()

    def delete_repo_data(self, repo_id: str) -> None:
        """Delete all symbols, edges, and co-change data for `repo_id`."""
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM symbols WHERE repo_id = ?", (repo_id,))
            cursor.execute("DELETE FROM call_edges WHERE source_repo = ?", (repo_id,))
            self._cochange.delete_repo_rows(cursor, repo_id)
            conn.commit()

    def delete_file_data(self, repo_id: str, file_path: str) -> None:
        """Delete all symbols, edges, and co-change data for one file."""
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM symbols WHERE repo_id = ? AND file_path = ?",
                (repo_id, file_path),
            )
            cursor.execute(
                "DELETE FROM call_edges WHERE source_repo = ? AND source_file = ?",
                (repo_id, file_path),
            )
            self._cochange.delete_file_rows(cursor, repo_id, [file_path])
            conn.commit()

    def recompute_centrality(self) -> None:
        """Recompute exact-match centrality scores for all persisted symbols."""
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            updates = _compute_centrality_updates(
                cursor, _collect_edges_by_target(cursor)
            )
            if updates:
                cursor.executemany(
                    "UPDATE symbols SET centrality_score = ? WHERE symbol_id = ?",
                    updates,
                )
            conn.commit()

    def get_symbol_definition(
        self, name: str, repo_id: str | None = None
    ) -> list[Symbol]:
        """Resolve symbol definitions across exact, qualified, and partial tiers."""
        if not name or not name.strip():
            return []
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            return (
                _query_exact_symbols(cursor, name, repo_id)
                or _query_qualified_symbols(cursor, name, repo_id)
                or _query_partial_symbols(cursor, name, repo_id)
            )

    def get_callers(
        self, target_symbol: str, repo_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Find call sites referencing `target_symbol` across repositories."""
        keys = (
            "source_repo",
            "source_file",
            "source_symbol",
            "edge_type",
            "line_number",
        )
        with contextlib.closing(self._connect()) as conn:
            if repo_id:
                sql = (
                    "SELECT source_repo, source_file, source_symbol, edge_type, "
                    "line_number FROM call_edges "
                    "WHERE target_symbol = ? AND source_repo = ?"
                )
                return _query_edge_dicts(conn, sql, (target_symbol, repo_id), keys)
            sql = (
                "SELECT source_repo, source_file, source_symbol, edge_type, "
                "line_number FROM call_edges WHERE target_symbol = ?"
            )
            return _query_edge_dicts(conn, sql, (target_symbol,), keys)

    def get_callees(
        self, source_symbol: str, repo_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Find targets called by `source_symbol` optionally scoped to `repo_id`."""
        keys = (
            "target_symbol",
            "target_repo",
            "target_file",
            "edge_type",
            "line_number",
        )
        with contextlib.closing(self._connect()) as conn:
            if repo_id:
                sql = (
                    "SELECT target_symbol, target_repo, target_file, edge_type, "
                    "line_number FROM call_edges "
                    "WHERE source_repo = ? AND source_symbol = ?"
                )
                return _query_edge_dicts(conn, sql, (repo_id, source_symbol), keys)
            sql = (
                "SELECT target_symbol, target_repo, target_file, edge_type, "
                "line_number FROM call_edges WHERE source_symbol = ?"
            )
            return _query_edge_dicts(conn, sql, (source_symbol,), keys)

    def get_symbol_centrality(
        self, symbol_name: str, owning_repo: str | None = None
    ) -> float:
        """Return persisted centrality for `symbol_name` with edge-only fallback."""
        if not symbol_name:
            return 0.0
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            persisted = _fetch_persisted_centrality(cursor, symbol_name, owning_repo)
            if persisted is not None:
                return persisted
            return _fallback_edge_centrality(cursor, symbol_name, owning_repo)

    def count_symbols(self, repo_id: str | None = None) -> int:
        """Count indexed symbols globally or within `repo_id`."""
        with contextlib.closing(self._connect()) as conn:
            if repo_id:
                row = conn.execute(
                    "SELECT COUNT(*) FROM symbols WHERE repo_id = ?", (repo_id,)
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()
            return int(row[0])

    def load_symbols_and_edges(
        self, repo_ids: Sequence[str] | None = None
    ) -> tuple[list[Symbol], list[tuple[str, str, str, str | None, str, str]]]:
        """Load persisted symbols and edges optionally scoped to `repo_ids`."""
        scoped = [r for r in repo_ids if r] if repo_ids is not None else None
        if scoped is not None and not scoped:
            return [], []
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            if scoped is not None:
                ph = ",".join("?" for _ in scoped)
                sym_rows = cursor.execute(
                    f"SELECT {_SYMBOL_COLUMNS} FROM symbols WHERE repo_id IN ({ph}) ORDER BY repo_id, file_path, line_number",  # nosec B608  # parameterized '?' placeholders; static column tuple
                    scoped,
                ).fetchall()
                edge_rows = cursor.execute(
                    f"SELECT source_repo, source_file, source_symbol, target_repo, target_symbol, edge_type FROM call_edges WHERE source_repo IN ({ph})",  # nosec B608  # parameterized '?' placeholders; static column tuple
                    scoped,
                ).fetchall()
            else:
                sym_rows = cursor.execute(
                    _SYM_PREFIX + "ORDER BY repo_id, file_path, line_number"
                ).fetchall()
                edge_rows = cursor.execute(
                    "SELECT source_repo, source_file, source_symbol, "
                    "target_repo, target_symbol, edge_type FROM call_edges"
                ).fetchall()
        return [Symbol(*r[:9]) for r in sym_rows], edge_rows

    def update_co_changes(
        self,
        repo_id: str,
        co_change_edges: list[dict[str, Any]],
        file_activity: list[dict[str, Any]],
        commit_tickets: list[dict[str, Any]] | None = None,
    ) -> None:
        """Atomically replace mined co-change, activity, and ticket rows."""
        self._cochange.update_co_changes(
            repo_id, co_change_edges, file_activity, commit_tickets
        )

    def recompute_cross_repo_ticket_coupling(
        self, max_files_per_repo_ticket: int = 25
    ) -> int:
        """Recompute cross-repo co-change edges from shared commit ticket IDs."""
        return self._cochange.recompute_cross_repo_ticket_coupling(
            max_files_per_repo_ticket
        )

    def get_co_changed_files(
        self, repo_id: str, file_path: str, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Return merged top intra-repo and cross-repo co-changed files."""
        return self._cochange.get_co_changed_files(repo_id, file_path, limit)

    def get_file_recency(
        self, repo_id: str, file_path: str, now_ts: float | None = None
    ) -> dict[str, Any] | None:
        """Return persisted commit activity and 90-day exponential recency."""
        return self._cochange.get_file_recency(repo_id, file_path, now_ts)

    def has_file_activity(self, repo_id: str) -> bool:
        """Return True if any `file_activity` row is persisted for `repo_id`."""
        return self._cochange.has_file_activity(repo_id)

    def get_cross_repo_api_links(self) -> list[dict[str, Any]]:
        """Find cross-repo HTTP, event, env config, and DB table contract links."""
        return self._contracts.get_cross_repo_api_links()

    def trace_cross_repo_impact(
        self, symbol_or_endpoint: str, depth: int = 2
    ) -> dict[str, Any]:
        """Perform cycle-safe BFS traversal across calls and polyglot contracts."""
        return self._contracts.trace_cross_repo_impact(symbol_or_endpoint, depth)
