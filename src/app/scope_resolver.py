"""Repository identifier matching and dependency-graph scope resolution."""

import collections
from enum import Enum
from typing import Any

from ..ingestion.repo_manager import RepositoryOperationError
from ..models.schema import (
    ExpandedRepo,
    RelationDirection,
    Repository,
    ResolvedScope,
)


def _matches_repo_url(inp_clean: str, repo: Repository) -> bool:
    """Return True if *inp_clean* matches *repo*'s URL/path or trailing repo ID."""
    url = repo.url_or_path
    return bool(
        url
        and (inp_clean in url or url in inp_clean or inp_clean.endswith(repo.repo_id))
    )


def _match_repo_input(inp_clean: str, all_repos: list[Repository]) -> str:
    """Resolve one cleaned repository query using exact-before-fuzzy precedence."""
    low = inp_clean.lower()
    matchers = (
        lambda r: r.repo_id == inp_clean,
        lambda r: r.repo_id.lower() == low,
        lambda r: bool(r.name and r.name.lower() == low),
        lambda r: _matches_repo_url(inp_clean, r),
        lambda r: low in r.repo_id.lower() or r.repo_id.lower() in low,
    )
    for predicate in matchers:
        for repo in all_repos:
            if predicate(repo):
                return repo.repo_id
    return inp_clean


def resolve_repo_ids(
    repo_manager: Any, repo_inputs: list[str] | None
) -> list[str] | None:
    """Resolve repository slugs, names, or URLs to registered repository IDs."""
    if not repo_inputs:
        return None
    all_repos = repo_manager.list_repos()
    resolved = [
        _match_repo_input(inp.strip().rstrip("/"), all_repos) for inp in repo_inputs
    ]
    return list(dict.fromkeys(resolved))


def resolve_operation_repository(repo_manager: Any, repo_id: str) -> Repository:
    """Resolve *repo_id* to a registered Repository or raise not-found error."""
    if not isinstance(repo_id, str) or not repo_id.strip():
        raise RepositoryOperationError("repository_not_found")
    repo = repo_manager.get_repo(repo_id)
    if repo is None:
        resolved = resolve_repo_ids(repo_manager, [repo_id])
        repo = repo_manager.get_repo(resolved[0]) if resolved else None
    if repo is None:
        raise RepositoryOperationError("repository_not_found", repo_id=repo_id)
    return repo


def _append_existing_repos(
    repo_manager: Any,
    candidate_ids: list[str],
    primary_repos: list[str],
    seen: set[str],
) -> None:
    """Append verified repository IDs into *primary_repos* preserving order."""
    for rid in candidate_ids:
        if rid not in seen and repo_manager.get_repo(rid):
            seen.add(rid)
            primary_repos.append(rid)


def _collect_primary_repos(
    repo_manager: Any,
    repo_ids: list[str] | None,
    groups: list[str] | None,
) -> list[str]:
    """Union explicit repository selections with named group member lists."""
    primary_repos: list[str] = []
    seen: set[str] = set()

    if repo_ids is not None:
        resolved_explicit = resolve_repo_ids(repo_manager, repo_ids) or []
        _append_existing_repos(repo_manager, resolved_explicit, primary_repos, seen)

    if groups:
        for group_name in groups:
            clean_group = group_name.strip()
            if not clean_group:
                continue
            members = repo_manager.get_group_members(clean_group)
            _append_existing_repos(repo_manager, members, primary_repos, seen)

    return primary_repos


def _parse_expand_direction(expand: str | Enum | None) -> RelationDirection:
    """Normalize an expansion mode string or Enum into RelationDirection."""
    if not expand:
        return RelationDirection.NONE
    raw = expand.value if isinstance(expand, Enum) else str(expand)
    expand_str = str(raw).lower().strip()
    if expand_str in ("none", ""):
        return RelationDirection.NONE
    try:
        return RelationDirection(expand_str)
    except ValueError:
        return RelationDirection.NONE


def _expand_neighbors(
    repo_manager: Any,
    curr_id: str,
    direction: RelationDirection,
) -> list[tuple[str, RelationDirection]]:
    """Return directed dependency neighbors for *curr_id* under *direction*."""
    neighbors: list[tuple[str, RelationDirection]] = []
    if direction in (RelationDirection.UPSTREAM, RelationDirection.BOTH):
        neighbors.extend(
            (dep, RelationDirection.UPSTREAM)
            for dep in repo_manager.get_dependencies(curr_id)
        )
    if direction in (RelationDirection.DOWNSTREAM, RelationDirection.BOTH):
        neighbors.extend(
            (dep, RelationDirection.DOWNSTREAM)
            for dep in repo_manager.get_dependents(curr_id)
        )
    return neighbors


def _traverse_scope_graph(
    repo_manager: Any,
    primary_repos: list[str],
    direction: RelationDirection,
    expand_depth: int,
) -> dict[str, ExpandedRepo]:
    """Perform bounded BFS over repository dependencies up to *expand_depth*."""
    visited: set[str] = set(primary_repos)
    expanded_map: dict[str, ExpandedRepo] = {}
    queue: collections.deque[tuple[str, int]] = collections.deque(
        (rid, 0) for rid in primary_repos
    )

    while queue:
        curr_id, curr_hop = queue.popleft()
        if curr_hop >= expand_depth:
            continue
        for nxt_id, edge_dir in _expand_neighbors(repo_manager, curr_id, direction):
            if nxt_id in visited or not repo_manager.get_repo(nxt_id):
                continue
            visited.add(nxt_id)
            eff_dir = (
                RelationDirection.BOTH
                if direction == RelationDirection.BOTH
                else edge_dir
            )
            expanded_map[nxt_id] = ExpandedRepo(
                repo_id=nxt_id, direction=eff_dir, hops=curr_hop + 1
            )
            queue.append((nxt_id, curr_hop + 1))

    return expanded_map


def resolve_scope(
    repo_manager: Any,
    repo_ids: list[str] | None = None,
    groups: list[str] | None = None,
    expand: str | Enum | None = "none",
    expand_depth: int = 1,
) -> ResolvedScope:
    """Resolve explicit repos, groups, and dependency expansion into ResolvedScope."""
    if repo_ids is None and not groups:
        return ResolvedScope(primary=None, expanded={})

    primary_repos = _collect_primary_repos(repo_manager, repo_ids, groups)
    if not primary_repos:
        return ResolvedScope(primary=[], expanded={})

    direction = _parse_expand_direction(expand)
    if expand_depth <= 0 or direction == RelationDirection.NONE:
        return ResolvedScope(primary=primary_repos, expanded={})

    expanded_map = _traverse_scope_graph(
        repo_manager, primary_repos, direction, expand_depth
    )
    return ResolvedScope(primary=primary_repos, expanded=expanded_map)
