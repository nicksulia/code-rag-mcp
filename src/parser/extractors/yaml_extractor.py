"""Declarative YAML extractor for OpenAPI, K8s/Crossplane/ArgoCD, GHA, and env."""

import re
from dataclasses import dataclass, field

from ...models.routes import join_route_paths
from ...models.schema import CallEdge, Symbol
from .._declarative import (
    HELM_LINE_RE,
    YAML_DOC_SEP_RE,
    YAML_REF_BLOCK_RE,
    clean_yaml_scalar,
    strip_yaml_comment,
)
from .routes import EndpointSink, emit_api_endpoint

_OPENAPI_HDR_RE = re.compile(r"^(?:openapi|swagger)\s*:")
_BASE_PATH_RE = re.compile(r"^basePath\s*:\s*(.+)$")
_PATHS_HDR_RE = re.compile(r"^paths\s*:\s*$")
_OP_VERB_RE = re.compile(
    r"^(get|post|put|delete|patch|head|options)\s*:\s*(?:#.*)?$", re.IGNORECASE
)
_KIND_RE = re.compile(r"^kind\s*:\s*(.+)$")
_METADATA_RE = re.compile(r"^metadata\s*:\s*$")
_NAME_RE = re.compile(r"^name\s*:\s*(.+)$")
_JOBS_RE = re.compile(r"^jobs\s*:\s*$")
_JOB_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:")
_ENV_HDR_RE = re.compile(r"^(?:-\s+)?(env|environment)\s*:\s*$")
_ENV_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_K8S_ENV_NAME_RE = re.compile(r"^-\s+name\s*:\s*(.+)$")
_LIST_ENV_RE = re.compile(r"^-\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s*=.*)?$")
_MAP_ENV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:")

_YAML_REF_PREFIX_MAP: dict[str, str] = {
    "compositionRef": "Composition:",
    "compositeTypeRef": "",
    "configMapRef": "ConfigMap:",
    "configMapKeyRef": "ConfigMap:",
    "secretRef": "Secret:",
    "secretKeyRef": "Secret:",
}

_CleanLine = tuple[int, int, str, str]  # (lineno, indent, stripped, no_comment)


@dataclass(slots=True)
class _YamlDocContext:
    repo_id: str
    file_path: str
    symbols: list[Symbol] = field(default_factory=list)
    edges: list[CallEdge] = field(default_factory=list)


@dataclass(slots=True)
class _OpenApiYamlState:
    is_openapi: bool = False
    base_path: str = ""
    in_paths: bool = False
    path_indent: int | None = None
    current_path: str | None = None
    op_indent: int | None = None
    ops: list[tuple[int, str, str]] = field(default_factory=list)


def _split_yaml_docs(raw_lines: list[str]) -> list[list[tuple[int, str]]]:
    docs: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    for idx, line in enumerate(raw_lines):
        if YAML_DOC_SEP_RE.match(line):
            if current:
                docs.append(current)
                current = []
        else:
            current.append((idx + 1, line))
    if current:
        docs.append(current)
    return docs


def _preprocess_yaml_lines(doc_lines: list[tuple[int, str]]) -> list[_CleanLine]:
    clean: list[_CleanLine] = []
    for lineno, raw_line in doc_lines:
        if HELM_LINE_RE.match(raw_line):
            continue
        no_comment = strip_yaml_comment(raw_line)
        stripped = no_comment.strip()
        if not stripped:
            continue
        indent = len(no_comment) - len(no_comment.lstrip(" "))
        clean.append((lineno, indent, stripped, no_comment))
    return clean


def _step_openapi_path_line(
    state: _OpenApiYamlState, lineno: int, indent: int, stripped: str
) -> None:
    if state.path_indent is None:
        state.path_indent = indent
    if indent == state.path_indent:
        state.current_path = None
        state.op_indent = None
        if stripped.endswith(":"):
            cand = clean_yaml_scalar(stripped[:-1])
            if cand.startswith("/"):
                state.current_path = cand
        return
    if state.current_path is not None:
        if state.op_indent is None:
            state.op_indent = indent
        if indent == state.op_indent:
            m_op = _OP_VERB_RE.match(stripped)
            if m_op:
                state.ops.append((lineno, m_op.group(1).upper(), state.current_path))


