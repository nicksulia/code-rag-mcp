"""Portable project configuration export, validation, preview, and import."""

import contextlib
import json
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import urlsplit

from ..models.schema import RepoStatus
from .errors import (
    DependencyCycleError,
    SelfDependencyError,
    TransferConflictError,
    TransferValidationError,
    UnknownRepositoryError,
)

PROJECT_FILE_LIMIT = 1_048_576
PROJECT_REQUEST_LIMIT = 2_097_152
REPOSITORY_FIELDS = ("repo_id", "name", "source_type", "url_or_path", "branch")
_SCP_ADDRESS_RE = re.compile(
    r"(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9][A-Za-z0-9.-]*:(?!:|//)[^\s?#]+"
)


class RepositoryConfig(TypedDict):
    repo_id: str
    name: str
    source_type: str
    url_or_path: str
    branch: str | None


class GroupConfig(TypedDict):
    name: str
    members: list[str]


class DependencyConfig(TypedDict):
    repo_id: str
    depends_on_repo_id: str


class ProjectDocument(TypedDict):
    version: int
    repositories: list[RepositoryConfig]
    groups: list[GroupConfig]
    dependencies: list[DependencyConfig]


class RepositoryAdditions(TypedDict):
    count: int
    ids: list[str]


class GroupAdditions(TypedDict):
    count: int
    names: list[str]


class MembershipEntry(TypedDict):
    group: str
    repo_id: str


class MembershipAdditions(TypedDict):
    count: int
    entries: list[MembershipEntry]


class DependencyAdditions(TypedDict):
    count: int
    entries: list[DependencyConfig]


class TransferAdditions(TypedDict):
    repositories: RepositoryAdditions
    groups: GroupAdditions
    memberships: MembershipAdditions
    dependencies: DependencyAdditions


class TransferConflict(TypedDict):
    repo_id: str
    fields: list[str]


class TransferWarning(TypedDict):
    repo_id: str
    code: str


class TransferSummary(TypedDict):
    can_import: bool
    additions: TransferAdditions
    unchanged_repositories: list[str]
    conflicts: list[TransferConflict]
    warnings: list[TransferWarning]


@dataclass
class CatalogConfiguration:
    """Normalized snapshot of catalog configuration and raw DB keys."""

    document: ProjectDocument
    repository_keys: dict[str, str]
    group_keys: dict[str, str]


