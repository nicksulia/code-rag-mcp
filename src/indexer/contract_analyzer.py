"""Cross-repository contract linkage and impact graph traversal."""

import collections
import contextlib
import sqlite3
from collections.abc import Callable
from typing import Any

from ..models.routes import normalize_route_template, split_route_method
from ..models.schema import Symbol

_CONTRACT_ORDER = {"http_api": 0, "async_event": 1, "env_config": 2, "db_table": 3}
_HTTP_VERBS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})
_SYM_SQL = "SELECT repo_id, file_path, name, line_number FROM symbols WHERE kind "
_ASYNC_SQL = (
    "SELECT source_repo, source_file, source_symbol, target_symbol, line_number "
    "FROM call_edges WHERE edge_type = 'PUBLISHES_EVENT'",
    "SELECT source_repo, source_file, target_symbol, line_number "
    "FROM call_edges WHERE edge_type = 'CONSUMES_EVENT'",
)
_ENV_SQL = (
    "SELECT source_repo, source_file, source_symbol, target_symbol, line_number "
    "FROM call_edges WHERE edge_type = 'READS_ENV'",
    _SYM_SQL + "= 'env_config'",
)
_DB_SQL = (
    "SELECT source_repo, source_file, source_symbol, target_symbol, line_number "
    "FROM call_edges WHERE edge_type = 'QUERIES_TABLE'",
    _SYM_SQL + "IN ('sql_table', 'sql_view')",
)


def extract_edge_route(edge_id: str, target_symbol: str) -> tuple[str | None, str]:
    """Extract optional HTTP method and normalized route path from an edge."""
    method, norm_path = split_route_method(target_symbol)
    if method is None and edge_id and ":API_CALL:" in edge_id:
        maybe_verb = edge_id.split(":API_CALL:", 1)[1].split(":", 1)[0].upper()
        if maybe_verb in _HTTP_VERBS:
            method = maybe_verb
    return method, norm_path


def routes_template_match(path_a: str, path_b: str) -> bool:
    """Check segment-wise template compatibility when one side has `{param}`."""
    if path_a == path_b:
        return True
    segs_a = [s for s in path_a.strip("/").split("/") if s]
    segs_b = [s for s in path_b.strip("/").split("/") if s]
    if len(segs_a) != len(segs_b) or not segs_a:
        return False
    return all(
        sa == sb or "{param}" in (sa, sb)
        for sa, sb in zip(segs_a, segs_b, strict=False)
    )


def methods_compatible(cli_method: str | None, srv_method: str | None) -> bool:
    """Return True if client and server HTTP methods can match."""
    if not cli_method or not srv_method or srv_method == "ALL":
        return True
    return cli_method.upper() == srv_method.upper()


def _make_link(
    cli: tuple[str, str, str, str, int],
    srv: tuple[str, str, int],
    ctype: str,
    conf: float,
) -> dict[str, Any]:
    return {
        "client_repo": cli[0],
        "client_file": cli[1],
        "client_symbol": cli[2],
        "api_route": cli[3],
        "client_line": cli[4],
        "server_repo": srv[0],
        "server_file": srv[1],
        "server_line": srv[2],
        "contract_type": ctype,
        "confidence": round(conf, 3),
    }


def _template_http_links(
    cli: tuple[str, str, str, int],
    cm: str | None,
    cp: str,
    all_parsed: list[tuple[str | None, str, str, str, int]],
) -> list[dict[str, Any]]:
    cr, cf, cs, cl = cli
    return [
        _make_link((cr, cf, cs, sp, cl), (sr, sf, sl), "http_api", 0.78)
        for sm, sp, sr, sf, sl in all_parsed
        if sr != cr
        and methods_compatible(cm, sm)
        and ("{param}" in sp or "{param}" in cp)
        and routes_template_match(cp, sp)
    ]


