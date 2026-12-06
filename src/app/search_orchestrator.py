"""Search execution, session/MMR orchestration, symbol info, and repo-map builders."""

from dataclasses import dataclass, replace
from enum import Enum
from typing import Any

from ..models.schema import SearchResult
from ..retriever.context_packager import compute_ppr_repo_map, fold_and_budget_results
from ..retriever.session_state import mmr_select


@dataclass(frozen=True)
class SearchOptions:
    """Parameters controlling repository scope, session state, MMR, and budgeting."""

    repo_ids: list[str] | None = None
    groups: list[str] | None = None
    expand: str | Enum | None = "none"
    expand_depth: int = 1
    top_k: int = 8
    session_id: str | None = None
    diversify: bool = False
    token_budget: int | None = None
    rerank: bool | None = None


def _normalize_top_k(top_k: Any, default: int = 8) -> int:
    """Coerce *top_k* to a positive integer, falling back to *default*."""
    try:
        val = int(top_k) if top_k is not None else default
    except (ValueError, TypeError):
        return default
    return val if val > 0 else default


def _safe_get_body_vectors(vector_store: Any, chunk_ids: list[str]) -> dict[str, Any]:
    """Fetch stored body vectors safely, returning an empty mapping on failure."""
    try:
        vecs = vector_store.get_body_vectors(chunk_ids)
        return vecs if isinstance(vecs, dict) else {}
    except Exception:
        return {}


def _build_retriever_kwargs(
    query: str, scope: Any, top_k: int, rerank: bool | None
) -> dict[str, Any]:
    """Assemble keyword arguments for HybridRetriever.search."""
    kwargs: dict[str, Any] = {
        "query": query,
        "repo_ids": scope.all_repo_ids,
        "expanded_repos": scope.expanded,
        "top_k": top_k,
    }
    if rerank is not None:
        kwargs["rerank"] = bool(rerank)
    return kwargs


def _select_unseen_results(
    service: Any,
    unseen_pool: list[SearchResult],
    remaining_slots: int,
    use_diversify: bool,
) -> list[SearchResult]:
    """Select unseen results using MMR diversification when enabled."""
    if use_diversify and unseen_pool and remaining_slots > 0:
        body_vecs = _safe_get_body_vectors(
            service.vector_store, [r.chunk.chunk_id for r in unseen_pool]
        )
        return mmr_select(
            unseen_pool, body_vecs, top_k=remaining_slots, lambda_param=0.75
        )
    return unseen_pool[:remaining_slots]


def _apply_session_state(
    service: Any,
    candidates: list[SearchResult],
    top_k: int,
    session_id: str,
    options: SearchOptions,
) -> list[SearchResult]:
    """Partition session seen/unseen hits, diversify, budget, and record deliveries."""
    is_seen_flags = [
        service.session_store.is_seen(session_id, r.chunk.chunk_id, r.chunk.raw_content)
        for r in candidates
    ]
    seen_in_top = [
        replace(r, already_seen_in_session=True)
        for r, seen in zip(candidates[:top_k], is_seen_flags[:top_k], strict=True)
        if seen
    ]
    unseen_pool = [
        r for r, seen in zip(candidates, is_seen_flags, strict=True) if not seen
    ]
    if len(seen_in_top) >= top_k and unseen_pool and top_k >= 2:
        seen_in_top = seen_in_top[: top_k - 1]
    remaining_slots = max(0, top_k - len(seen_in_top))

    chosen_unseen = _select_unseen_results(
        service, unseen_pool, remaining_slots, bool(options.diversify)
    )
    orig_raw_by_id = {r.chunk.chunk_id: r.chunk.raw_content for r in chosen_unseen}
    results: list[SearchResult] = list(seen_in_top) + list(chosen_unseen)
    if options.token_budget is not None:
        results = fold_and_budget_results(results, token_budget=options.token_budget)

    delivered_unseen = [
        (r.chunk.chunk_id, orig_raw_by_id.get(r.chunk.chunk_id, r.chunk.raw_content))
        for r in results
        if not r.already_seen_in_session
    ]
    service.session_store.mark_seen(session_id, delivered_unseen)
    return results


def _select_stateless_results(
    service: Any, candidates: list[SearchResult], top_k: int, options: SearchOptions
) -> list[SearchResult]:
    """Apply optional MMR diversification and token budgeting without session state."""
    if options.diversify:
        body_vecs = _safe_get_body_vectors(
            service.vector_store, [r.chunk.chunk_id for r in candidates]
        )
        results = mmr_select(candidates, body_vecs, top_k=top_k, lambda_param=0.75)
    else:
        results = list(candidates[:top_k])

    if options.token_budget is not None:
        results = fold_and_budget_results(results, token_budget=options.token_budget)
    return results


def execute_search(
    service: Any, query: str, options: SearchOptions
) -> list[SearchResult]:
    """Resolve scope, ensure dense index freshness, retrieve, and post-process hits."""
    top_k_int = _normalize_top_k(options.top_k)
    scope = service.resolve_scope(
        repo_ids=options.repo_ids,
        groups=options.groups,
        expand=options.expand,
        expand_depth=options.expand_depth,
    )
    if scope.is_empty:
        return []

    session_id_clean = (
        options.session_id.strip()
        if isinstance(options.session_id, str) and options.session_id.strip()
        else None
    )
    use_diversify = bool(options.diversify)
    use_budget = options.token_budget is not None

    service.ensure_dense_index_current()

    if session_id_clean is None and not use_diversify and not use_budget:
        retriever_kwargs = _build_retriever_kwargs(
            query, scope, top_k_int, options.rerank
        )
        with service.embedding_session("search"):
            return service.retriever.search(**retriever_kwargs)

    pool_k = (
        min(max(top_k_int * 3, top_k_int + 12), 48)
        if (session_id_clean is not None or use_diversify)
        else top_k_int
    )
    pool_kwargs = _build_retriever_kwargs(query, scope, pool_k, options.rerank)
    with service.embedding_session("search"):
        candidates = service.retriever.search(**pool_kwargs)

    if not candidates:
        return []
    if session_id_clean is not None:
        return _apply_session_state(
            service, candidates, top_k_int, session_id_clean, options
        )
    return _select_stateless_results(service, candidates, top_k_int, options)


