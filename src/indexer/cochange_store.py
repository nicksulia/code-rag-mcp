"""Co-change, commit recency, and cross-repository ticket coupling persistence."""

import contextlib
import json
import math
import sqlite3
import time
from collections.abc import Callable, Sequence
from typing import Any


def _prepare_edge_rows(
    repo_id: str, co_change_edges: Sequence[dict[str, Any]] | None
) -> list[tuple[str, str, str, int, float, int]]:
    edge_rows: dict[tuple[str, str], tuple[str, str, str, int, float, int]] = {}
    for edge in co_change_edges or []:
        fa = str(edge.get("file_a", "")).replace("\\", "/").strip()
        fb = str(edge.get("file_b", "")).replace("\\", "/").strip()
        if not fa or not fb or fa == fb:
            continue
        if fa > fb:
            fa, fb = fb, fa
        count = max(1, int(edge.get("co_change_count", 1)))
        raw_strength = float(edge.get("coupling_strength", 0.0))
        strength = round(min(1.0, max(0.0, raw_strength)), 6)
        last_ts = int(edge.get("last_co_changed_at", 0))
        edge_rows[(fa, fb)] = (repo_id, fa, fb, count, strength, last_ts)
    return list(edge_rows.values())


def _prepare_activity_rows(
    repo_id: str, file_activity: Sequence[dict[str, Any]] | None
) -> list[tuple[str, str, int, int]]:
    activity_rows: dict[str, tuple[str, str, int, int]] = {}
    for item in file_activity or []:
        fpath = str(item.get("file_path", "")).replace("\\", "/").strip()
        if not fpath:
            continue
        count = max(1, int(item.get("commit_count", 1)))
        last_ts = int(item.get("last_commit_ts", 0))
        activity_rows[fpath] = (repo_id, fpath, count, last_ts)
    return list(activity_rows.values())


def _prepare_ticket_rows(
    repo_id: str, commit_tickets: Sequence[dict[str, Any]] | None
) -> list[tuple[str, str, str, int]]:
    ticket_rows: dict[tuple[str, str], tuple[str, str, str, int]] = {}
    for item in commit_tickets or []:
        ticket_id = str(item.get("ticket_id", "")).strip()
        fpath = str(item.get("file_path", "")).replace("\\", "/").strip()
        if not ticket_id or not fpath:
            continue
        ts = int(item.get("commit_ts", 0))
        prev = ticket_rows.get((ticket_id, fpath))
        if prev is None or ts > prev[3]:
            ticket_rows[(ticket_id, fpath)] = (repo_id, ticket_id, fpath, ts)
    return list(ticket_rows.values())


def _index_commit_tickets(
    rows: Sequence[tuple[Any, ...]],
) -> tuple[dict[tuple[str, str], set[str]], dict[str, dict[str, dict[str, int]]]]:
    file_tickets: dict[tuple[str, str], set[str]] = {}
    by_ticket: dict[str, dict[str, dict[str, int]]] = {}
    for repo_id, ticket_id, file_path, commit_ts in rows:
        file_tickets.setdefault((repo_id, file_path), set()).add(ticket_id)
        files_map = by_ticket.setdefault(ticket_id, {}).setdefault(repo_id, {})
        ts_int = int(commit_ts or 0)
        if file_path not in files_map or ts_int > files_map[file_path]:
            files_map[file_path] = ts_int
    return file_tickets, by_ticket


def _record_repo_pair_files(
    ticket_id: str,
    repo_pair: tuple[str, str],
    files_pair: tuple[dict[str, int], dict[str, int]],
    pair_tickets: dict[tuple[str, str, str, str], set[str]],
    pair_last_ts: dict[tuple[str, str, str, str], int],
) -> None:
    repo_a, repo_b = repo_pair
    files_a, files_b = files_pair
    for file_a, ts_a in files_a.items():
        for file_b, ts_b in files_b.items():
            pair_key = (repo_a, file_a, repo_b, file_b)
            pair_tickets.setdefault(pair_key, set()).add(ticket_id)
            ts_max = max(ts_a, ts_b)
            if ts_max > pair_last_ts.get(pair_key, 0):
                pair_last_ts[pair_key] = ts_max


def _accumulate_ticket_pairs(
    by_ticket: dict[str, dict[str, dict[str, int]]],
    max_files_per_repo_ticket: int,
) -> tuple[
    dict[tuple[str, str, str, str], set[str]],
    dict[tuple[str, str, str, str], int],
]:
    pair_tickets: dict[tuple[str, str, str, str], set[str]] = {}
    pair_last_ts: dict[tuple[str, str, str, str], int] = {}
    for ticket_id, repo_map in by_ticket.items():
        eligible = {
            rid: fmap
            for rid, fmap in repo_map.items()
            if 0 < len(fmap) <= max_files_per_repo_ticket
        }
        if len(eligible) < 2:
            continue
        sorted_repos = sorted(eligible.keys())
        for i, repo_a in enumerate(sorted_repos):
            for repo_b in sorted_repos[i + 1 :]:
                _record_repo_pair_files(
                    ticket_id,
                    (repo_a, repo_b),
                    (eligible[repo_a], eligible[repo_b]),
                    pair_tickets,
                    pair_last_ts,
                )
    return pair_tickets, pair_last_ts


