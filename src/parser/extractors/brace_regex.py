"""Regex- and brace-depth-based symbol and call-edge extractor."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from ...models.schema import CallEdge, Symbol
from .._declarative import align_stripped_lines
from .._utils import strip_comments_and_strings

_KW_A: frozenset[str] = frozenset(
    {"if", "for", "foreach", "while", "switch", "catch", "return", "sizeof", "typeof"}
)
_KW_B: frozenset[str] = frozenset(
    {"await", "throw", "new", "match", "else", "using", "lock", "fn", "func"}
)
_KW_C: frozenset[str] = frozenset(
    {"function", "super", "this", "try", "finally", "do", "case", "synchronized"}
)
CALL_IGNORED_KEYWORDS: frozenset[str] = _KW_A | _KW_B | _KW_C
_BL_A: frozenset[str] = frozenset({"typescript", "javascript", "go", "rust", "java"})
_BL_B: frozenset[str] = frozenset({"csharp", "c", "cpp", "php", "solidity"})
BRACE_LANGUAGES: frozenset[str] = _BL_A | _BL_B

_CALL_IDENT_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\(")

_TS_CONTAINER_RE = re.compile(
    r"^(?:export\s+)?(?:default\s+)?(?:abstract\s+)?"
    r"(class|interface|enum)\s+([A-Za-z0-9_$]+)"
)
_TS_TYPE_ALIAS_RE = re.compile(
    r"^(?:export\s+)?type\s+([A-Za-z0-9_$]+)\s*(?:<[^>]+>)?\s*="
)
_TS_FUNC_RE = re.compile(
    r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*"
    r"([A-Za-z0-9_$]+)\s*(?:<[^>]+>)?\s*\("
)
_TS_ARROW_RE = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z0-9_$]+)(?:\s*:\s*[^=]+)?\s*=\s*"
    r"(?:async\s*)?(?:<[^>]+>\s*)?(?:\([^)]*\)|[A-Za-z0-9_$]+)"
    r"(?:\s*:\s*[^=]+?)?\s*=>"
)
_TS_FN_EXPR_RE = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z0-9_$]+)\s*=\s*"
    r"(?:async\s*)?function\b[^{;]*\("
)
_TS_PROP_ARROW_RE = re.compile(
    r"^(?:(?:public|private|protected|readonly|static|override)\s+)*"
    r"([A-Za-z0-9_$]+)(?:\s*:\s*[^=]+)?\s*=\s*(?:async\s*)?"
    r"(?:<[^>]+>\s*)?(?:\([^)]*\)|[A-Za-z0-9_$]+)(?:\s*:\s*[^=]+?)?\s*=>"
)
_TS_METHOD_RE = re.compile(
    r"^(?:(?:public|private|protected|readonly|static|override|abstract|async|get|set)"
    r"\s+)*([A-Za-z0-9_$]+)\s*(?:<[^>]+>)?\s*\("
)
_TS_TOP_TABLE: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (_TS_TYPE_ALIAS_RE, "type_alias", "type"),
    (_TS_FUNC_RE, "callable", "function"),
    (_TS_ARROW_RE, "callable", "function"),
    (_TS_FN_EXPR_RE, "callable", "function"),
)

_GO_TYPE_RE = re.compile(r"^type\s+([A-Za-z0-9_]+)\s+(struct|interface)\b")
_GO_RECV_RE = re.compile(
    r"^func\s+\(\s*(?:[A-Za-z0-9_]+\s+)?\*?([A-Za-z0-9_]+)\s*\)\s+"
    r"([A-Za-z0-9_]+)\s*(?:\[[^\]]+\])?\s*\("
)
_GO_FUNC_RE = re.compile(r"^func\s+([A-Za-z0-9_]+)\s*(?:\[[^\]]+\])?\s*\(")

_RUST_CONTAINER_RE = re.compile(
    r"^(?:pub(?:\([^)]+\))?\s+)?(struct|enum|trait)\s+([A-Za-z0-9_]+)"
)
_RUST_IMPL_RE = re.compile(
    r"^impl(?:<[^>]+>)?\s+(?:[A-Za-z0-9_:<>]+\s+for\s+)?([A-Za-z0-9_]+)"
)
_RUST_FN_RE = re.compile(
    r"^(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?"
    r"(?:extern\s+(?:\"[^\"]+\"\s+)?)?fn\s+([A-Za-z0-9_]+)\s*(?:<[^>]+>)?\s*\("
)

_JC_CONTAINER_RE = re.compile(
    r"^(?:(?:public|internal|protected|private|abstract|sealed|static|final|"
    r"partial|non-sealed)\s+)*(class|interface|struct|enum|record)\s+([A-Za-z0-9_]+)"
)
_CS_NAMESPACE_RE = re.compile(r"^namespace\s+([A-Za-z0-9_.]+)")
_JC_CTOR_RE = re.compile(
    r"^(?:(?:public|private|protected|internal)\s+)*([A-Za-z0-9_]+)\s*\("
)
_JC_METHOD_RE = re.compile(
    r"^(?:(?:public|private|protected|internal|static|final|virtual|override|"
    r"abstract|synchronized|async|sealed|extern|new)\s+)*"
    r"(?:(?:[A-Za-z0-9_<>\[\],.?]+\s+)+)([A-Za-z0-9_]+)\s*(?:<[^>]+>)?\s*\("
)

_GENERIC_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?:async\s+)?def\s+([A-Za-z0-9_]+)\s*\("), "function"),
    (re.compile(r"^class\s+([A-Za-z0-9_]+)"), "class"),
    (
        re.compile(
            r"^(?:public\s+|private\s+|protected\s+)?function\s+([A-Za-z0-9_]+)\s*\("
        ),
        "function",
    ),
    (re.compile(r"^(?:struct|contract|interface|library)\s+([A-Za-z0-9_]+)"), "struct"),
)


@dataclass(slots=True)
class ScopeTables:
    """Line-level callable and container scope lookups populated during parsing."""

    line_scopes: dict[int, str] = field(default_factory=dict)
    class_scopes: dict[int, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _DeclMatch:
    scope_kind: str
    name: str
    sym_kind: str
    parent_symbol: str | None
    match_end: int
    emit_symbol: bool = True


@dataclass(slots=True)
class _BraceScanState:
    repo_id: str
    file_path: str
    language: str
    is_brace_lang: bool
    scopes: ScopeTables | None
    symbols: list[Symbol] = field(default_factory=list)
    edges: list[CallEdge] = field(default_factory=list)
    brace_depth: int = 0
    scope_stack: list[tuple[str, str, int]] = field(default_factory=list)
    pending_scope: tuple[str, str] | None = None


_ScopePair = tuple[str | None, str | None]
_MatcherFn = Callable[[str, str, _ScopePair], _DeclMatch | None]


def _match_ts_top(line: str) -> _DeclMatch | None:
    m_cont = _TS_CONTAINER_RE.match(line)
    if m_cont:
        return _DeclMatch(
            "container", m_cont.group(2), m_cont.group(1), None, m_cont.end()
        )
    for pat, sk, kind in _TS_TOP_TABLE:
        m = pat.match(line)
        if m:
            return _DeclMatch(sk, m.group(1), kind, None, m.end())
    return None


def _match_ts_member(line: str, container: str) -> _DeclMatch | None:
    m = _TS_PROP_ARROW_RE.match(line)
    if m and m.group(1) not in CALL_IGNORED_KEYWORDS:
        return _DeclMatch("callable", m.group(1), "method", container, m.end())
    if "=" not in line.split("(", 1)[0]:
        m = _TS_METHOD_RE.match(line)
        if m and m.group(1) not in CALL_IGNORED_KEYWORDS:
            return _DeclMatch("callable", m.group(1), "method", container, m.end())
    return None


def _match_ts_js(line: str, _lang: str, scope: _ScopePair) -> _DeclMatch | None:
    top = _match_ts_top(line)
    if top is not None:
        return top
    container, callable_name = scope
    if container and callable_name is None:
        return _match_ts_member(line, container)
    return None


def _match_go(line: str, _lang: str, _scope: _ScopePair) -> _DeclMatch | None:
    m = _GO_TYPE_RE.match(line)
    if m:
        return _DeclMatch("container", m.group(1), m.group(2), None, m.end())
    m = _GO_RECV_RE.match(line)
    if m:
        return _DeclMatch("callable", m.group(2), "method", m.group(1), m.end())
    m = _GO_FUNC_RE.match(line)
    if m:
        return _DeclMatch("callable", m.group(1), "function", None, m.end())
    return None


def _match_rust(line: str, _lang: str, scope: _ScopePair) -> _DeclMatch | None:
    m = _RUST_CONTAINER_RE.match(line)
    if m:
        return _DeclMatch("container", m.group(2), m.group(1), None, m.end())
    m = _RUST_IMPL_RE.match(line)
    if m:
        return _DeclMatch("container", m.group(1), "impl", None, m.end(), False)
    m = _RUST_FN_RE.match(line)
    if not m:
        return None
    container, callable_name = scope
    in_impl = bool(container and callable_name is None)
    kind = "method" if in_impl else "function"
    return _DeclMatch(
        "callable", m.group(1), kind, container if in_impl else None, m.end()
    )


def _match_java_csharp(line: str, lang: str, scope: _ScopePair) -> _DeclMatch | None:
    m = _JC_CONTAINER_RE.match(line)
    if m:
        return _DeclMatch("container", m.group(2), m.group(1), None, m.end())
    if lang == "csharp":
        m = _CS_NAMESPACE_RE.match(line)
        if m:
            return _DeclMatch("namespace", m.group(1), "namespace", None, m.end())
    container, callable_name = scope
    if container and callable_name is None and "=" not in line.split("(", 1)[0]:
        m = _JC_CTOR_RE.match(line)
        if m and m.group(1) == container:
            return _DeclMatch("callable", m.group(1), "method", container, m.end())
        m = _JC_METHOD_RE.match(line)
        if m and m.group(1) not in CALL_IGNORED_KEYWORDS:
            return _DeclMatch("callable", m.group(1), "method", container, m.end())
    return None


def _match_generic(line: str, _lang: str, _scope: _ScopePair) -> _DeclMatch | None:
    for pat, kind in _GENERIC_PATTERNS:
        m_gen = pat.match(line)
        if m_gen:
            sk = "container" if kind in ("class", "struct") else "callable"
            return _DeclMatch(sk, m_gen.group(1), kind, None, m_gen.end())
    return None


_LANG_MATCHERS: dict[str, _MatcherFn] = {
    "typescript": _match_ts_js,
    "javascript": _match_ts_js,
    "go": _match_go,
    "rust": _match_rust,
    "java": _match_java_csharp,
    "csharp": _match_java_csharp,
}


def _consume_pending_scope(
    state: _BraceScanState, clean_line: str
) -> tuple[str, str] | None:
    if not state.is_brace_lang or state.pending_scope is None or not clean_line.strip():
        return None
    if "{" in clean_line and ";" not in clean_line.split("{", 1)[0]:
        opened = state.pending_scope
        state.pending_scope = None
        return opened
    if ";" in clean_line:
        state.pending_scope = None
    return None


def _active_scope_name(
    stack: list[tuple[str, str, int]], target_kind: str
) -> str | None:
    return next((name for sk, name, _ in reversed(stack) if sk == target_kind), None)


def _pick_scope_name(
    state: _BraceScanState,
    target_kind: str,
    decl: _DeclMatch | None,
    opened_pending: tuple[str, str] | None,
) -> str | None:
    if decl is not None and decl.scope_kind == target_kind and decl.name:
        return decl.name
    if opened_pending is not None and opened_pending[0] == target_kind:
        return opened_pending[1]
    enclosing = _active_scope_name(state.scope_stack, target_kind)
    if enclosing is not None:
        return enclosing
    if state.pending_scope is not None and state.pending_scope[0] == target_kind:
        return state.pending_scope[1]
    return None


def _record_line_scopes(
    state: _BraceScanState,
    lineno: int,
    decl: _DeclMatch | None,
    opened_pending: tuple[str, str] | None,
) -> str:
    caller = _pick_scope_name(state, "callable", decl, opened_pending)
    if caller is not None and state.scopes is not None:
        state.scopes.line_scopes[lineno] = caller
    container = _pick_scope_name(state, "container", decl, opened_pending)
    if container is not None and state.scopes is not None:
        state.scopes.class_scopes[lineno] = container
    return caller if caller is not None else f"line_{lineno}"


def _line_call_scan_text(clean_line: str, decl: _DeclMatch | None) -> str:
    if decl is None:
        return clean_line
    if decl.scope_kind != "callable":
        return ""
    abs_end = (len(clean_line) - len(clean_line.lstrip())) + decl.match_end
    brace_pos = clean_line.find("{", max(0, abs_end - 1))
    if brace_pos != -1:
        return clean_line[brace_pos + 1 :]
    arrow_pos = clean_line.find("=>", max(0, abs_end - 2))
    return clean_line[arrow_pos + 2 :] if arrow_pos != -1 else ""


def _emit_line_calls(
    state: _BraceScanState, scan_text: str, caller: str, lineno: int
) -> None:
    repo, fp = state.repo_id, state.file_path
    for m_call in _CALL_IDENT_RE.finditer(scan_text):
        c_target = m_call.group(1)
        if c_target in CALL_IGNORED_KEYWORDS:
            continue
        eid = f"{repo}:{fp}:{lineno}:{caller}->{c_target}"
        edge = CallEdge(eid, repo, fp, caller, None, None, c_target, "CALLS", lineno)
        state.edges.append(edge)


def _apply_brace_chars(
    state: _BraceScanState, clean_line: str, scope_to_push: tuple[str, str] | None
) -> None:
    pushed = False
    for ch in clean_line:
        if ch == "{":
            state.brace_depth += 1
            if scope_to_push is not None and not pushed:
                state.scope_stack.append((*scope_to_push, state.brace_depth))
                pushed = True
        elif ch == "}":
            state.brace_depth = max(0, state.brace_depth - 1)
            while state.scope_stack and state.scope_stack[-1][2] > state.brace_depth:
                state.scope_stack.pop()


def _update_brace_scope(
    state: _BraceScanState,
    clean_line: str,
    decl: _DeclMatch | None,
    opened_pending: tuple[str, str] | None,
) -> None:
    if not state.is_brace_lang:
        return
    scope_to_push: tuple[str, str] | None = None
    if opened_pending and opened_pending[0] in ("container", "callable"):
        scope_to_push = opened_pending
    elif (
        decl is not None and decl.scope_kind in ("container", "callable") and decl.name
    ):
        if "{" in clean_line:
            scope_to_push = (decl.scope_kind, decl.name)
        elif ";" not in clean_line:
            state.pending_scope = (decl.scope_kind, decl.name)
    _apply_brace_chars(state, clean_line, scope_to_push)


def _emit_decl_symbol(
    state: _BraceScanState, decl: _DeclMatch, lineno: int, raw_strip: str
) -> None:
    if not decl.emit_symbol:
        return
    repo, fp = state.repo_id, state.file_path
    parent = decl.parent_symbol
    qual = f"{parent}.{decl.name}" if parent else decl.name
    sym = Symbol(f"{repo}:{fp}:{qual}", repo, decl.name, decl.sym_kind, fp, lineno)
    sym.signature = raw_strip[:100]
    sym.parent_symbol = parent
    state.symbols.append(sym)


def _process_line(
    state: _BraceScanState, lineno: int, raw_line: str, clean_line: str
) -> None:
    clean_strip = clean_line.strip()
    opened_pending = _consume_pending_scope(state, clean_line)
    matcher = _LANG_MATCHERS.get(state.language, _match_generic)
    decl = None
    if clean_strip and opened_pending is None:
        scope_pair = (
            _active_scope_name(state.scope_stack, "container"),
            _active_scope_name(state.scope_stack, "callable"),
        )
        decl = matcher(clean_strip, state.language, scope_pair)
    if decl is not None:
        _emit_decl_symbol(state, decl, lineno, raw_line.strip())

    caller = _record_line_scopes(state, lineno, decl, opened_pending)
    scan_text = _line_call_scan_text(clean_line, decl)
    if scan_text:
        _emit_line_calls(state, scan_text, caller, lineno)
    _update_brace_scope(state, clean_line, decl, opened_pending)


def extract_regex_symbols(
    repo_id: str,
    file_path: str,
    content: str,
    language: str,
    scopes: ScopeTables | None = None,
) -> tuple[list[Symbol], list[CallEdge]]:
    """Extract symbols and scope-aware call edges via brace-depth tracking."""
    raw_lines = content.splitlines()
    if not raw_lines:
        return [], []

    clean_lines = align_stripped_lines(
        raw_lines, strip_comments_and_strings(content, language, keep_strings=False)
    )
    state = _BraceScanState(
        repo_id=repo_id,
        file_path=file_path,
        language=language,
        is_brace_lang=language in BRACE_LANGUAGES,
        scopes=scopes,
    )
    for idx, raw_line in enumerate(raw_lines):
        _process_line(state, idx + 1, raw_line, clean_lines[idx])
    return state.symbols, state.edges
