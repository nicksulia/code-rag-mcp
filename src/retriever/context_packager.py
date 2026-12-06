"""Deterministic breadcrumbs, Personalized PageRank repo maps, and folding."""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from ..indexer.graph_store import GraphStore
from ..models.schema import CallEdge, CodeChunk, SearchResult, Symbol

_TOKEN_SUBWORD_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_CONTAINER_KINDS = frozenset({"class", "struct", "interface", "rego_package"})
_PRIORITY_KINDS = frozenset({"class", "interface", "struct", "api_endpoint"})


def _tokenize_identifier(text: str | None) -> list[str]:
    if not text:
        return []
    tokens: list[str] = []
    for word in re.findall(r"[A-Za-z0-9_]+", text):
        tokens.append(word.lower())
        subparts = _TOKEN_SUBWORD_RE.findall(word)
        if len(subparts) > 1:
            tokens.extend(p.lower() for p in subparts)
        if "_" in word:
            tokens.extend(p.lower() for p in word.split("_") if p)
    return list(dict.fromkeys(tokens))


def _edge_neighbor_name(chunk: CodeChunk, edge: CallEdge) -> str | None:
    if chunk.symbol_name and edge.source_symbol == chunk.symbol_name:
        return edge.target_symbol
    if chunk.symbol_name and edge.target_symbol == chunk.symbol_name:
        return edge.source_symbol
    return (
        edge.target_symbol
        if chunk.start_line <= edge.line_number <= chunk.end_line
        else None
    )


def _collect_chunk_neighbors(
    chunk: CodeChunk,
    file_symbols: Sequence[Symbol] | None,
    file_edges: Sequence[CallEdge] | None,
    neighbor_limit: int,
) -> list[str]:
    self_names = {n for n in (chunk.symbol_name, chunk.parent_symbol) if n}
    cands = [_edge_neighbor_name(chunk, e) for e in (file_edges or ())] + [
        s.name for s in (file_symbols or ())
    ]
    neighbors: list[str] = []
    seen: set[str] = set()
    for raw in cands:
        clean = raw.strip() if raw else ""
        bad = clean in self_names or clean in seen or re.match(r"^line_\d+$", clean)
        if clean and not bad:
            seen.add(clean)
            neighbors.append(clean)
            if len(neighbors) >= max(1, neighbor_limit):
                break
    return neighbors


def build_contextual_prefix(
    chunk: CodeChunk,
    file_symbols: Sequence[Symbol] | None = None,
    file_edges: Sequence[CallEdge] | None = None,
    neighbor_limit: int = 6,
) -> str:
    """Build deterministic contextual breadcrumb prefix for `chunk`."""
    ct = chunk.chunk_type
    ctype = ct.value if hasattr(ct, "value") else str(ct)
    ctx = f"Repository: {chunk.repo_id} | File: {chunk.file_path} | Language: {chunk.language}"
    lines = [f"// [Context] {ctx}"]
    if chunk.parent_symbol and chunk.symbol_name:
        lines.append(
            f"// Scope: {chunk.parent_symbol} -> {chunk.symbol_name} ({ctype})"
        )
    elif chunk.symbol_name:
        lines.append(f"// Symbol: {chunk.symbol_name} ({ctype})")
    elif ctype != "block":
        lines.append(f"// Type: {ctype}")
    if chunk.imports and (
        clean := [i.strip() for i in chunk.imports[:4] if i and i.strip()]
    ):
        lines.append(f"// Top Imports: {', '.join(clean)}")
    if chunk.docstring and (doc := chunk.docstring.strip().replace("\n", " ")[:150]):
        lines.append(f"// Doc: {doc}")
    if neighbors := _collect_chunk_neighbors(
        chunk, file_symbols, file_edges, neighbor_limit
    ):
        lines.append(f"// Neighbors: {', '.join(neighbors)}")
    return "\n".join(lines)