def _match_single_http_call(
    call_row: tuple[str, str, str, str, str, int],
    by_path: dict[str, list[tuple[str | None, str, str, int, str]]],
    all_parsed: list[tuple[str | None, str, str, str, int]],
) -> list[dict[str, Any]]:
    eid, cr, cf, cs, ct, cl = call_row
    cm, cp = extract_edge_route(eid, ct)
    if not cp:
        return []
    exact = [
        ep
        for ep in by_path.get(cp, [])
        if ep[1] != cr and methods_compatible(cm, ep[0])
    ]
    if exact:
        hi = 1.0 if "{param}" not in cp else 0.92
        return [
            _make_link(
                (cr, cf, cs, cp, cl),
                (sr, sf, sl),
                "http_api",
                hi if (cm and sm == cm) else 0.85,
            )
            for sm, sr, sf, sl, _ in exact
        ]
    return _template_http_links((cr, cf, cs, cl), cm, cp, all_parsed)


def _pair_link(
    cli: tuple[str, str, str, str, int],
    srv: tuple[str, str, str, int],
    ctype: str,
    use_srv_and_conf: tuple[bool, float],
) -> dict[str, Any]:
    cr, cf, cs, ct, cl = cli
    sr, sf, sn, sl = srv
    route = sn if use_srv_and_conf[0] else ct
    conf = 0.95 if ct == sn else use_srv_and_conf[1]
    return _make_link((cr, cf, cs, route, cl), (sr, sf, sl), ctype, conf)


def _match_indexed(
    cursor: sqlite3.Cursor,
    ctype: str,
    sqls: tuple[str, str],
    flags: tuple[bool, bool, float],
) -> list[dict[str, Any]]:
    ci, use_srv, case_conf = flags
    by_key: dict[str, list[tuple[str, str, str, int]]] = {}
    for srv in cursor.execute(sqls[1]).fetchall():
        by_key.setdefault(srv[2].strip().lower() if ci else srv[2], []).append(srv)
    links: list[dict[str, Any]] = []
    pf = (use_srv, case_conf)
    for cr, cf, cs, ct, cl in cursor.execute(sqls[0]).fetchall():
        key = ct.strip().lower() if ci else ct
        links.extend(
            _pair_link((cr, cf, cs, ct, cl), s, ctype, pf)
            for s in by_key.get(key, ())
            if s[0] != cr
        )
    return links


class _ImpactGraph:
    def __init__(self) -> None:
        self.sym_meta: dict[tuple[str, str], Symbol] = {}
        self.syms_by_name: dict[str, list[Symbol]] = {}
        self.syms_by_file: dict[tuple[str, str], list[Symbol]] = {}
        self.endpoints_parsed: list[tuple[tuple[str | None, str], Symbol]] = []
        self.env_syms_by_name: dict[str, list[Symbol]] = {}
        self.tbl_syms_by_lower: dict[str, list[Symbol]] = {}
        self.adj: dict[
            tuple[str, str], list[tuple[tuple[str, str], dict[str, Any]]]
        ] = {}
        self.node_info: dict[tuple[str, str], dict[str, Any]] = {}

    def ensure_node(
        self,
        key: tuple[str, str],
        kind: str = "symbol",
        fp: str | None = None,
        ln: int | None = None,
    ) -> None:
        if key in self.node_info:
            return
        sym = self.sym_meta.get(key)
        repo = (
            sym.repo_id if sym else (None if key[0].startswith("contract:") else key[0])
        )
        self.node_info[key] = dict(
            id=f"{sym.repo_id}:{sym.name}" if sym else f"{key[0]}:{key[1]}",
            repo_id=repo,
            name=sym.name if sym else key[1],
            kind=sym.kind if sym else kind,
            file_path=sym.file_path if sym else fp,
            line_number=sym.line_number if sym else ln,
        )

    def add_bi_edge(
        self,
        src: tuple[tuple[str, str], str | None],
        dst: tuple[tuple[str, str], str, str | None],
        edge_type: str,
        ln: int,
    ) -> None:
        sk, sf = src
        dk, d_kind, df = dst
        self.ensure_node(sk, fp=sf, ln=ln)
        self.ensure_node(dk, kind=d_kind, fp=df)
        base = dict(
            source_repo=self.node_info[sk]["repo_id"],
            source_symbol=sk[1],
            target_repo=self.node_info[dk]["repo_id"],
            target_symbol=dk[1],
            edge_type=edge_type,
            line_number=ln,
        )
        self.adj.setdefault(sk, []).append((dk, {**base, "direction": "downstream"}))
        self.adj.setdefault(dk, []).append((sk, {**base, "direction": "upstream"}))