def _extract_openapi_yaml(ctx: _YamlDocContext, clean_lines: list[_CleanLine]) -> None:
    state = _OpenApiYamlState()
    for lineno, indent, stripped, _ in clean_lines:
        if indent == 0:
            state.in_paths = False
            state.path_indent = None
            state.current_path = None
            state.op_indent = None
            if _OPENAPI_HDR_RE.match(stripped):
                state.is_openapi = True
            elif m_bp := _BASE_PATH_RE.match(stripped):
                state.base_path = clean_yaml_scalar(m_bp.group(1))
            elif _PATHS_HDR_RE.match(stripped):
                state.in_paths = True
        elif state.in_paths and state.is_openapi:
            _step_openapi_path_line(state, lineno, indent, stripped)

    if state.is_openapi and state.ops:
        ep_sink = EndpointSink(ctx.repo_id, ctx.file_path, symbols=ctx.symbols)
        for op_ln, method, raw_path in state.ops:
            full_path = join_route_paths(state.base_path, raw_path)
            emit_api_endpoint(
                ep_sink, method, full_path, op_ln, f"openapi {method} {raw_path}"
            )


def _clean_non_template_scalar(raw_val: str) -> str | None:
    cand = clean_yaml_scalar(raw_val)
    return cand if cand and "{{" not in cand else None


@dataclass(slots=True)
class _K8sMetaState:
    kind_val: str | None = None
    kind_line: int | None = None
    meta_name: str | None = None
    in_metadata: bool = False
    meta_child_indent: int | None = None


def _step_k8s_line(state: _K8sMetaState, item: _CleanLine) -> None:
    lineno, indent, stripped, _ = item
    if indent == 0:
        state.in_metadata = bool(_METADATA_RE.match(stripped))
        state.meta_child_indent = None
        if (m_kind := _KIND_RE.match(stripped)) and state.kind_val is None:
            cand = _clean_non_template_scalar(m_kind.group(1))
            if cand:
                state.kind_val, state.kind_line = cand, lineno
        return
    if state.in_metadata:
        if state.meta_child_indent is None:
            state.meta_child_indent = indent
        if (
            indent == state.meta_child_indent
            and state.meta_name is None
            and (m_mn := _NAME_RE.match(stripped))
        ):
            state.meta_name = _clean_non_template_scalar(m_mn.group(1))


def _extract_k8s_resource(
    ctx: _YamlDocContext, clean_lines: list[_CleanLine]
) -> str | None:
    state = _K8sMetaState()
    for item in clean_lines:
        _step_k8s_line(state, item)
    if not state.kind_val or state.kind_line is None:
        return None
    doc_sym = (
        f"{state.kind_val}:{state.meta_name}" if state.meta_name else state.kind_val
    )
    sig = f"{state.kind_val}: {state.meta_name}" if state.meta_name else state.kind_val
    sid = f"{ctx.repo_id}:{ctx.file_path}:{doc_sym}:{state.kind_line}"
    sym = Symbol(
        sid, ctx.repo_id, doc_sym, "k8s_resource", ctx.file_path, state.kind_line, sig
    )
    ctx.symbols.append(sym)
    return doc_sym


@dataclass(slots=True)
class _GhaState:
    wf_name: str | None = None
    wf_line: int | None = None
    jobs_found: bool = False
    in_jobs: bool = False
    job_child_indent: int | None = None
    job_entries: list[tuple[int, str]] = field(default_factory=list)