def _load_graph_for_map(
    graph_store: GraphStore, repo_ids: Sequence[str] | None
) -> tuple[list[Symbol], list[tuple[str, str, str, str | None, str, str]]]:
    """Load persisted symbols and edges via `graph_store.load_symbols_and_edges`."""
    return graph_store.load_symbols_and_edges(repo_ids)


def render_repo_map(buckets: dict[str, dict[str, list[str]]]) -> str:
    """Render repo -> file -> symbol lines cleanly."""
    parts: list[str] = []
    for repo_id, files_map in buckets.items():
        parts.append(f"# Repo: {repo_id}")
        for file_path, sym_lines in files_map.items():
            parts.append(f"## {file_path}")
            parts.extend(sym_lines)
    return "\n".join(parts)


@dataclass
class _PPRGraph:
    symbols: list[Symbol]
    adj: list[dict[int, float]]
    in_deg: list[int]
    out_deg: list[int]
    rel_hints: list[list[str]]

    def add_link(self, u: int, v: int, fwd_w: float, rev_w: float) -> None:
        if u != v:
            self.adj[u][v] = self.adj[u].get(v, 0.0) + fwd_w
            self.adj[v][u] = self.adj[v].get(u, 0.0) + rev_w
            self.out_deg[u] += 1
            self.in_deg[v] += 1


def _link_single_file(graph: _PPRGraph, idxs: list[int]) -> None:
    syms = graph.symbols
    containers = {syms[i].name: i for i in idxs if syms[i].kind in _CONTAINER_KINDS}
    endpoints = [i for i in idxs if syms[i].kind == "api_endpoint"]
    callables = [i for i in idxs if syms[i].kind in ("function", "method")]
    for i in idxs:
        if (p_name := syms[i].parent_symbol) and p_name in containers:
            graph.add_link(containers[p_name], i, 0.6, 0.6)
    for ep_i in endpoints:
        ep_line = syms[ep_i].line_number
        for fn_i in callables:
            if ep_line <= syms[fn_i].line_number <= ep_line + 8:
                graph.add_link(ep_i, fn_i, 1.0, 0.9)
                break


def _connect_edge_nodes(
    graph: _PPRGraph, src_idxs: list[int], dst_idxs: list[int], target_sym: str
) -> None:
    for u in src_idxs:
        hints = graph.rel_hints[u]
        if target_sym not in hints and len(hints) < 3:
            hints.append(target_sym)
        for v in dst_idxs:
            graph.add_link(u, v, 1.0, 0.65)


def _link_call_edges(
    graph: _PPRGraph,
    edge_rows: Sequence[tuple[str, str, str, str | None, str, str]],
    by_rn: dict[tuple[str, str], list[int]],
    by_n: dict[str, list[int]],
) -> None:
    for sr, _, ss, tr, ts, _ in edge_rows:
        if src := by_rn.get((sr, ss), []):
            dst = (
                by_rn.get((tr, ts), [])
                if tr
                else (by_rn.get((sr, ts), []) or by_n.get(ts, []))
            )
            _connect_edge_nodes(graph, src, dst, ts)


def _build_file_graph(
    symbols: list[Symbol],
    edge_rows: Sequence[tuple[str, str, str, str | None, str, str]],
) -> _PPRGraph:
    n = len(symbols)
    by_rn: dict[tuple[str, str], list[int]] = {}
    by_n: dict[str, list[int]] = {}
    by_rf: dict[tuple[str, str], list[int]] = {}
    for idx, sym in enumerate(symbols):
        by_rn.setdefault((sym.repo_id, sym.name), []).append(idx)
        by_n.setdefault(sym.name, []).append(idx)
        if sym.parent_symbol:
            qual = f"{sym.parent_symbol}.{sym.name}"
            by_rn.setdefault((sym.repo_id, qual), []).append(idx)
            by_n.setdefault(qual, []).append(idx)
        by_rf.setdefault((sym.repo_id, sym.file_path), []).append(idx)
    graph = _PPRGraph(
        symbols, [{} for _ in range(n)], [0] * n, [0] * n, [[] for _ in range(n)]
    )
    for idxs in by_rf.values():
        _link_single_file(graph, idxs)
    _link_call_edges(graph, edge_rows, by_rn, by_n)
    return graph