def _resolve_api_targets(
    graph: _ImpactGraph, eid: str, fallback_repo: str, t_sym: str
) -> list[tuple[tuple[str, str], str]]:
    cm, cp = extract_edge_route(eid, t_sym)
    if not cp:
        return [((fallback_repo, t_sym), "symbol")]
    return [
        ((ep.repo_id, ep.name), "api_endpoint")
        for (sm, sp), ep in graph.endpoints_parsed
        if methods_compatible(cm, sm) and routes_template_match(cp, sp)
    ] or [(("contract:http", cp), "api_endpoint")]


def _resolve_symbol_targets(
    graph: _ImpactGraph, sr: str, tr: str | None, t_sym: str
) -> list[tuple[tuple[str, str], str]]:
    cands = [] if tr else graph.syms_by_name.get(t_sym, [])
    chosen = [c for c in cands if c.repo_id == sr] or cands
    return [((c.repo_id, c.name), c.kind) for c in chosen] or [
        ((tr or sr, t_sym), "symbol")
    ]


def _resolve_edge_targets(
    graph: _ImpactGraph, edge: tuple[Any, ...]
) -> list[tuple[tuple[str, str], str]]:
    eid, sr, _, _, tr, _, t_sym, e_type, _ = edge
    if e_type == "CROSS_REPO_API":
        return _resolve_api_targets(graph, eid, tr or sr, t_sym)
    if e_type in ("PUBLISHES_EVENT", "CONSUMES_EVENT"):
        return [(("contract:event", t_sym.strip()), "event_contract")]
    if e_type == "READS_ENV":
        m = graph.env_syms_by_name.get(t_sym, [])
        return [((e.repo_id, e.name), "env_config") for e in m] or [
            (("contract:env", t_sym), "env_config")
        ]
    if e_type in ("QUERIES_TABLE", "SQL_FK"):
        m = graph.tbl_syms_by_lower.get(t_sym.strip().lower(), [])
        return [((t.repo_id, t.name), t.kind) for t in m] or [
            (("contract:table", t_sym), "sql_table")
        ]
    return _resolve_symbol_targets(graph, sr, tr, t_sym)


def _collect_route_seeds(
    graph: _ImpactGraph, query_str: str, add_seed: Callable[[tuple[str, str]], None]
) -> None:
    qm, qp = split_route_method(query_str)
    if "/" not in query_str or not qp:
        return
    for (sm, sp), ep in graph.endpoints_parsed:
        if methods_compatible(qm, sm) and (sp == qp or routes_template_match(qp, sp)):
            add_seed((ep.repo_id, ep.name))
    if ("contract:http", qp) in graph.node_info:
        add_seed(("contract:http", qp))


def _collect_contract_seeds(
    graph: _ImpactGraph, query_str: str, add_seed: Callable[[tuple[str, str]], None]
) -> None:
    q_low = query_str.lower()
    for key in list(graph.node_info):
        if key[1] == query_str or (
            key[0].startswith("contract:") and key[1].lower() == q_low
        ):
            add_seed(key)