def _build_cross_repo_rows(
    pair_tickets: dict[tuple[str, str, str, str], set[str]],
    pair_last_ts: dict[tuple[str, str, str, str], int],
    file_tickets: dict[tuple[str, str], set[str]],
) -> list[tuple[str, str, str, str, int, float, int, str]]:
    insert_rows: list[tuple[str, str, str, str, int, float, int, str]] = []
    for pair_key, t_set in pair_tickets.items():
        repo_a, file_a, repo_b, file_b = pair_key
        shared = len(t_set)
        tickets_a = len(file_tickets.get((repo_a, file_a), t_set))
        tickets_b = len(file_tickets.get((repo_b, file_b), t_set))
        denom = max(1, tickets_a + tickets_b - shared)
        strength = round(min(1.0, shared / denom), 6)
        insert_rows.append(
            (
                repo_a,
                file_a,
                repo_b,
                file_b,
                shared,
                strength,
                pair_last_ts.get(pair_key, 0),
                json.dumps(sorted(t_set)),
            )
        )
    return insert_rows


def _decode_ticket_ids(tickets_raw: Any) -> list[str]:
    if not tickets_raw:
        return []
    try:
        parsed = json.loads(tickets_raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _fetch_intra_co_changes(
    cursor: sqlite3.Cursor, repo_id: str, norm_path: str
) -> list[dict[str, Any]]:
    rows = cursor.execute(
        """
        SELECT file_b, co_change_count, coupling_strength, last_co_changed_at
        FROM co_change_edges
        WHERE repo_id = ? AND file_a = ?
        UNION ALL
        SELECT file_a, co_change_count, coupling_strength, last_co_changed_at
        FROM co_change_edges
        WHERE repo_id = ? AND file_b = ?
        """,
        (repo_id, norm_path, repo_id, norm_path),
    ).fetchall()
    return [
        {
            "repo_id": repo_id,
            "file_path": other_file,
            "co_change_count": int(cnt),
            "coupling_strength": round(float(strength), 6),
            "last_co_changed_at": int(last_ts),
            "cross_repo": False,
        }
        for other_file, cnt, strength, last_ts in rows
    ]


def _fetch_cross_co_changes(
    cursor: sqlite3.Cursor, repo_id: str, norm_path: str
) -> list[dict[str, Any]]:
    rows = cursor.execute(
        """
        SELECT repo_b, file_b, shared_ticket_count, coupling_strength,
               last_co_changed_at, ticket_ids
        FROM cross_repo_co_change
        WHERE repo_a = ? AND file_a = ?
        UNION ALL
        SELECT repo_a, file_a, shared_ticket_count, coupling_strength,
               last_co_changed_at, ticket_ids
        FROM cross_repo_co_change
        WHERE repo_b = ? AND file_b = ?
        """,
        (repo_id, norm_path, repo_id, norm_path),
    ).fetchall()
    return [
        {
            "repo_id": other_repo,
            "file_path": other_file,
            "co_change_count": int(cnt),
            "coupling_strength": round(float(strength), 6),
            "last_co_changed_at": int(last_ts),
            "cross_repo": True,
            "shared_tickets": _decode_ticket_ids(tickets_raw),
        }
        for other_repo, other_file, cnt, strength, last_ts, tickets_raw in rows
    ]


class CoChangeStore:
    """SQLite collaborator managing intra-repo and cross-repo co-change data."""

    def __init__(self, connect_fn: Callable[[], sqlite3.Connection]) -> None:
        self._connect = connect_fn

    def delete_repo_rows(self, cursor: sqlite3.Cursor, repo_id: str) -> None:
        """Delete all co-change, activity, and ticket rows for `repo_id` on `cursor`."""
        cursor.execute("DELETE FROM co_change_edges WHERE repo_id = ?", (repo_id,))
        cursor.execute("DELETE FROM file_activity WHERE repo_id = ?", (repo_id,))
        cursor.execute("DELETE FROM commit_tickets WHERE repo_id = ?", (repo_id,))
        cursor.execute(
            "DELETE FROM cross_repo_co_change WHERE repo_a = ? OR repo_b = ?",
            (repo_id, repo_id),
        )

    def delete_file_rows(
        self,
        cursor: sqlite3.Cursor,
        repo_id: str,
        file_paths: Sequence[str] | str,
    ) -> None:
        """Delete co-change, activity, and ticket rows for `file_paths` on `cursor`."""
        raw_paths = [file_paths] if isinstance(file_paths, str) else list(file_paths)
        norm_paths = list(dict.fromkeys(p.replace("\\", "/") for p in raw_paths if p))
        if not norm_paths:
            return
        cursor.executemany(
            "DELETE FROM co_change_edges "
            "WHERE repo_id = ? AND (file_a = ? OR file_b = ?)",
            [(repo_id, path, path) for path in norm_paths],
        )
        cursor.executemany(
            "DELETE FROM file_activity WHERE repo_id = ? AND file_path = ?",
            [(repo_id, path) for path in norm_paths],
        )
        cursor.executemany(
            "DELETE FROM commit_tickets WHERE repo_id = ? AND file_path = ?",
            [(repo_id, path) for path in norm_paths],
        )
        cursor.executemany(
            "DELETE FROM cross_repo_co_change "
            "WHERE (repo_a = ? AND file_a = ?) OR (repo_b = ? AND file_b = ?)",
            [(repo_id, path, repo_id, path) for path in norm_paths],
        )

    def update_co_changes(
        self,
        repo_id: str,
        co_change_edges: list[dict[str, Any]],
        file_activity: list[dict[str, Any]],
        commit_tickets: list[dict[str, Any]] | None = None,
    ) -> None:
        """Atomically replace mined co-change, activity, and ticket rows."""
        edge_rows = _prepare_edge_rows(repo_id, co_change_edges)
        activity_rows = _prepare_activity_rows(repo_id, file_activity)
        ticket_rows = _prepare_ticket_rows(repo_id, commit_tickets)

        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM co_change_edges WHERE repo_id = ?", (repo_id,))
            cursor.execute("DELETE FROM file_activity WHERE repo_id = ?", (repo_id,))
            cursor.execute("DELETE FROM commit_tickets WHERE repo_id = ?", (repo_id,))
            if edge_rows:
                cursor.executemany(
                    "INSERT OR REPLACE INTO co_change_edges ("
                    "repo_id, file_a, file_b, co_change_count, "
                    "coupling_strength, last_co_changed_at"
                    ") VALUES (?, ?, ?, ?, ?, ?)",
                    edge_rows,
                )
            if activity_rows:
                cursor.executemany(
                    "INSERT OR REPLACE INTO file_activity ("
                    "repo_id, file_path, commit_count, last_commit_ts"
                    ") VALUES (?, ?, ?, ?)",
                    activity_rows,
                )
            if ticket_rows:
                cursor.executemany(
                    "INSERT OR REPLACE INTO commit_tickets ("
                    "repo_id, ticket_id, file_path, commit_ts"
                    ") VALUES (?, ?, ?, ?)",
                    ticket_rows,
                )
            conn.commit()

    def recompute_cross_repo_ticket_coupling(
        self, max_files_per_repo_ticket: int = 25
    ) -> int:
        """Recompute cross-repo edges from shared commit ticket IDs."""
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            rows = cursor.execute(
                "SELECT repo_id, ticket_id, file_path, commit_ts FROM commit_tickets"
            ).fetchall()
            file_tickets, by_ticket = _index_commit_tickets(rows)
            pair_tickets, pair_last_ts = _accumulate_ticket_pairs(
                by_ticket, max_files_per_repo_ticket
            )
            insert_rows = _build_cross_repo_rows(
                pair_tickets, pair_last_ts, file_tickets
            )
            cursor.execute("DELETE FROM cross_repo_co_change")
            if insert_rows:
                cursor.executemany(
                    "INSERT OR REPLACE INTO cross_repo_co_change ("
                    "repo_a, file_a, repo_b, file_b, shared_ticket_count, "
                    "coupling_strength, last_co_changed_at, ticket_ids"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    insert_rows,
                )
            conn.commit()
            return len(insert_rows)

    def get_co_changed_files(
        self, repo_id: str, file_path: str, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Return merged top intra-repo and cross-repo co-changed files."""
        if not repo_id or not file_path or limit <= 0:
            return []
        norm_path = file_path.replace("\\", "/")
        with contextlib.closing(self._connect()) as conn:
            cursor = conn.cursor()
            merged = _fetch_intra_co_changes(cursor, repo_id, norm_path)
            merged.extend(_fetch_cross_co_changes(cursor, repo_id, norm_path))

        merged.sort(
            key=lambda item: (
                -item["co_change_count"],
                -item["coupling_strength"],
                -item["last_co_changed_at"],
                item["repo_id"],
                item["file_path"],
            )
        )
        return merged[:limit]

    def get_file_recency(
        self, repo_id: str, file_path: str, now_ts: float | None = None
    ) -> dict[str, Any] | None:
        """Return persisted commit activity and 90-day exponential recency."""
        if not repo_id or not file_path:
            return None
        norm_path = file_path.replace("\\", "/")
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT commit_count, last_commit_ts FROM file_activity "
                "WHERE repo_id = ? AND file_path = ?",
                (repo_id, norm_path),
            ).fetchone()
        if row is None:
            return None
        commit_count, last_commit_ts = int(row[0]), int(row[1])
        now = time.time() if now_ts is None else float(now_ts)
        age_days = max(0.0, (now - float(last_commit_ts)) / 86400.0)
        return {
            "commit_count": commit_count,
            "last_commit_ts": last_commit_ts,
            "recency_score": round(math.exp(-age_days / 90.0), 6),
        }

    def has_file_activity(self, repo_id: str) -> bool:
        """Return True if any `file_activity` row exists for `repo_id`."""
        if not repo_id:
            return False
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM file_activity WHERE repo_id = ? LIMIT 1",
                (repo_id,),
            ).fetchone()
        return row is not None
