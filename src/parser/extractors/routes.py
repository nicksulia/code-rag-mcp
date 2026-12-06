"""HTTP server route, client call, and OpenAPI JSON endpoint extractors."""

import ast
import json
import re
from dataclasses import dataclass, field

from ...models.routes import (
    HTTP_METHOD_SET,
    HTTP_METHODS,
    join_route_paths,
    normalize_route_template,
)
from ...models.routes import split_route_method as split_route_method
from ...models.schema import CallEdge, Symbol
from .._declarative import align_stripped_lines
from .._utils import strip_comments_and_strings
from .brace_regex import ScopeTables

PY_ENDPOINT_PATTERN = re.compile(
    r'@(?:app|router|api)\.(get|post|put|delete|patch)\(\s*["\']([^"\']+)["\']'
)
JS_ENDPOINT_PATTERN = re.compile(
    r'(?:app|router)\.(get|post|put|delete|patch)\(\s*["\']([^"\']+)["\']'
)
CLIENT_CALL_PATTERN = re.compile(
    r"(?:axios|fetch|apiClient|http|client|requests|httpx|api)\."
    r"(get|post|put|delete|patch|head|options)\s*\(\s*"
    r'(?:"([^"\n]+)"|\'([^\'\n]+)\'|`([^`\n]+)`)',
    re.IGNORECASE,
)
FETCH_CALL_PATTERN = re.compile(
    r'\bfetch\s*\(\s*(?:"([^"\n]+)"|\'([^\'\n]+)\'|`([^`\n]+)`)',
)

_PY_ROUTER_ASSIGN_RE = re.compile(
    r"\b([A-Za-z_]\w*)\s*=\s*(?:[A-Za-z_]\w*\.)?APIRouter\([^)]*\bprefix\s*=\s*[\"']([^\"']*)[\"']"
)
_PY_DECORATOR_ROUTE_RE = re.compile(
    r"@([A-Za-z_]\w*)\.(get|post|put|delete|patch|head|options)\(\s*(?:[\"']([^\"']*)[\"'])?"
)
_CTRL_DECORATOR_RE = re.compile(r"@Controller\s*\(")
_NEST_METHOD_RE = re.compile(
    r"@(Get|Post|Put|Delete|Patch|Head|Options|All)\s*\(([^)]*)\)"
)
_NEST_PATH_ARG_RE = re.compile(r'["\']([^"\']*)["\']')
_NEST_CTRL_PATH_RE = re.compile(r"\bpath\s*:\s*[\"']([^\"']*)[\"']")
_NEST_CTRL_STR_RE = re.compile(r"@Controller\s*\(\s*(?:\[\s*)?[\"']([^\"']*)[\"']")
_CLASS_WORD_RE = re.compile(r"\bclass\b")
_FETCH_METHOD_OPT_RE = re.compile(
    r"""\bmethod\s*:\s*["'](GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)["']""", re.I
)
_KNOWN_PY_ROUTER_NAMES: frozenset[str] = frozenset({"app", "router", "api"})


@dataclass(frozen=True, slots=True)
class RoutePatterns:
    """Compiled route and client-call regex patterns used during extraction."""

    py_endpoint: re.Pattern[str] = PY_ENDPOINT_PATTERN
    js_endpoint: re.Pattern[str] = JS_ENDPOINT_PATTERN
    client_call: re.Pattern[str] = CLIENT_CALL_PATTERN
    fetch_call: re.Pattern[str] = FETCH_CALL_PATTERN


@dataclass(slots=True)
class EndpointSink:
    """Accumulates deduplicated `api_endpoint` symbols and client call edges."""

    repo_id: str
    file_path: str
    symbols: list[Symbol] = field(default_factory=list)
    seen: set[tuple[str, int]] = field(default_factory=set)
    edges: list[CallEdge] = field(default_factory=list)


@dataclass(slots=True)
class _JsRouteState:
    brace_depth: int = 0
    controller_stack: list[tuple[int, str]] = field(default_factory=list)
    pending_ctrl_prefix: str | None = None
    pending_class: bool = False
    collecting_ctrl: bool = False
    ctrl_paren_depth: int = 0
    ctrl_buf: list[str] = field(default_factory=list)


def emit_api_endpoint(
    sink: EndpointSink, method: str, raw_path: str, lineno: int, signature: str
) -> Symbol | None:
    """Normalize route and append a deduplicated `api_endpoint` symbol."""
    norm_path = normalize_route_template(raw_path)
    if not norm_path:
        return None
    ep_sig = f"{method.upper()} {norm_path}"
    if (ep_sig, lineno) in sink.seen:
        return None
    sink.seen.add((ep_sig, lineno))
    repo, fp = sink.repo_id, sink.file_path
    sid = f"{repo}:{fp}:endpoint:{ep_sig}:{lineno}"
    sym = Symbol(sid, repo, ep_sig, "api_endpoint", fp, lineno, signature[:100])
    sink.symbols.append(sym)
    return sym


