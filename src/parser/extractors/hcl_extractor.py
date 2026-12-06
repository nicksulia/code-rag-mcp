"""HCL / Terraform block symbol and `TF_REF` dependency extractor."""

import re
from dataclasses import dataclass, field

from ...models.schema import CallEdge, Symbol
from .._declarative import (
    HCL_BARE_RE,
    HCL_RESOURCE_RE,
    HCL_SINGLE_RE,
    align_stripped_lines,
    update_heredoc_state,
)
from .._utils import strip_comments_and_strings

_HCL_SINGLE_KIND_MAP: dict[str, tuple[str, str]] = {
    "module": ("module", "tf_module"),
    "variable": ("var", "tf_variable"),
    "output": ("output", "tf_output"),
    "provider": ("provider", "tf_provider"),
}
_TF_VAR_RE = re.compile(r"\bvar\.([A-Za-z0-9_-]+)\b")
_TF_MOD_RE = re.compile(r"\bmodule\.([A-Za-z0-9_-]+)\b")
_TF_DATA_RE = re.compile(r"\bdata\.([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)\b")
_TF_RES_RE = re.compile(r"\b([A-Za-z0-9_]+\.[A-Za-z0-9_-]+)\b")


@dataclass(slots=True)
class _HclState:
    repo_id: str
    file_path: str
    raw_lines: list[str]
    cf_lines: list[str]
    ns_lines: list[str]
    symbols: list[Symbol] = field(default_factory=list)
    edges: list[CallEdge] = field(default_factory=list)
    blocks: list[tuple[str, int, int]] = field(default_factory=list)
    declared_resources: set[str] = field(default_factory=set)


def _parse_hcl_block_header(cf_strip: str) -> tuple[str | None, str | None, bool]:
    if m_res := HCL_RESOURCE_RE.match(cf_strip):
        b_cat, b_type, b_name = m_res.group(1), m_res.group(2), m_res.group(3)
        if b_cat == "resource":
            return f"{b_type}.{b_name}", "tf_resource", True
        return f"data.{b_type}.{b_name}", "tf_data", False
    if m_single := HCL_SINGLE_RE.match(cf_strip):
        prefix, block_kind = _HCL_SINGLE_KIND_MAP[m_single.group(1)]
        return f"{prefix}.{m_single.group(2)}", block_kind, False
    if m_bare := HCL_BARE_RE.match(cf_strip):
        return m_bare.group(1), None, False
    return None, None, False


def _maybe_open_hcl_block(
    state: _HclState, idx: int, raw_line: str
) -> tuple[str, int] | None:
    cf_strip = state.cf_lines[idx].strip()
    if not cf_strip:
        return None
    block_sym, block_kind, is_res = _parse_hcl_block_header(cf_strip)
    if is_res and block_sym is not None:
        state.declared_resources.add(block_sym)
    if block_sym is None:
        return None
    if block_kind is not None:
        sid = f"{state.repo_id}:{state.file_path}:{block_sym}"
        sym = Symbol(
            sid,
            state.repo_id,
            block_sym,
            block_kind,
            state.file_path,
            idx + 1,
            raw_line.strip()[:100],
        )
        state.symbols.append(sym)
    return (block_sym, idx)


def _collect_hcl_blocks(state: _HclState) -> None:
    depth = 0
    heredoc_end: str | None = None
    heredoc_indent = False
    active_block: tuple[str, int] | None = None

    for idx, raw_line in enumerate(state.raw_lines):
        in_hd, heredoc_end, heredoc_indent = update_heredoc_state(
            raw_line, heredoc_end, heredoc_indent
        )
        if in_hd:
            continue
        if depth == 0:
            opened = _maybe_open_hcl_block(state, idx, raw_line)
            if opened is not None:
                active_block = opened

        ns = state.ns_lines[idx]
        depth = max(0, depth + ns.count("{") - ns.count("}"))
        if (
            active_block is not None
            and depth == 0
            and ("{" in ns or idx > active_block[1])
        ):
            state.blocks.append((active_block[0], active_block[1], idx))
            active_block = None

    if active_block is not None:
        state.blocks.append(
            (active_block[0], active_block[1], len(state.raw_lines) - 1)
        )


def _collect_line_targets(scan_line: str, declared_resources: set[str]) -> list[str]:
    targets = [f"var.{m.group(1)}" for m in _TF_VAR_RE.finditer(scan_line)]
    targets.extend(f"module.{m.group(1)}" for m in _TF_MOD_RE.finditer(scan_line))
    targets.extend(f"data.{m.group(1)}" for m in _TF_DATA_RE.finditer(scan_line))
    for m_res in _TF_RES_RE.finditer(scan_line):
        cand = m_res.group(1)
        if cand in declared_resources:
            targets.append(cand)
    return targets


def _emit_hcl_block_refs(
    state: _HclState, block_sym: str, s_idx: int, e_idx: int
) -> None:
    seen_refs: set[tuple[str, int]] = set()
    repo, fp = state.repo_id, state.file_path
    for li in range(s_idx, e_idx + 1):
        scan_line = state.cf_lines[li]
        if li == s_idx:
            scan_line = scan_line.split("{", 1)[1] if "{" in scan_line else ""
        if not scan_line.strip():
            continue
        lineno = li + 1
        for target in _collect_line_targets(scan_line, state.declared_resources):
            if target == block_sym or (target, lineno) in seen_refs:
                continue
            seen_refs.add((target, lineno))
            eid = f"{repo}:{fp}:{lineno}:TF_REF:{block_sym}->{target}"
            state.edges.append(
                CallEdge(eid, repo, fp, block_sym, None, None, target, "TF_REF", lineno)
            )


def extract_hcl_symbols(
    repo_id: str, file_path: str, content: str
) -> tuple[list[Symbol], list[CallEdge]]:
    """Extract Terraform/HCL block symbols and `TF_REF` dependency edges."""
    raw_lines = content.splitlines()
    if not raw_lines:
        return [], []
    cf_lines = align_stripped_lines(
        raw_lines, strip_comments_and_strings(content, "hcl", keep_strings=True)
    )
    ns_lines = align_stripped_lines(
        raw_lines, strip_comments_and_strings(content, "hcl", keep_strings=False)
    )
    state = _HclState(repo_id, file_path, raw_lines, cf_lines, ns_lines)
    _collect_hcl_blocks(state)
    for block_sym, s_idx, e_idx in state.blocks:
        _emit_hcl_block_refs(state, block_sym, s_idx, e_idx)
    return state.symbols, state.edges
