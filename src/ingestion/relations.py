"""Repository group and directed dependency catalog persistence."""

import contextlib
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..models.schema import RepoDependency, RepoGroup
from .errors import (
    DuplicateGroupError,
    SelfDependencyError,
    UnknownGroupError,
    UnknownRepositoryError,
)
from .project_transfer import validate_dependency_graph


def _require_repo(cursor: sqlite3.Cursor, repo_id: str) -> None:
    cursor.execute("SELECT repo_id FROM repositories WHERE repo_id = ?", (repo_id,))
    if not cursor.fetchone():
        raise UnknownRepositoryError(repo_id)


def _require_group(cursor: sqlite3.Cursor, group_name: str) -> Any:
    cursor.execute("SELECT created_at FROM repo_groups WHERE name = ?", (group_name,))
    row = cursor.fetchone()
    if not row:
        raise UnknownGroupError(group_name)
    return row[0]


def _fetch_group_members(cursor: sqlite3.Cursor, group_name: str) -> list[str]:
    cursor.execute(
        "SELECT repo_id FROM repo_group_members WHERE group_name = ? ORDER BY repo_id ASC",
        (group_name,),
    )
    return [row[0] for row in cursor.fetchall()]


class RepoRelationStore:
    """SQLite store for repository groups and directed dependency edges."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def create_group(self, name: str, repo_ids: list[str] | None = None) -> RepoGroup:
        """Create a new repository group with optional validated members."""
        group_name = name.strip()
        if not group_name:
            raise ValueError("Group name cannot be empty.")

        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM repo_groups WHERE name = ?", (group_name,))
            if cursor.fetchone():
                raise DuplicateGroupError(group_name)

            members: list[str] = []
            for rid in repo_ids or []:
                clean_rid = rid.strip()
                if not clean_rid:
                    continue
                _require_repo(cursor, clean_rid)
                if clean_rid not in members:
                    members.append(clean_rid)

            now = time.time()
            cursor.execute(
                "INSERT INTO repo_groups (name, created_at) VALUES (?, ?)",
                (group_name, now),
            )
            for clean_rid in members:
                cursor.execute(
                    "INSERT OR IGNORE INTO repo_group_members (group_name, repo_id) VALUES (?, ?)",
                    (group_name, clean_rid),
                )
            conn.commit()
            return RepoGroup(name=group_name, created_at=now, members=members)

    def delete_group(self, name: str) -> bool:
        """Delete a repository group and its memberships."""
        group_name = name.strip()
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM repo_group_members WHERE group_name = ?",
                (group_name,),
            )
            cursor.execute("DELETE FROM repo_groups WHERE name = ?", (group_name,))
            deleted = cursor.rowcount > 0
            conn.commit()
            return deleted

    def add_repos_to_group(self, name: str, repo_ids: list[str]) -> RepoGroup:
        """Add validated repositories to an existing group."""
        group_name = name.strip()
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            created_at = _require_group(cursor, group_name)
            for rid in repo_ids:
                clean_rid = rid.strip()
                if not clean_rid:
                    continue
                _require_repo(cursor, clean_rid)
                cursor.execute(
                    "INSERT OR IGNORE INTO repo_group_members (group_name, repo_id) VALUES (?, ?)",
                    (group_name, clean_rid),
                )
            conn.commit()
            members = _fetch_group_members(cursor, group_name)
            return RepoGroup(name=group_name, created_at=created_at, members=members)

    def remove_repo_from_group(self, name: str, repo_id: str) -> bool:
        """Remove a repository from an existing group."""
        group_name = name.strip()
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            _require_group(cursor, group_name)
            cursor.execute(
                "DELETE FROM repo_group_members WHERE group_name = ? AND repo_id = ?",
                (group_name, repo_id.strip()),
            )
            deleted = cursor.rowcount > 0
            conn.commit()
            return deleted

    def list_groups(self) -> list[RepoGroup]:
        """List all repository groups sorted alphabetically."""
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT name, created_at FROM repo_groups ORDER BY name ASC")
            group_rows = cursor.fetchall()
            return [
                RepoGroup(
                    name=name,
                    created_at=created_at,
                    members=_fetch_group_members(cursor, name),
                )
                for name, created_at in group_rows
            ]

    def get_group(self, name: str) -> RepoGroup | None:
        """Fetch a repository group by name, or None if absent."""
        group_name = name.strip()
        if not group_name:
            return None
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT name, created_at FROM repo_groups WHERE name = ?",
                (group_name,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            return RepoGroup(
                name=row[0],
                created_at=row[1],
                members=_fetch_group_members(cursor, row[0]),
            )

    def get_group_members(self, name: str) -> list[str]:
        """Return sorted repository IDs belonging to a group."""
        group_name = name.strip()
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            _require_group(cursor, group_name)
            return _fetch_group_members(cursor, group_name)

    def add_dependency(self, repo_id: str, depends_on_repo_id: str) -> RepoDependency:
        """Add an acyclic dependency edge between two registered repositories."""
        rid = repo_id.strip()
        target_rid = depends_on_repo_id.strip()
        if rid == target_rid:
            raise SelfDependencyError(rid)

        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            _require_repo(cursor, rid)
            _require_repo(cursor, target_rid)
            repo_ids = {
                row[0] for row in cursor.execute("SELECT repo_id FROM repositories")
            }
            edges = set(
                cursor.execute(
                    "SELECT repo_id, depends_on_repo_id FROM repo_dependencies"
                )
            )
            validate_dependency_graph(repo_ids, edges | {(rid, target_rid)})
            now = time.time()
            cursor.execute(
                """
                INSERT OR IGNORE INTO repo_dependencies (repo_id, depends_on_repo_id, created_at)
                VALUES (?, ?, ?)
                """,
                (rid, target_rid, now),
            )
            conn.commit()
            return RepoDependency(
                repo_id=rid, depends_on_repo_id=target_rid, created_at=now
            )

    def remove_dependency(self, repo_id: str, depends_on_repo_id: str) -> bool:
        """Remove a directed dependency edge."""
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM repo_dependencies WHERE repo_id = ? AND depends_on_repo_id = ?",
                (repo_id.strip(), depends_on_repo_id.strip()),
            )
            deleted = cursor.rowcount > 0
            conn.commit()
            return deleted

    def get_dependencies(self, repo_id: str) -> list[str]:
        """List repository IDs that the given repository depends on."""
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT depends_on_repo_id FROM repo_dependencies WHERE repo_id = ? ORDER BY depends_on_repo_id ASC",
                (repo_id.strip(),),
            )
            return [row[0] for row in cursor.fetchall()]

    def get_dependents(self, repo_id: str) -> list[str]:
        """List repository IDs that depend on the given repository."""
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT repo_id FROM repo_dependencies WHERE depends_on_repo_id = ? ORDER BY repo_id ASC",
                (repo_id.strip(),),
            )
            return [row[0] for row in cursor.fetchall()]

    def get_repo_relations(self, repo_id: str) -> dict[str, Any]:
        """Return group memberships, upstream dependencies, and downstream dependents."""
        rid = repo_id.strip()
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            cursor = conn.cursor()
            _require_repo(cursor, rid)
            cursor.execute(
                "SELECT group_name FROM repo_group_members WHERE repo_id = ? ORDER BY group_name ASC",
                (rid,),
            )
            groups = [row[0] for row in cursor.fetchall()]
            cursor.execute(
                "SELECT depends_on_repo_id FROM repo_dependencies WHERE repo_id = ? ORDER BY depends_on_repo_id ASC",
                (rid,),
            )
            dependencies = [row[0] for row in cursor.fetchall()]
            cursor.execute(
                "SELECT repo_id FROM repo_dependencies WHERE depends_on_repo_id = ? ORDER BY repo_id ASC",
                (rid,),
            )
            dependents = [row[0] for row in cursor.fetchall()]
            return {
                "repo_id": rid,
                "groups": groups,
                "dependencies": dependencies,
                "dependents": dependents,
            }
