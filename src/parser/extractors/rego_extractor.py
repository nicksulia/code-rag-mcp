"""OPA Rego package, rule, and rule-dependency call extractor."""

import re
from dataclasses import dataclass, field

from ...models.schema import CallEdge, Symbol
from .._declarative import (
    REGO_DEFAULT_RE,
    REGO_PACKAGE_RE,
    REGO_RULE_RE,
    align_stripped_lines,
)
from .._utils import strip_comments_and_strings

_REGO_IGNORED_CALLS: frozenset[str] = frozenset(
    {
        "package",
        "import",
        "default",
        "else",
        "some",
        "every",
        "not",
        "in",
        "with",
        "as",
        "if",
        "contains",
        "input",
        "data",
        "count",
        "sprintf",
        "lower",
        "upper",
        "trim",
        "split",
        "concat",
        "replace",
        "startswith",
        "endswith",
        "walk",
        "print",
        "all",
        "any",
        "and",
        "or",
        "is_string",
        "is_number",
        "is_boolean",
        "is_array",
        "is_object",
        "is_set",
        "is_null",
        "to_number",
        "cast_array",
        "format_int",
        "json",
        "base64",
        "regex",
        "glob",
        "time",
        "http",
        "object",
        "array",
        "set",
    }
)
_REGO_HEAD_RE = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*")
_REGO_CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_REGO_DATA_REF_RE = re.compile(r"\bdata\.[A-Za-z0-9_.]+\.([A-Za-z_][A-Za-z0-9_]*)\b")
_REGO_IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\b")


@dataclass(slots=True)
class _RegoState:
    repo_id: str
    file_path: str
    raw_lines: list[str]
    clean_lines: list[str]
    symbols: list[Symbol] = field(default_factory=list)
    edges: list[CallEdge] = field(default_factory=list)
    pkg_name: str | None = None
    declared_rules: set[str] = field(default_factory=set)
    rule_blocks: list[tuple[str, int, int, int]] = field(default_factory=list)
    depth: int = 0
    active_rule: tuple[str, int] | None = None


def _add_call_edge(
    state: _RegoState,
    caller: str,
    target: str,
    lineno: int,
    seen_calls: set[tuple[str, int]],
) -> None:
    if target == caller or (target, lineno) in seen_calls:
        return
    seen_calls.add((target, lineno))
    repo, fp = state.repo_id, state.file_path
    eid = f"{repo}:{fp}:{lineno}:{caller}->{target}"
    state.edges.append(
        CallEdge(eid, repo, fp, caller, None, None, target, "CALLS", lineno)
    )


def _handle_top_level_line(state: _RegoState, idx: int, stripped: str) -> None:
    lineno = idx + 1
    repo, fp = state.repo_id, state.file_path
    if m_pkg := REGO_PACKAGE_RE.match(stripped):
        pkg = m_pkg.group(1)
        state.pkg_name = pkg
        state.symbols.append(
            Symbol(
                f"{repo}:{fp}:{pkg}",
                repo,
                pkg,
                "rego_package",
                fp,
                lineno,
                f"package {pkg}",
            )
        )
        return
    if stripped.startswith("import "):
        return
    prefix = f"{state.pkg_name}." if state.pkg_name else ""
    sig = state.raw_lines[idx].strip()[:100]
    if m_def := REGO_DEFAULT_RE.match(stripped):
        r_name = m_def.group(1)
        state.declared_rules.add(r_name)
        sid = f"{repo}:{fp}:{prefix}{r_name}:default:{lineno}"
        state.symbols.append(
            Symbol(
                sid,
                repo,
                r_name,
                "rego_rule",
                fp,
                lineno,
                sig,
                parent_symbol=state.pkg_name,
            )
        )
        return
    if (m_rule := REGO_RULE_RE.match(stripped)) and m_rule.group(
        1
    ) not in _REGO_IGNORED_CALLS:
        r_name = m_rule.group(1)
        state.declared_rules.add(r_name)
        sid = f"{repo}:{fp}:{prefix}{r_name}:{lineno}"
        state.symbols.append(
            Symbol(
                sid,
                repo,
                r_name,
                "rego_rule",
                fp,
                lineno,
                sig,
                parent_symbol=state.pkg_name,
            )
        )
        state.active_rule = (r_name, idx)


def _collect_rego_blocks(state: _RegoState) -> None:
    for idx, cl in enumerate(state.clean_lines):
        stripped = cl.strip()
        if state.depth == 0 and stripped:
            _handle_top_level_line(state, idx, stripped)
        new_depth = max(0, state.depth + cl.count("{") - cl.count("}"))
        if state.active_rule is not None and new_depth == 0:
            r_name, start_idx = state.active_rule
            state.rule_blocks.append((r_name, start_idx, start_idx, idx))
            state.active_rule = None
        state.depth = new_depth

    if state.active_rule is not None:
        r_name, start_idx = state.active_rule
        state.rule_blocks.append(
            (r_name, start_idx, start_idx, len(state.clean_lines) - 1)
        )


def _rule_body_scan(scan: str, is_decl_line: bool) -> str:
    if not is_decl_line:
        return scan
    for sep in ("{", ":=", "="):
        if sep in scan:
            return scan.split(sep, 1)[1]
    return scan.split(" if ", 1)[1] if " if " in scan else ""


def _scan_rego_body_idents(
    state: _RegoState,
    rule_ctx: tuple[str, int],
    scan: str,
    seen_calls: set[tuple[str, int]],
) -> None:
    r_name, lineno = rule_ctx
    for m_id in _REGO_IDENT_RE.finditer(scan):
        ident = m_id.group(1)
        if ident in state.declared_rules:
            _add_call_edge(state, r_name, ident, lineno, seen_calls)


def _scan_rego_rule_line(
    state: _RegoState,
    block: tuple[str, int],
    li: int,
    seen_calls: set[tuple[str, int]],
) -> None:
    r_name, decl_idx = block
    line_text = state.clean_lines[li]
    if li == decl_idx:
        m_head = _REGO_HEAD_RE.match(line_text)
        scan = line_text[m_head.end() :] if m_head else line_text
    else:
        scan = line_text
    lineno = li + 1

    for pat in (_REGO_CALL_RE, _REGO_DATA_REF_RE):
        for m in pat.finditer(scan):
            target = m.group(1)
            if target not in _REGO_IGNORED_CALLS:
                _add_call_edge(state, r_name, target, lineno, seen_calls)

    if li > decl_idx or "{" in scan or " if " in scan or ":=" in scan:
        body_scan = _rule_body_scan(scan, li == decl_idx)
        _scan_rego_body_idents(state, (r_name, lineno), body_scan, seen_calls)


def extract_rego_symbols(
    repo_id: str, file_path: str, content: str
) -> tuple[list[Symbol], list[CallEdge]]:
    """Extract OPA Rego packages, rules, and intra-module rule call edges."""
    raw_lines = content.splitlines()
    if not raw_lines:
        return [], []
    clean_lines = align_stripped_lines(
        raw_lines, strip_comments_and_strings(content, "rego", keep_strings=False)
    )
    state = _RegoState(repo_id, file_path, raw_lines, clean_lines)
    _collect_rego_blocks(state)

    for r_name, decl_idx, s_idx, e_idx in state.rule_blocks:
        seen_calls: set[tuple[str, int]] = set()
        for li in range(s_idx, e_idx + 1):
            _scan_rego_rule_line(state, (r_name, decl_idx), li, seen_calls)
    return state.symbols, state.edges