def _score_symbol_seed(sym: Symbol, q_lower: str, q_tokens: set[str]) -> float:
    score = 0.0
    s_lower = sym.name.lower()
    qual_lower = (
        f"{sym.parent_symbol}.{sym.name}".lower() if sym.parent_symbol else s_lower
    )
    if q_lower and q_lower in (s_lower, qual_lower):
        score += 6.0
    fields = (
        (3.0, sym.name),
        (1.5, sym.parent_symbol),
        (1.5, sym.file_path),
        (1.0, sym.signature),
        (0.5, sym.docstring),
    )
    for w, text in fields:
        if text:
            score += w * len(q_tokens & set(_tokenize_identifier(text)))
    return score * 1.15 if (score > 0.0 and sym.kind in _PRIORITY_KINDS) else score


def _compute_seed_weights(
    graph: _PPRGraph, query: str | None
) -> tuple[list[float], bool]:
    n = len(graph.symbols)
    q_str = (query or "").strip()
    q_tokens = set(_tokenize_identifier(q_str))
    q_low = q_str.lower()
    seeds = (
        [_score_symbol_seed(s, q_low, q_tokens) for s in graph.symbols]
        if q_tokens
        else [0.0] * n
    )
    if (total := sum(seeds)) > 0.0:
        return [s / total for s in seeds], True
    priors = [
        1.0
        + graph.out_deg[i]
        + 1.5 * graph.in_deg[i]
        + (1.0 if graph.symbols[i].kind in _PRIORITY_KINDS else 0.0)
        for i in range(n)
    ]
    total_prior = sum(priors) or 1.0
    return [val / total_prior for val in priors], False


def _run_ppr_iterations(
    adj: list[dict[int, float]], p: list[float], alpha: float, max_iterations: int
) -> list[float]:
    out_sums = [sum(nbrs.values()) for nbrs in adj]
    rank = list(p)
    for _ in range(max(1, max_iterations)):
        next_rank = [(1.0 - alpha) * p_i for p_i in p]
        dangling = 0.0
        for u, out_w in enumerate(out_sums):
            if out_w <= 0.0:
                dangling += rank[u]
                continue
            scale = alpha * rank[u] / out_w
            for v, w in adj[u].items():
                next_rank[v] += scale * w
        if dangling > 0.0:
            d_alpha = alpha * dangling
            for i, p_i in enumerate(p):
                next_rank[i] += d_alpha * p_i
        rank = next_rank
    return rank


def _format_symbol_line(sym: Symbol, hints: list[str]) -> str:
    qual = f"{sym.parent_symbol}.{sym.name}" if sym.parent_symbol else sym.name
    sig = (sym.signature or "").strip().replace("\n", " ")
    if len(sig) > 72:
        sig = sig[:69] + "..."
    hint_suffix = f" -> [{', '.join(hints)}]" if hints else ""
    sig_part = f": {sig}" if sig and sig != qual else ""
    return f"  L{sym.line_number} {sym.kind} {qual}{sig_part}{hint_suffix}"


def _entry_char_cost(
    buckets: dict[str, dict[str, list[str]]], sym: Symbol, line: str, used: int
) -> int:
    sep = 1 if used > 0 else 0
    cost = len(line) + sep
    if sym.repo_id not in buckets:
        return cost + len(sym.repo_id) + 8 + sep + len(sym.file_path) + 4
    return cost + (
        len(sym.file_path) + 4 if sym.file_path not in buckets[sym.repo_id] else 0
    )