def resolve_caller_symbol(
    lineno: int, scopes: ScopeTables | None, scan_lines: list[str]
) -> str:
    """Resolve the enclosing function or class symbol for *lineno*."""
    if scopes is None:
        return f"line_{lineno}"
    if lineno in scopes.line_scopes:
        return scopes.line_scopes[lineno]
    stripped = scan_lines[lineno - 1].strip() if 1 <= lineno <= len(scan_lines) else ""
    if stripped.startswith(("@", "[", "#[")):
        for offset in range(1, 6):
            nxt = lineno + offset
            hit = scopes.line_scopes.get(nxt) or scopes.class_scopes.get(nxt)
            if hit is not None:
                return hit
    return scopes.class_scopes.get(lineno, f"line_{lineno}")


def _str_const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _kw_str(call: ast.Call, *names: str) -> str | None:
    return next((_str_const(kw.value) for kw in call.keywords if kw.arg in names), None)


def _callee_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else ""


def _extract_python_routes_fallback(sink: EndpointSink, scan_lines: list[str]) -> None:
    prefixes: dict[str, str] = {}
    for line in scan_lines:
        m_rp = _PY_ROUTER_ASSIGN_RE.search(line)
        if m_rp:
            prefixes[m_rp.group(1)] = m_rp.group(2)
    for idx, line in enumerate(scan_lines):
        for m in _PY_DECORATOR_ROUTE_RE.finditer(line):
            obj, verb, sub = m.group(1), m.group(2).upper(), m.group(3) or ""
            if obj in prefixes or obj in _KNOWN_PY_ROUTER_NAMES:
                full = join_route_paths(prefixes.get(obj, ""), sub)
                emit_api_endpoint(
                    sink, verb, full, idx + 1, f"@{obj}.{verb.lower()}('{full}')"
                )


def _record_router_assign(
    node: ast.Assign | ast.AnnAssign, router_prefixes: dict[str, str]
) -> None:
    val = node.value
    if not isinstance(val, ast.Call) or _callee_name(val.func) != "APIRouter":
        return
    pos0 = _str_const(val.args[0]) if val.args else None
    prefix = _kw_str(val, "prefix") or pos0 or ""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    for tgt in targets:
        if isinstance(tgt, ast.Name):
            router_prefixes[tgt.id] = prefix


def _collect_router_prefixes(tree: ast.AST) -> tuple[dict[str, str], dict[str, str]]:
    router_prefixes: dict[str, str] = {}
    include_prefixes: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            _record_router_assign(node, router_prefixes)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "include_router"
            and node.args
        ):
            r_name = _callee_name(node.args[0])
            inc = _kw_str(node, "prefix") if r_name else None
            if r_name and inc:
                include_prefixes[r_name] = inc
    return router_prefixes, include_prefixes


def _extract_decorator_subpath(dec: ast.Call, verb_attr: str) -> str | None:
    subpath = _str_const(dec.args[0]) if dec.args else None
    if subpath is None:
        subpath = _kw_str(dec, "path", "rule")
    if subpath is None and verb_attr in HTTP_METHODS and not dec.args:
        return ""
    return subpath


def _extract_decorator_methods(dec: ast.Call, verb_attr: str) -> list[str]:
    if verb_attr in HTTP_METHODS:
        return [verb_attr.upper()]
    if verb_attr not in ("route", "api_route"):
        return []
    methods: list[str] = []
    for kw in dec.keywords:
        if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
            methods.extend(s.upper() for elt in kw.value.elts if (s := _str_const(elt)))
    return methods or ["GET"]


def _emit_decorator_route(
    dec: ast.AST,
    func_ln: int,
    prefixes: tuple[dict[str, str], dict[str, str]],
    sink: EndpointSink,
) -> None:
    if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
        return
    verb_attr, obj = dec.func.attr.lower(), _callee_name(dec.func.value)
    r_p, i_p = prefixes
    if not obj or not (obj in r_p or obj in i_p or obj in _KNOWN_PY_ROUTER_NAMES):
        return
    subpath = _extract_decorator_subpath(dec, verb_attr)
    methods = _extract_decorator_methods(dec, verb_attr)
    if subpath is None or not methods:
        return
    base = ""
    if obj in r_p or obj in i_p:
        base = join_route_paths(i_p.get(obj, ""), r_p.get(obj, ""))
    full = join_route_paths(base, subpath)
    dec_ln = getattr(dec, "lineno", func_ln)
    for method in methods:
        emit_api_endpoint(sink, method, full, dec_ln, f"@{obj}.{verb_attr}('{full}')")