def _step_gha_line(state: _GhaState, item: _CleanLine) -> None:
    lineno, indent, stripped, _ = item
    if indent == 0:
        state.in_jobs = bool(_JOBS_RE.match(stripped))
        state.jobs_found = state.jobs_found or state.in_jobs
        state.job_child_indent = None
        if (m_name := _NAME_RE.match(stripped)) and state.wf_name is None:
            cand = _clean_non_template_scalar(m_name.group(1))
            if cand:
                state.wf_name, state.wf_line = cand, lineno
        return
    if state.in_jobs:
        if state.job_child_indent is None:
            state.job_child_indent = indent
        if indent == state.job_child_indent and (m_job := _JOB_KEY_RE.match(stripped)):
            state.job_entries.append((lineno, m_job.group(1)))


def _emit_gha_symbols(ctx: _YamlDocContext, state: _GhaState) -> None:
    repo, fp = ctx.repo_id, ctx.file_path
    if state.wf_name and state.wf_line is not None:
        sid = f"{repo}:{fp}:workflow:{state.wf_name}"
        sym = Symbol(
            sid,
            repo,
            state.wf_name,
            "github_workflow",
            fp,
            state.wf_line,
            f"workflow {state.wf_name}",
        )
        ctx.symbols.append(sym)
    for j_line, j_name in state.job_entries:
        sid = f"{repo}:{fp}:job:{j_name}:{j_line}"
        sym = Symbol(
            sid,
            repo,
            j_name,
            "github_job",
            fp,
            j_line,
            f"job {j_name}",
            parent_symbol=state.wf_name,
        )
        ctx.symbols.append(sym)


def _extract_gha_workflow(ctx: _YamlDocContext, clean_lines: list[_CleanLine]) -> None:
    state = _GhaState()
    for item in clean_lines:
        _step_gha_line(state, item)
    if state.jobs_found:
        _emit_gha_symbols(ctx, state)


@dataclass(slots=True)
class _YamlEnvState:
    repo_id: str
    file_path: str
    parent_symbol: str | None
    symbols: list[Symbol]
    hdr_indent: int | None = None
    child_indent: int | None = None
    seen: set[tuple[str, int]] = field(default_factory=set)


def _extract_env_var_from_line(stripped: str, is_seq: bool) -> str | None:
    if is_seq:
        if m_k8s := _K8S_ENV_NAME_RE.match(stripped):
            return clean_yaml_scalar(m_k8s.group(1))
        if m_list := _LIST_ENV_RE.match(stripped):
            return m_list.group(1)
        return None
    m_map = _MAP_ENV_RE.match(stripped)
    return m_map.group(1) if m_map else None


def _step_yaml_env_line(state: _YamlEnvState, item: _CleanLine) -> None:
    lineno, indent, stripped, _ = item
    is_seq = stripped.startswith("- ")
    key_indent = indent + 2 if is_seq else indent
    if state.hdr_indent is not None and (
        indent < state.hdr_indent or (not is_seq and indent <= state.hdr_indent)
    ):
        state.hdr_indent, state.child_indent = None, None
    if _ENV_HDR_RE.match(stripped):
        state.hdr_indent, state.child_indent = key_indent, None
        return
    if state.hdr_indent is None:
        return
    if state.child_indent is None:
        state.child_indent = indent
    if indent != state.child_indent:
        return
    var_name = _extract_env_var_from_line(stripped, is_seq)
    if (
        not var_name
        or not _ENV_IDENT_RE.match(var_name)
        or (var_name, lineno) in state.seen
    ):
        return
    state.seen.add((var_name, lineno))
    sid = f"{state.repo_id}:{state.file_path}:env:{var_name}:{lineno}"
    state.symbols.append(
        Symbol(
            sid,
            state.repo_id,
            var_name,
            "env_config",
            state.file_path,
            lineno,
            f"env {var_name}",
            parent_symbol=state.parent_symbol,
        )
    )


def extract_yaml_env_symbols(
    repo_id: str,
    file_path: str,
    doc_lines: list[tuple[int, str]],
    parent_symbol: str | None,
    symbols: list[Symbol],
) -> None:
    """Extract `env_config` symbols from K8s/Helm/Compose env blocks."""
    state = _YamlEnvState(repo_id, file_path, parent_symbol, symbols)
    for item in _preprocess_yaml_lines(doc_lines):
        _step_yaml_env_line(state, item)