def _select_top_symbols(
    graph: _PPRGraph, rank: list[float], max_chars: int
) -> tuple[dict[str, dict[str, list[str]]], int]:
    syms = graph.symbols
    ranked = sorted(
        (-rank[i], s.repo_id, s.file_path, s.line_number, i) for i, s in enumerate(syms)
    )
    buckets: dict[str, dict[str, list[str]]] = {}
    used, included = 0, 0
    for _, _, _, _, idx in ranked:
        sym = syms[idx]
        line = _format_symbol_line(sym, graph.rel_hints[idx])
        cost = _entry_char_cost(buckets, sym, line, used)
        over = used + cost > max_chars
        if over and included > 0:
            break
        buckets.setdefault(sym.repo_id, {}).setdefault(sym.file_path, []).append(line)
        used += cost
        included += 1
        if over:
            break
    return buckets, included


def _format_repo_map_lines(
    buckets: dict[str, dict[str, list[str]]], max_chars: int
) -> str:
    rendered = render_repo_map(buckets)
    if len(rendered) > max_chars:
        suffix = "..." if max_chars >= 3 else ""
        return (rendered[: max(0, max_chars - 3)].rstrip() + suffix)[:max_chars]
    return rendered


def compute_ppr_repo_map(
    graph_store: GraphStore,
    query: str | None = None,
    repo_ids: Sequence[str] | None = None,
    token_budget: int = 2000,
    **ppr_options: float,
) -> dict[str, Any]:
    """Run Personalized PageRank over persisted symbols and render a repo map."""
    alpha = float(ppr_options.pop("alpha", 0.85))
    max_iters = int(ppr_options.pop("max_iterations", 20))
    if ppr_options:
        raise TypeError(f"Unexpected keyword argument(s): {', '.join(ppr_options)}")
    try:
        budget = int(token_budget) if token_budget is not None else 2000
    except (TypeError, ValueError):
        budget = 2000
    budget = budget if budget > 0 else 2000
    symbols, edge_rows = _load_graph_for_map(graph_store, repo_ids)
    repo_map, repos, included, seeded = "", sorted(set(repo_ids or ())), 0, False
    if symbols:
        graph = _build_file_graph(symbols, edge_rows)
        p, seeded = _compute_seed_weights(graph, query)
        rank = _run_ppr_iterations(graph.adj, p, alpha, max_iters)
        buckets, included = _select_top_symbols(graph, rank, budget * 4)
        repo_map = _format_repo_map_lines(buckets, budget * 4)
        repos = sorted(buckets)
    return {
        "repo_map": repo_map,
        "repos": repos,
        "query": query,
        "token_budget": budget,
        "estimated_tokens": (len(repo_map) + 3) // 4 if repo_map else 0,
        "total_symbols": len(symbols),
        "included_symbols": included,
        "seeded": seeded,
    }