def _extract_python_decorator_routes(
    tree: ast.AST, prefixes: tuple[dict[str, str], dict[str, str]], sink: EndpointSink
) -> None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                _emit_decorator_route(dec, node.lineno, prefixes, sink)


def extract_python_routes(
    sink: EndpointSink, content: str, scan_lines: list[str]
) -> None:
    """Extract FastAPI/Flask/APIRouter HTTP endpoint symbols from Python source."""
    try:
        tree = ast.parse(content)
    except Exception:
        _extract_python_routes_fallback(sink, scan_lines)
        return
    _extract_python_decorator_routes(tree, _collect_router_prefixes(tree), sink)


def _advance_controller_parens(text: str, depth: int) -> tuple[int, int]:
    for pos, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return depth, pos + 1
    return depth, len(text)


def _consume_controller_decorator(
    state: _JsRouteState, raw_line: str, ns_line: str
) -> str:
    if not state.collecting_ctrl:
        m_ctrl = _CTRL_DECORATOR_RE.search(ns_line)
        if not m_ctrl:
            return ns_line
        state.collecting_ctrl, state.ctrl_paren_depth = True, 0
        state.ctrl_buf = [raw_line[m_ctrl.start() :]]
        tail_ns, scan_start = ns_line[m_ctrl.start() :], m_ctrl.start()
    else:
        state.ctrl_buf.append(raw_line)
        tail_ns, scan_start = ns_line, 0

    state.ctrl_paren_depth, end_off = _advance_controller_parens(
        tail_ns, state.ctrl_paren_depth
    )
    if state.ctrl_paren_depth <= 0:
        state.collecting_ctrl = False
        expr = " ".join(state.ctrl_buf)
        m_p = _NEST_CTRL_PATH_RE.search(expr) or _NEST_CTRL_STR_RE.search(expr)
        state.pending_ctrl_prefix = m_p.group(1) if m_p else ""
        return ns_line[scan_start + end_off :]
    return ""


def _step_controller_brace(state: _JsRouteState, ch: str) -> None:
    if ch == "{":
        state.brace_depth += 1
        if state.pending_class:
            state.controller_stack.append(
                (state.brace_depth, state.pending_ctrl_prefix or "")
            )
            state.pending_ctrl_prefix, state.pending_class = None, False
    elif ch == "}":
        state.brace_depth = max(0, state.brace_depth - 1)
        while (
            state.controller_stack and state.controller_stack[-1][0] > state.brace_depth
        ):
            state.controller_stack.pop()


def _update_controller_stack(state: _JsRouteState, brace_scan_ns: str) -> None:
    if state.collecting_ctrl or not brace_scan_ns:
        return
    if state.pending_ctrl_prefix is not None and _CLASS_WORD_RE.search(brace_scan_ns):
        state.pending_class = True
    for ch in brace_scan_ns:
        _step_controller_brace(state, ch)


def _emit_nest_method_routes(
    sink: EndpointSink, state: _JsRouteState, line: str, lineno: int
) -> None:
    prefix = state.controller_stack[-1][1] if state.controller_stack else ""
    for m_dec in _NEST_METHOD_RE.finditer(line):
        verb = m_dec.group(1)
        if verb.lower() not in HTTP_METHOD_SET:
            continue
        m_path = _NEST_PATH_ARG_RE.search(m_dec.group(2).strip())
        full = join_route_paths(prefix, m_path.group(1) if m_path else "")
        emit_api_endpoint(sink, verb.upper(), full, lineno, f"@{verb}('{full}')")


def extract_js_ts_routes(
    sink: EndpointSink, content: str, lang: str, lines: list[str], pats: RoutePatterns
) -> None:
    """Extract Express/Fastify and NestJS controller HTTP endpoints."""
    stripped = strip_comments_and_strings(content, lang, keep_strings=False)
    no_str = align_stripped_lines(lines, stripped)
    state = _JsRouteState()
    for idx, line in enumerate(lines):
        lineno = idx + 1
        for m in pats.js_endpoint.finditer(line):
            v, p = m.group(1).upper(), m.group(2)
            emit_api_endpoint(sink, v, p, lineno, f"app.{v.lower()}('{p}')")
        brace_scan = _consume_controller_decorator(state, line, no_str[idx])
        _emit_nest_method_routes(sink, state, line, lineno)
        _update_controller_stack(state, brace_scan)