def _format_yaml_ref_target(ref_key: str, raw_val: str) -> str | None:
    val = clean_yaml_scalar(raw_val)
    if not val or "{{" in val or ref_key not in _YAML_REF_PREFIX_MAP:
        return None
    return f"{_YAML_REF_PREFIX_MAP[ref_key]}{val}"


def _emit_yaml_ref(
    ctx: _YamlDocContext,
    doc_symbol: str,
    ref_info: tuple[str, str, int],
    seen: set[tuple[str, int]],
) -> None:
    ref_key, raw_val, lineno = ref_info
    target = _format_yaml_ref_target(ref_key, raw_val)
    if target is None or (target, lineno) in seen:
        return
    seen.add((target, lineno))
    repo, fp = ctx.repo_id, ctx.file_path
    eid = f"{repo}:{fp}:{lineno}:YAML_REF:{doc_symbol}->{target}"
    ctx.edges.append(
        CallEdge(eid, repo, fp, doc_symbol, None, None, target, "YAML_REF", lineno)
    )


def _step_yaml_ref_line(
    ctx: _YamlDocContext,
    doc_symbol: str,
    item: _CleanLine,
    active_ref: tuple[str, int] | None,
    seen_edges: set[tuple[str, int]],
) -> tuple[str, int] | None:
    lineno, indent, stripped, no_comment = item
    key_indent = indent + 2 if stripped.startswith("- ") else indent
    if active_ref is not None and indent <= active_ref[1]:
        active_ref = None
    if m_ref := YAML_REF_BLOCK_RE.match(no_comment):
        ref_key, rest = m_ref.group(1), m_ref.group(2).strip()
        if not rest.startswith("{"):
            return (ref_key, key_indent)
        fld = "kind" if ref_key == "compositeTypeRef" else "name"
        if m_in := re.search(rf"\b{fld}\s*:\s*([^,\}}]+)", rest):
            _emit_yaml_ref(
                ctx, doc_symbol, (ref_key, m_in.group(1), lineno), seen_edges
            )
        return None
    if active_ref is not None:
        ref_key, _ = active_ref
        fld = "kind" if ref_key == "compositeTypeRef" else "name"
        if m_fld := re.match(rf"^{fld}\s*:\s*(.+)$", stripped):
            _emit_yaml_ref(
                ctx, doc_symbol, (ref_key, m_fld.group(1), lineno), seen_edges
            )
    return active_ref


def extract_yaml_refs(
    repo_id: str,
    file_path: str,
    doc_lines: list[tuple[int, str]],
    doc_symbol: str,
    edges: list[CallEdge],
) -> None:
    """Extract `YAML_REF` edges for ConfigMap, Secret, and Crossplane refs."""
    ctx = _YamlDocContext(repo_id, file_path, edges=edges)
    active_ref: tuple[str, int] | None = None
    seen_edges: set[tuple[str, int]] = set()
    for item in _preprocess_yaml_lines(doc_lines):
        active_ref = _step_yaml_ref_line(ctx, doc_symbol, item, active_ref, seen_edges)


def extract_yaml_symbols(
    repo_id: str, file_path: str, content: str
) -> tuple[list[Symbol], list[CallEdge]]:
    """Extract OpenAPI, K8s/Crossplane, GitHub Actions, and env symbols from YAML."""
    raw_lines = content.splitlines()
    if not raw_lines:
        return [], []
    ctx = _YamlDocContext(repo_id, file_path)
    for doc_lines in _split_yaml_docs(raw_lines):
        clean_lines = _preprocess_yaml_lines(doc_lines)
        _extract_openapi_yaml(ctx, clean_lines)
        doc_symbol = _extract_k8s_resource(ctx, clean_lines)
        if doc_symbol is not None:
            extract_yaml_refs(repo_id, file_path, doc_lines, doc_symbol, ctx.edges)
        else:
            _extract_gha_workflow(ctx, clean_lines)
        extract_yaml_env_symbols(repo_id, file_path, doc_lines, doc_symbol, ctx.symbols)
    return ctx.symbols, ctx.edges