def _dedup_dicts(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if (key := json.dumps(item, sort_keys=True)) not in seen:
            seen.add(key)
            out.append(item)
    return out


def _merge_two_chunks(prev: SearchResult, nxt: SearchResult) -> SearchResult:
    c1, c2 = prev.chunk, nxt.chunk
    l1, l2 = c1.raw_content.splitlines(), c2.raw_content.splitlines()
    ext = c2.end_line > c1.end_line
    ov = max(0, c1.end_line - c2.start_line + 1)
    tail = l2[ov:] if c2.start_line <= c1.end_line else l2
    merged_raw = "\n".join(l1 + tail) if ext else c1.raw_content
    enriched = (
        f"{c1.enriched_content}\n{c2.raw_content}" if ext else c1.enriched_content
    )
    chunk = replace(
        c1,
        start_line=min(c1.start_line, c2.start_line),
        end_line=max(c1.end_line, c2.end_line),
        raw_content=merged_raw,
        enriched_content=enriched,
        symbol_name=c1.symbol_name or c2.symbol_name,
        imports=list(dict.fromkeys([*c1.imports, *c2.imports])),
    )
    dv = [r for r in (prev.dense_rank, nxt.dense_rank) if r is not None]
    sv = [r for r in (prev.sparse_rank, nxt.sparse_rank) if r is not None]
    return replace(
        prev,
        chunk=chunk,
        score=max(prev.score, nxt.score),
        dense_rank=min(dv) if dv else None,
        sparse_rank=min(sv) if sv else None,
        matched_terms=list(dict.fromkeys([*prev.matched_terms, *nxt.matched_terms])),
        related_callers=_dedup_dicts([*prev.related_callers, *nxt.related_callers]),
        related_callees=_dedup_dicts([*prev.related_callees, *nxt.related_callees]),
        co_changed_files=prev.co_changed_files or nxt.co_changed_files,
    )


def _fold_contiguous_results(results: Sequence[SearchResult]) -> list[SearchResult]:
    if len(results) <= 1:
        return list(results)
    groups: dict[tuple[str, str], list[tuple[int, SearchResult]]] = {}
    folded: list[tuple[int, SearchResult]] = []
    for idx, res in enumerate(results):
        if getattr(res, "already_seen_in_session", False):
            folded.append((idx, res))
        else:
            key = (res.chunk.repo_id, res.chunk.file_path)
            groups.setdefault(key, []).append((idx, res))
    for items in groups.values():
        ordered = sorted(
            items, key=lambda p: (p[1].chunk.start_line, p[1].chunk.end_line, p[0])
        )
        c_idx, c_res = ordered[0]
        for n_idx, n_res in ordered[1:]:
            if n_res.chunk.start_line <= c_res.chunk.end_line + 3:
                c_res, c_idx = _merge_two_chunks(c_res, n_res), min(c_idx, n_idx)
            else:
                folded.append((c_idx, c_res))
                c_idx, c_res = n_idx, n_res
        folded.append((c_idx, c_res))
    folded.sort(key=lambda pair: pair[0])
    return [res for _, res in folded]


def _binary_search_trim(
    result: SearchResult,
    seq: Sequence[str],
    sep_and_suffix: tuple[str, str],
    max_chars: int,
) -> SearchResult | None:
    sep, suffix = sep_and_suffix
    lo, hi, best = 0, len(seq), None
    while lo <= hi:
        mid = (lo + hi) // 2
        suf = suffix if mid < len(seq) else ""
        text = "" if mid == 0 else sep.join(seq[:mid]) + suf
        cand = replace(result, chunk=replace(result.chunk, raw_content=text))
        if len(json.dumps(cand.to_dict(), separators=(",", ":"))) <= max_chars:
            best, lo = cand, mid + 1
        else:
            hi = mid - 1
    return best


def _trim_result_to_chars(
    result: SearchResult, max_item_chars: int
) -> SearchResult | None:
    if len(json.dumps(result.to_dict(), separators=(",", ":"))) <= max_item_chars:
        return result
    if getattr(result, "already_seen_in_session", False):
        return None
    raw = result.chunk.raw_content
    lines = raw.splitlines()
    best = _binary_search_trim(result, lines, ("\n", "\n..."), max_item_chars)
    if best is not None and (best.chunk.raw_content or not lines):
        return best
    best = _binary_search_trim(result, raw, ("", "..."), max_item_chars)
    return best if best is not None and best.chunk.raw_content else None


def fold_and_budget_results(
    results: Sequence[SearchResult], token_budget: int | None = None
) -> list[SearchResult]:
    """Fold contiguous same-file chunks and pack results to `token_budget`."""
    if not results:
        return []
    folded = _fold_contiguous_results(results)
    try:
        budget = int(token_budget) if token_budget is not None else 0
    except (TypeError, ValueError):
        budget = 0
    if budget <= 0:
        return folded
    char_budget, packed, used = max(32, budget * 4 - 16), [], 0
    for res in folded:
        sep = 1 if packed else 0
        item_len = len(json.dumps(res.to_dict(), separators=(",", ":"))) + sep
        if used + item_len <= char_budget:
            packed.append(res)
            used += item_len
            continue
        rem = char_budget - used - sep
        if rem >= 80 and (trimmed := _trim_result_to_chars(res, rem)) is not None:
            packed.append(trimmed)
        break
    return packed