def _callee_dedup_key(repo_id: str, callee: dict[str, Any]) -> tuple[Any, ...]:
    """Build deduplication key for a graph callee edge record."""
    return (
        repo_id,
        callee.get("target_symbol"),
        callee.get("target_repo"),
        callee.get("target_file"),
        callee.get("edge_type"),
        callee.get("line_number"),
    )


def _gather_callees_from_defs(
    graph_store: Any, defs: list[Any]
) -> list[dict[str, Any]]:
    """Collect and deduplicate callees across resolved symbol definitions."""
    seen_pairs: set[tuple[str, str]] = set()
    seen_callees: set[tuple[Any, ...]] = set()
    callees: list[dict[str, Any]] = []
    for sym_def in defs:
        pair = (sym_def.name, sym_def.repo_id)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        for callee in graph_store.get_callees(sym_def.name, sym_def.repo_id):
            key = _callee_dedup_key(sym_def.repo_id, callee)
            if key not in seen_callees:
                seen_callees.add(key)
                callees.append(callee)
    return callees


def _resolve_callees(
    graph_store: Any, symbol_name: str, repo_id: str | None, defs: list[Any]
) -> list[dict[str, Any]]:
    """Resolve callees for *symbol_name* with definition fallback."""
    if repo_id:
        callees = graph_store.get_callees(symbol_name, repo_id)
        if not callees and defs:
            return _gather_callees_from_defs(graph_store, defs)
        return callees
    if defs:
        return _gather_callees_from_defs(graph_store, defs)
    return graph_store.get_callees(symbol_name, None)


def _safe_co_changed_neighbors(
    get_co: Any, repo_id: str, file_path: str
) -> list[dict[str, Any]]:
    """Fetch co-changed neighbors for one file safely."""
    try:
        neighbors = get_co(repo_id, file_path, limit=5)
    except Exception:
        return []
    if not isinstance(neighbors, list):
        return []
    return [
        item
        for item in neighbors
        if isinstance(item, dict) and str(item.get("file_path", ""))
    ]


def _collect_co_changed_files(
    graph_store: Any, defs: list[Any]
) -> list[dict[str, Any]]:
    """Aggregate, deduplicate, and rank top 5 co-changed files across definitions."""
    get_co = getattr(graph_store, "get_co_changed_files", None)
    if not callable(get_co) or not defs:
        return []

    seen_def_files: set[tuple[str, str]] = set()
    seen_targets: set[tuple[str, str]] = set()
    co_changed_files: list[dict[str, Any]] = []
    for sym_def in defs:
        def_key = (sym_def.repo_id, sym_def.file_path)
        if def_key in seen_def_files:
            continue
        seen_def_files.add(def_key)
        for item in _safe_co_changed_neighbors(
            get_co, sym_def.repo_id, sym_def.file_path
        ):
            target_key = (str(item.get("repo_id", "")), str(item.get("file_path", "")))
            if target_key not in seen_targets:
                seen_targets.add(target_key)
                co_changed_files.append(item)

    co_changed_files.sort(
        key=lambda item: (
            -int(item.get("co_change_count", 0)),
            -float(item.get("coupling_strength", 0.0)),
            -int(item.get("last_co_changed_at", 0)),
            str(item.get("repo_id", "")),
            str(item.get("file_path", "")),
        )
    )
    return co_changed_files[:5]


def build_symbol_info(
    graph_store: Any, symbol_name: str, repo_id: str | None = None
) -> dict[str, Any]:
    """Assemble symbol definitions, callers, callees, and co-changed files."""
    defs = graph_store.get_symbol_definition(symbol_name, repo_id)
    callers = graph_store.get_callers(symbol_name, repo_id)
    callees = _resolve_callees(graph_store, symbol_name, repo_id, defs)
    co_changed_files = _collect_co_changed_files(graph_store, defs)
    return {
        "symbol_name": symbol_name,
        "definitions": [d.to_dict() for d in defs],
        "callers": callers,
        "callees": callees,
        "co_changed_files": co_changed_files,
    }


def _normalize_budget(token_budget: Any) -> int:
    """Coerce *token_budget* to a positive integer defaulting to 2000."""
    try:
        budget_val = int(token_budget) if token_budget is not None else 2000
    except (TypeError, ValueError):
        return 2000
    return budget_val if budget_val > 0 else 2000


def build_repo_map(
    service: Any,
    query: str | None = None,
    repo_ids: list[str] | None = None,
    groups: list[str] | None = None,
    token_budget: int = 2000,
) -> dict[str, Any]:
    """Generate a query-seeded PPR repository map without activating embeddings."""
    scoped_ids: list[str] | None = None
    if repo_ids is not None or groups:
        scope = service.resolve_scope(repo_ids=repo_ids, groups=groups)
        if scope.is_empty:
            return {
                "repo_map": "",
                "repos": [],
                "query": query,
                "token_budget": _normalize_budget(token_budget),
                "estimated_tokens": 0,
                "total_symbols": 0,
                "included_symbols": 0,
                "seeded": False,
            }
        scoped_ids = scope.all_repo_ids
    return compute_ppr_repo_map(
        service.graph_store, query=query, repo_ids=scoped_ids, token_budget=token_budget
    )