class ContractAnalyzer:
    """Collaborator resolving cross-repository contracts and BFS impact paths."""

    def __init__(
        self,
        connect_fn: Callable[[], sqlite3.Connection],
        get_symbol_definition_fn: Callable[[str], list[Symbol]],
    ) -> None:
        self._connect = connect_fn
        self._get_symbol_definition = get_symbol_definition_fn

    def _match_http_api(self, cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
        endpoints = cursor.execute(_SYM_SQL + "= 'api_endpoint'").fetchall()
        by_path: dict[str, list[tuple[str | None, str, str, int, str]]] = {}
        all_parsed: list[tuple[str | None, str, str, str, int]] = []
        for sr, sf, sn, sl in endpoints:
            sm, sp = split_route_method(sn)
            if sp:
                by_path.setdefault(sp, []).append((sm, sr, sf, sl, sn))
                all_parsed.append((sm, sp, sr, sf, sl))
        calls = cursor.execute(
            "SELECT edge_id, source_repo, source_file, source_symbol, target_symbol, "
            "line_number FROM call_edges WHERE edge_type = 'CROSS_REPO_API'"
        ).fetchall()
        return [
            lnk
            for row in calls
            for lnk in _match_single_http_call(row, by_path, all_parsed)
        ]

    def _match_async_events(self, cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
        return _match_indexed(cursor, "async_event", _ASYNC_SQL, (True, False, 0.85))

    def _match_env_config(self, cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
        return _match_indexed(cursor, "env_config", _ENV_SQL, (False, False, 0.95))

    def _match_db_tables(self, cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
        return _match_indexed(cursor, "db_table", _DB_SQL, (True, True, 0.85))

    def _sort_and_dedup_links(
        self, raw_links: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        links: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for lnk in raw_links:
            if (key := tuple(lnk.values())[:9]) not in seen:
                seen.add(key)
                links.append(lnk)
        links.sort(
            key=lambda i: (
                _CONTRACT_ORDER.get(i["contract_type"], 9),
                i["client_repo"],
                i["server_repo"],
                i["api_route"],
                i["client_line"],
            )
        )
        return links

    def get_cross_repo_api_links(self) -> list[dict[str, Any]]:
        """Find cross-repo HTTP, event, env config, and DB table contract links."""
        with contextlib.closing(self._connect()) as conn:
            cur = conn.cursor()
            raw = [
                *self._match_http_api(cur),
                *self._match_async_events(cur),
                *self._match_env_config(cur),
                *self._match_db_tables(cur),
            ]
        return self._sort_and_dedup_links(raw)

    def _add_synthetic_endpoint_edges(self, graph: _ImpactGraph) -> None:
        for (repo_id, fpath), syms in graph.syms_by_file.items():
            eps = [s for s in syms if s.kind == "api_endpoint"]
            fns = sorted(
                (s for s in syms if s.kind in ("function", "method")),
                key=lambda s: s.line_number,
            )
            for ep in eps:
                ep_ln = ep.line_number
                nxt = min(
                    (o.line_number for o in eps if o.line_number > ep_ln), default=10**9
                )
                cap = min(ep_ln + 8, nxt - 1)
                for fn in fns:
                    if ep_ln <= fn.line_number <= cap:
                        graph.add_bi_edge(
                            ((repo_id, ep.name), fpath),
                            ((repo_id, fn.name), "symbol", fpath),
                            "HANDLES_ENDPOINT",
                            ep_ln,
                        )
                        break

    def _link_polyglot_contracts(
        self, graph: _ImpactGraph, all_edges: list[tuple[Any, ...]]
    ) -> None:
        for edge in all_edges:
            _, sr, sf, ss, _, tf, _, et, ln = edge
            for dk, dk_kind in _resolve_edge_targets(graph, edge):
                graph.add_bi_edge(((sr, ss), sf), (dk, dk_kind, tf), et, ln)

    def _build_impact_graph(
        self, symbols: list[Symbol], edges: list[tuple[Any, ...]]
    ) -> _ImpactGraph:
        graph = _ImpactGraph()
        for sym in symbols:
            graph.sym_meta.setdefault((sym.repo_id, sym.name), sym)
            graph.syms_by_name.setdefault(sym.name, []).append(sym)
            if sym.parent_symbol:
                graph.syms_by_name.setdefault(
                    f"{sym.parent_symbol}.{sym.name}", []
                ).append(sym)
            graph.syms_by_file.setdefault((sym.repo_id, sym.file_path), []).append(sym)
            if sym.kind == "api_endpoint":
                graph.endpoints_parsed.append((split_route_method(sym.name), sym))
            elif sym.kind == "env_config":
                graph.env_syms_by_name.setdefault(sym.name, []).append(sym)
            elif sym.kind in ("sql_table", "sql_view"):
                graph.tbl_syms_by_lower.setdefault(sym.name.lower(), []).append(sym)
        self._add_synthetic_endpoint_edges(graph)
        self._link_polyglot_contracts(graph, edges)
        return graph

    def _resolve_seeds(
        self, graph: _ImpactGraph, query_str: str
    ) -> list[tuple[str, str]]:
        seed_keys: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def add_seed(key: tuple[str, str]) -> None:
            if key not in seen:
                seen.add(key)
                graph.ensure_node(key)
                seed_keys.append(key)

        for sym in self._get_symbol_definition(query_str):
            add_seed((sym.repo_id, sym.name))
        _collect_route_seeds(graph, query_str, add_seed)
        _collect_contract_seeds(graph, query_str, add_seed)
        return seed_keys

    def _bfs_impact(
        self, graph: _ImpactGraph, seed_keys: list[tuple[str, str]], clamped_depth: int
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        visited = dict.fromkeys(seed_keys, 0)
        queue = collections.deque((key, 0) for key in seed_keys)
        traversed: list[dict[str, Any]] = []
        seen_edges: set[tuple[Any, ...]] = set()
        while queue:
            curr_key, curr_hop = queue.popleft()
            if curr_hop >= clamped_depth:
                continue
            next_hop = curr_hop + 1
            for nxt_key, rec in graph.adj.get(curr_key, []):
                if (sig := tuple(rec.values())) not in seen_edges:
                    seen_edges.add(sig)
                    traversed.append({**rec, "hop": next_hop})
                if nxt_key not in visited:
                    visited[nxt_key] = next_hop
                    queue.append((nxt_key, next_hop))
        nodes = [
            {**graph.node_info[k], "hop": h}
            for k, h in sorted(
                visited.items(), key=lambda kv: (kv[1], kv[0][0], kv[0][1])
            )
        ]
        return nodes, traversed

    def _filter_relevant_links(
        self, nodes_out: list[dict[str, Any]], affected_repos: list[str]
    ) -> list[dict[str, Any]]:
        names = {n["name"] for n in nodes_out}
        paths = {
            split_route_method(n["name"])[1] for n in nodes_out if "/" in n["name"]
        }
        repos = set(affected_repos)
        return [
            lnk
            for lnk in self.get_cross_repo_api_links()
            if (
                lnk["client_symbol"] in names
                or lnk["api_route"] in names
                or normalize_route_template(lnk["api_route"]) in paths
            )
            and (lnk["client_repo"] in repos or lnk["server_repo"] in repos)
        ]

    def trace_cross_repo_impact(
        self, symbol_or_endpoint: str, depth: int = 2
    ) -> dict[str, Any]:
        """Perform cycle-safe BFS traversal across calls and polyglot contracts."""
        query_str = (symbol_or_endpoint or "").strip()
        try:
            clamped_depth = max(1, min(4, int(depth)))
        except (TypeError, ValueError):
            clamped_depth = 2
        res: dict[str, Any] = dict(
            root=query_str or (symbol_or_endpoint or ""),
            depth=clamped_depth,
            matched_seeds=[],
            affected_repos=[],
            nodes=[],
            edges=[],
            cross_repo_links=[],
        )
        if not query_str:
            return res
        with contextlib.closing(self._connect()) as conn:
            cur = conn.cursor()
            syms = [
                Symbol(*r[:9])
                for r in cur.execute(
                    "SELECT symbol_id, repo_id, name, kind, file_path, line_number, signature, docstring, parent_symbol FROM symbols"
                ).fetchall()
            ]
            edges = cur.execute(
                "SELECT edge_id, source_repo, source_file, source_symbol, target_repo, target_file, target_symbol, edge_type, line_number FROM call_edges"
            ).fetchall()
        graph = self._build_impact_graph(syms, edges)
        seed_keys = self._resolve_seeds(graph, query_str)
        if not seed_keys:
            return res
        nodes_out, traversed = self._bfs_impact(graph, seed_keys, clamped_depth)
        repos = sorted({n["repo_id"] for n in nodes_out if n.get("repo_id")})
        return {
            **res,
            "matched_seeds": [{**graph.node_info[k], "hop": 0} for k in seed_keys],
            "affected_repos": repos,
            "nodes": nodes_out,
            "edges": traversed,
            "cross_repo_links": self._filter_relevant_links(nodes_out, repos),
        }