def _transfer_object(value: Any, fields: set[str], loc: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise TransferValidationError(
            f"{loc} must contain exactly {', '.join(sorted(fields))}."
        )
    return value


def _transfer_text(value: Any, loc: str, preserve: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TransferValidationError(f"{loc} must be a nonempty string.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise TransferValidationError(f"{loc} must contain valid Unicode.") from None
    return value if preserve else value.strip()


def _transfer_id(value: Any, loc: str) -> str:
    value = _transfer_text(value, loc)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value):
        raise TransferValidationError(f"{loc} must match [A-Za-z0-9][A-Za-z0-9._-]*.")
    return value


def _is_valid_git_url(address: str) -> bool:
    try:
        p = urlsplit(address)
        port = p.port  # Triggers ValueError on malformed/non-numeric ports.
    except ValueError:
        return False
    ok_user = p.username is None or (
        p.scheme == "ssh" and bool(p.username) and p.password is None
    )
    return (
        p.scheme in {"http", "https", "ssh", "git"}
        and bool(p.hostname)
        and bool(p.path.strip("/"))
        and not (p.query or p.fragment or "?" in address or "#" in address)
        and (port is None or port > 0)
        and ok_user
    )


def _validate_git_address(address: str, loc: str) -> None:
    bad_chars = bool(re.search(r"[\s\x00-\x1f\x7f]", address))
    ok = (
        _SCP_ADDRESS_RE.fullmatch(address)
        if "://" not in address
        else _is_valid_git_url(address)
    )
    if bad_chars or not ok:
        raise TransferValidationError(
            f"{loc} must be a supported credential-free Git address (HTTP(S), SSH, git://, or scp-style); remove credentials or unsupported syntax."
        )


def _normalize_repo(index: int, raw: Any, repo_ids: set[str]) -> RepositoryConfig:
    loc = f"repositories[{index}]"
    entry = _transfer_object(raw, set(REPOSITORY_FIELDS), loc)
    rid = _transfer_id(entry["repo_id"], f"{loc}.repo_id")
    loc = f"Repository '{rid}'"
    if rid in repo_ids:
        raise TransferValidationError(f"Duplicate repository ID '{rid}'.")
    repo_ids.add(rid)
    src = _transfer_text(entry["source_type"], f"{loc}.source_type")
    if src not in {"local", "git"}:
        raise TransferValidationError(f"{loc}.source_type must be local or git.")
    addr = _transfer_text(
        entry["url_or_path"], f"{loc}.url_or_path", preserve=src == "local"
    )
    if src == "git":
        _validate_git_address(addr, f"{loc}.url_or_path")
    br = entry["branch"]
    return {
        "repo_id": rid,
        "name": _transfer_text(entry["name"], f"{loc}.name"),
        "source_type": src,
        "url_or_path": addr,
        "branch": None if br is None else _transfer_text(br, f"{loc}.branch"),
    }


def _normalize_group(index: int, raw: Any, names: set[str]) -> GroupConfig:
    loc = f"groups[{index}]"
    entry = _transfer_object(raw, {"name", "members"}, loc)
    name = _transfer_text(entry["name"], f"{loc}.name")
    if name in names:
        raise TransferValidationError(f"{loc}.name duplicates another group.")
    names.add(name)
    if not isinstance(entry["members"], list):
        raise TransferValidationError(f"{loc}.members must be an array.")
    members = [
        _transfer_id(m, f"{loc}.members[{i}]") for i, m in enumerate(entry["members"])
    ]
    if len(members) != len(set(members)):
        raise TransferValidationError(
            f"{loc}.members contains repeated repository IDs."
        )
    return {"name": name, "members": sorted(members)}


def _normalize_dep(
    index: int, raw: Any, edges: set[tuple[str, str]]
) -> DependencyConfig:
    loc = f"dependencies[{index}]"
    entry = _transfer_object(raw, {"repo_id", "depends_on_repo_id"}, loc)
    edge = (
        _transfer_id(entry["repo_id"], f"{loc}.repo_id"),
        _transfer_id(entry["depends_on_repo_id"], f"{loc}.depends_on_repo_id"),
    )
    if edge in edges:
        raise TransferValidationError(
            f"Duplicate dependency '{edge[0]}' -> '{edge[1]}'."
        )
    edges.add(edge)
    return {"repo_id": edge[0], "depends_on_repo_id": edge[1]}


def normalize_project_document(value: Any) -> ProjectDocument:
    """Validate and canonically sort a portable project configuration document."""
    doc = _transfer_object(
        value, {"version", "repositories", "groups", "dependencies"}, "document"
    )
    ver = doc["version"]
    if not isinstance(ver, int) or isinstance(ver, bool) or ver != 1:
        raise TransferValidationError("version must be integer 1.")
    for field in ("repositories", "groups", "dependencies"):
        if not isinstance(doc[field], list):
            raise TransferValidationError(f"{field} must be an array.")
    rids: set[str] = set()
    names: set[str] = set()
    edges: set[tuple[str, str]] = set()
    repos = sorted(
        (_normalize_repo(i, e, rids) for i, e in enumerate(doc["repositories"])),
        key=lambda r: r["repo_id"],
    )
    groups = sorted(
        (_normalize_group(i, e, names) for i, e in enumerate(doc["groups"])),
        key=lambda g: g["name"],
    )
    deps = sorted(
        (_normalize_dep(i, e, edges) for i, e in enumerate(doc["dependencies"])),
        key=lambda e: (e["repo_id"], e["depends_on_repo_id"]),
    )
    return {"version": 1, "repositories": repos, "groups": groups, "dependencies": deps}


def _visit_component(root: str, adj: dict[str, list[str]], visited: set[str]) -> None:
    active, stack = {root}, [(root, iter(adj[root]))]
    while stack:
        rid, children = stack[-1]
        target = next(children, None)
        if target is None:
            stack.pop()
            active.remove(rid)
            visited.add(rid)
        elif target in active:
            raise DependencyCycleError(rid, target)
        elif target not in visited:
            active.add(target)
            stack.append((target, iter(adj[target])))


def validate_dependency_graph(repo_ids: set[str], edges: set[tuple[str, str]]) -> None:
    """Ensure all dependency endpoints exist and the graph is acyclic."""
    adj: dict[str, list[str]] = {rid: [] for rid in repo_ids}
    for rid, target in sorted(edges):
        if rid == target:
            raise SelfDependencyError(rid)
        if rid not in repo_ids:
            raise UnknownRepositoryError(rid)
        if target not in repo_ids:
            raise UnknownRepositoryError(target)
        adj[rid].append(target)
    visited: set[str] = set()
    for root in sorted(repo_ids):
        if root not in visited:
            _visit_component(root, adj, visited)


def _validate_configuration_relations(
    doc: ProjectDocument, repo_ids: set[str], edges: set[tuple[str, str]]
) -> None:
    for group in doc["groups"]:
        for member in group["members"]:
            if member not in repo_ids:
                raise UnknownRepositoryError(member)
    validate_dependency_graph(repo_ids, edges)


def _load_raw_relations(
    conn: sqlite3.Connection, raw_ids: set[str]
) -> tuple[dict[str, list[str]], list[tuple[str, str]]]:
    groups: dict[str, list[str]] = {
        n: [] for (n,) in conn.execute("SELECT name FROM repo_groups")
    }
    for name, rid in conn.execute("SELECT group_name, repo_id FROM repo_group_members"):
        if name not in groups:
            raise TransferValidationError(
                "repo_group_members.group_name references a missing group."
            )
        if rid not in raw_ids:
            raise UnknownRepositoryError(
                _transfer_id(rid, "catalog.group.members.repo_id")
            )
        groups[name].append(rid)
    edges = conn.execute(
        "SELECT repo_id, depends_on_repo_id FROM repo_dependencies"
    ).fetchall()
    for ep in (endpoint for edge in edges for endpoint in edge):
        if ep not in raw_ids:
            raise UnknownRepositoryError(
                _transfer_id(ep, "catalog.dependencies.repo_id")
            )
    return groups, edges


def _classify_repositories(
    incoming: list[RepositoryConfig], existing: dict[str, RepositoryConfig]
) -> tuple[list[str], list[str], list[TransferConflict]]:
    new_ids: list[str] = []
    unchanged: list[str] = []
    conflicts: list[TransferConflict] = []
    for repo in incoming:
        rid = repo["repo_id"]
        if rid not in existing:
            new_ids.append(rid)
            continue
        prev = existing[rid]
        if fields := [f for f, v in repo.items() if f != "repo_id" and v != prev[f]]:
            conflicts.append({"repo_id": rid, "fields": fields})
        else:
            unchanged.append(rid)
    return new_ids, unchanged, conflicts


def _dep_edges(doc: ProjectDocument) -> set[tuple[str, str]]:
    return {(e["repo_id"], e["depends_on_repo_id"]) for e in doc["dependencies"]}


def _insert_imported_entities(
    conn: sqlite3.Connection,
    doc: ProjectDocument,
    summary: TransferSummary,
    cat: CatalogConfiguration,
) -> None:
    adds = summary["additions"]
    new_ids = set(adds["repositories"]["ids"])
    status = RepoStatus.READY.value
    new_repos = [r for r in doc["repositories"] if r["repo_id"] in new_ids]
    r_rows = [tuple(r[f] for f in REPOSITORY_FIELDS) + (status,) for r in new_repos]
    rk, gk = cat.repository_keys, cat.group_keys
    rk.update((r["repo_id"], r["repo_id"]) for r in new_repos)
    now, gnames = time.time(), adds["groups"]["names"]
    gk.update((n, n) for n in gnames)
    mems, deps = adds["memberships"]["entries"], adds["dependencies"]["entries"]
    conn.executemany(
        "INSERT INTO repositories (repo_id, name, source_type, url_or_path, branch,"
        " commit_hash, total_files, total_chunks, total_symbols, status,"
        " last_synced_at, error_message) VALUES (?, ?, ?, ?, ?, NULL, 0, 0, 0, ?, NULL, NULL)",
        r_rows,
    )
    conn.executemany(
        "INSERT INTO repo_groups (name, created_at) VALUES (?, ?)",
        [(n, now) for n in gnames],
    )
    conn.executemany(
        "INSERT INTO repo_group_members (group_name, repo_id) VALUES (?, ?)",
        [(gk[m["group"]], rk[m["repo_id"]]) for m in mems],
    )
    conn.executemany(
        "INSERT INTO repo_dependencies (repo_id, depends_on_repo_id, created_at) VALUES (?, ?, ?)",
        [(rk[e["repo_id"]], rk[e["depends_on_repo_id"]], now) for e in deps],
    )


class ProjectTransferStore:
    """Consistent single-transaction project configuration export and import."""

    def __init__(
        self,
        db_path: Path,
        connect_sqlite_fn: Callable[[str], sqlite3.Connection] | None = None,
    ) -> None:
        self.db_path = db_path
        self._connect_sqlite_fn = connect_sqlite_fn

    def _open_connection(self) -> sqlite3.Connection:
        return (self._connect_sqlite_fn or sqlite3.connect)(str(self.db_path))

    def _configuration_snapshot(self, conn: sqlite3.Connection) -> CatalogConfiguration:
        rows = conn.execute(
            "SELECT repo_id, name, source_type, url_or_path, branch FROM repositories"
        ).fetchall()
        raw_groups, raw_edges = _load_raw_relations(conn, {row[0] for row in rows})
        r_cfg = [dict(zip(REPOSITORY_FIELDS, r, strict=True)) for r in rows]
        g_cfg = [{"name": n, "members": m} for n, m in raw_groups.items()]
        d_cfg = [{"repo_id": r, "depends_on_repo_id": t} for r, t in raw_edges]
        doc = normalize_project_document(
            {
                "version": 1,
                "repositories": r_cfg,
                "groups": g_cfg,
                "dependencies": d_cfg,
            }
        )
        keys = {_transfer_id(row[0], "catalog.repo_id"): row[0] for row in rows}
        gkeys = {_transfer_text(n, "catalog.group.name"): n for n in raw_groups}
        _validate_configuration_relations(doc, set(keys), _dep_edges(doc))
        return CatalogConfiguration(doc, keys, gkeys)

    def _plan_project_import(
        self, doc: ProjectDocument, cat: CatalogConfiguration
    ) -> TransferSummary:
        existing = {r["repo_id"]: r for r in cat.document["repositories"]}
        groups = {g["name"]: set(g["members"]) for g in cat.document["groups"]}
        edges, in_edges = _dep_edges(cat.document), _dep_edges(doc)
        all_ids = set(existing) | {r["repo_id"] for r in doc["repositories"]}
        _validate_configuration_relations(doc, all_ids, edges | in_edges)
        new_ids, unchanged, conflicts = _classify_repositories(
            doc["repositories"], existing
        )
        new_groups = [g["name"] for g in doc["groups"] if g["name"] not in groups]
        mems: list[MembershipEntry] = [
            {"group": g["name"], "repo_id": rid}
            for g in doc["groups"]
            for rid in g["members"]
            if rid not in groups.get(g["name"], set())
        ]
        deps: list[DependencyConfig] = [
            {"repo_id": r, "depends_on_repo_id": t} for r, t in sorted(in_edges - edges)
        ]
        warnings: list[TransferWarning] = [
            {"repo_id": r["repo_id"], "code": "local_path_machine_specific"}
            for r in doc["repositories"]
            if r["source_type"] == "local"
        ]
        return {
            "can_import": not conflicts,
            "additions": {
                "repositories": {"count": len(new_ids), "ids": new_ids},
                "groups": {"count": len(new_groups), "names": new_groups},
                "memberships": {"count": len(mems), "entries": mems},
                "dependencies": {"count": len(deps), "entries": deps},
            },
            "unchanged_repositories": unchanged,
            "conflicts": conflicts,
            "warnings": warnings,
        }

    def export_projects(self) -> bytes:
        """Export normalized repository configuration inside one read transaction."""
        with contextlib.closing(self._open_connection()) as conn, conn:
            conn.execute("BEGIN")
            doc = self._configuration_snapshot(conn).document
        body = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(body) > PROJECT_FILE_LIMIT:
            raise TransferValidationError(
                f"Export exceeds the {PROJECT_FILE_LIMIT}-byte file limit."
            )
        return body

    def preview_project_import(self, value: Any) -> TransferSummary:
        """Dry-run a project configuration import without writing catalog state."""
        doc = normalize_project_document(value)
        with contextlib.closing(self._open_connection()) as conn, conn:
            conn.execute("BEGIN")
            return self._plan_project_import(doc, self._configuration_snapshot(conn))

    def import_projects(self, value: Any) -> TransferSummary:
        """Apply insert-only project configuration changes in one transaction."""
        doc = normalize_project_document(value)
        with contextlib.closing(self._open_connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cat = self._configuration_snapshot(conn)
            summary = self._plan_project_import(doc, cat)
            if not summary["can_import"]:
                raise TransferConflictError(summary)
            _insert_imported_entities(conn, doc, summary, cat)
            return summary