def extract_fallback_routes(
    sink: EndpointSink, scan_lines: list[str], patterns: RoutePatterns
) -> None:
    """Extract decorator or Express-style routes for non-Python/JS languages."""
    for idx, line in enumerate(scan_lines):
        for pat, fmt in ((patterns.py_endpoint, "@"), (patterns.js_endpoint, "app.")):
            for m in pat.finditer(line):
                v, p = m.group(1).upper(), m.group(2)
                emit_api_endpoint(sink, v, p, idx + 1, f"{fmt}{v.lower()}('{p}')")


def _record_client_url_edge(
    sink: EndpointSink, caller: str, raw_path: str, lineno: int, verb: str | None
) -> None:
    if "/" not in raw_path:
        return
    norm = normalize_route_template(raw_path)
    if not norm or (norm, lineno) in sink.seen:
        return
    sink.seen.add((norm, lineno))
    repo, fp = sink.repo_id, sink.file_path
    v_seg = f":{verb}" if verb else ""
    eid = f"{repo}:{fp}:{lineno}:API_CALL{v_seg}:{norm}"
    edge = CallEdge(eid, repo, fp, caller, None, None, norm, "CROSS_REPO_API", lineno)
    sink.edges.append(edge)


def _scan_client_line(
    call_sink: EndpointSink, line_ctx: tuple[int, str, str], patterns: RoutePatterns
) -> None:
    lineno, line, caller = line_ctx
    for m in patterns.client_call.finditer(line):
        raw_path = m.group(2) or m.group(3) or m.group(4) or ""
        _record_client_url_edge(call_sink, caller, raw_path, lineno, m.group(1).upper())
    for m_f in patterns.fetch_call.finditer(line):
        raw_path = m_f.group(1) or m_f.group(2) or m_f.group(3) or ""
        m_m = _FETCH_METHOD_OPT_RE.search(line[m_f.end() :])
        verb = m_m.group(1).upper() if m_m else None
        _record_client_url_edge(call_sink, caller, raw_path, lineno, verb)


def extract_client_http_calls(
    sink: EndpointSink,
    scan_lines: list[str],
    scopes: ScopeTables | None,
    patterns: RoutePatterns,
) -> None:
    """Extract normalized `CROSS_REPO_API` edges from HTTP client calls."""
    call_sink = EndpointSink(sink.repo_id, sink.file_path, edges=sink.edges)
    for idx, line in enumerate(scan_lines):
        lineno = idx + 1
        caller = resolve_caller_symbol(lineno, scopes, scan_lines)
        _scan_client_line(call_sink, (lineno, line, caller), patterns)


def _emit_openapi_path_ops(
    sink: EndpointSink,
    lines: list[str],
    base: str,
    path: str,
    item: dict[object, object],
) -> None:
    path_ln = next((i + 1 for i, ln in enumerate(lines) if f'"{path}"' in ln), 1)
    norm_path = join_route_paths(base, path)
    for m_key, op in item.items():
        if not isinstance(m_key, str) or m_key.lower() not in HTTP_METHODS:
            continue
        if not isinstance(op, dict):
            continue
        needle = f'"{m_key}"'
        rng = range(max(0, path_ln - 1), len(lines))
        op_ln = next((i + 1 for i in rng if needle in lines[i]), 1)
        sig = f"openapi {m_key.upper()} {path}"
        sym = emit_api_endpoint(sink, m_key.upper(), norm_path, op_ln, sig)
        op_doc = op.get("operationId") or op.get("summary")
        if sym is not None and isinstance(op_doc, str):
            sym.docstring = op_doc


def extract_openapi_json_symbols(
    repo_id: str, file_path: str, content: str
) -> tuple[list[Symbol], list[CallEdge]]:
    """Extract OpenAPI/Swagger endpoints for valid JSON OpenAPI specs."""
    try:
        doc = json.loads(content)
    except Exception:
        return [], []
    paths = doc.get("paths") if isinstance(doc, dict) else None
    is_spec = isinstance(doc, dict) and ("openapi" in doc or "swagger" in doc)
    if not is_spec or not isinstance(paths, dict):
        return [], []
    raw_base = doc.get("basePath")
    base_path = raw_base if isinstance(raw_base, str) else ""
    lines = content.splitlines()
    sink = EndpointSink(repo_id=repo_id, file_path=file_path)
    for raw_path, path_item in paths.items():
        if isinstance(raw_path, str) and isinstance(path_item, dict):
            _emit_openapi_path_ops(sink, lines, base_path, raw_path, path_item)
    return sink.symbols, []
