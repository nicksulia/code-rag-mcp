"""YAML, Helm template, and GitHub Actions workflow chunking and metadata extraction."""

import re
from dataclasses import dataclass, field
from typing import Any

from ...models.schema import ChunkType
from .._declarative import (
    HELM_INLINE_RE,
    HELM_LINE_RE,
    YAML_DOC_SEP_RE,
    clean_yaml_scalar,
    strip_yaml_comment,
)
from .annotations import AnnotationRules, partition_by_decl_indices
from .languages import SectionSpan, SymbolHint
from .splitter_core import subdivide_with_recursive_splitter, trim_span_lines

_YAML_KIND_RE = re.compile(r"^kind\s*:\s*(.+)$")
_YAML_METADATA_RE = re.compile(r"^metadata\s*:\s*$")
_YAML_NAME_RE = re.compile(r"^name\s*:\s*(.+)$")
_YAML_ON_RE = re.compile(r'^"?on"?\s*:')
_YAML_JOBS_RE = re.compile(r"^jobs\s*:\s*$")
_YAML_JOB_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:")
_YAML_TOP_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+\s*:")
_YAML_COMMENT_RULES = AnnotationRules(comment_prefixes=("#",))


@dataclass
class _YamlMetaState:
    kind: str | None = None
    meta_name: str | None = None
    workflow_name: str | None = None
    has_on: bool = False
    has_jobs: bool = False
    job_names: list[str] = field(default_factory=list)
    in_metadata: bool = False
    meta_child_indent: int | None = None
    in_jobs: bool = False
    job_child_indent: int | None = None


def _clean_static_scalar(value: str) -> str | None:
    cand = clean_yaml_scalar(value)
    return cand if cand and "{{" not in cand else None


def _handle_yaml_root_line(stripped: str, state: _YamlMetaState) -> None:
    state.in_metadata = False
    state.meta_child_indent = None
    state.in_jobs = False
    state.job_child_indent = None

    m_kind = _YAML_KIND_RE.match(stripped)
    if m_kind and state.kind is None:
        state.kind = _clean_static_scalar(m_kind.group(1))
        return
    if _YAML_METADATA_RE.match(stripped):
        state.in_metadata = True
        return
    m_name = _YAML_NAME_RE.match(stripped)
    if m_name and state.workflow_name is None:
        state.workflow_name = _clean_static_scalar(m_name.group(1))
        return
    if _YAML_ON_RE.match(stripped):
        state.has_on = True
        return
    if _YAML_JOBS_RE.match(stripped):
        state.has_jobs = True
        state.in_jobs = True


def _handle_yaml_metadata_line(
    stripped: str, indent: int, state: _YamlMetaState
) -> None:
    if state.meta_child_indent is None:
        state.meta_child_indent = indent
    if indent != state.meta_child_indent or state.meta_name is not None:
        return
    m_mname = _YAML_NAME_RE.match(stripped)
    if not m_mname:
        return
    cand = clean_yaml_scalar(m_mname.group(1))
    is_static = bool(cand and "{{" not in cand)
    is_partial_helm = bool("{{" in cand and HELM_INLINE_RE.sub("", cand).strip(" -_"))
    if is_static or is_partial_helm:
        state.meta_name = cand


def _handle_yaml_jobs_line(stripped: str, indent: int, state: _YamlMetaState) -> None:
    if state.job_child_indent is None:
        state.job_child_indent = indent
    if indent == state.job_child_indent:
        m_job = _YAML_JOB_KEY_RE.match(stripped)
        if m_job:
            state.job_names.append(m_job.group(1))


def extract_yaml_metadata(chunk_text: str) -> dict[str, Any]:
    """Extract Kubernetes/Crossplane metadata and GitHub Actions workflow info."""
    state = _YamlMetaState()
    for raw_line in chunk_text.splitlines():
        if YAML_DOC_SEP_RE.match(raw_line) or HELM_LINE_RE.match(raw_line):
            continue
        no_comment = strip_yaml_comment(raw_line)
        stripped = no_comment.strip()
        if not stripped:
            continue
        indent = len(no_comment) - len(no_comment.lstrip(" "))
        if indent == 0:
            _handle_yaml_root_line(stripped, state)
        elif state.in_metadata:
            _handle_yaml_metadata_line(stripped, indent, state)
        elif state.in_jobs:
            _handle_yaml_jobs_line(stripped, indent, state)

    return {
        "kind": state.kind,
        "meta_name": state.meta_name,
        "workflow_name": state.workflow_name,
        "is_workflow": state.has_jobs
        or (state.has_on and state.workflow_name is not None),
        "job_names": state.job_names,
    }


def detect_yaml_symbol(chunk_text: str) -> SymbolHint:
    """Detect Kubernetes resource `Kind:name` or workflow symbol for YAML chunks."""
    meta = extract_yaml_metadata(chunk_text)
    kind_val = meta["kind"]
    meta_name = meta["meta_name"]
    if kind_val:
        sym = f"{kind_val}:{meta_name}" if meta_name else kind_val
        return sym, ChunkType.CONFIG, None, None
    if meta["is_workflow"]:
        sym = meta["workflow_name"] or (
            meta["job_names"][0] if meta["job_names"] else None
        )
        return sym, ChunkType.CONFIG, None, None
    return None, ChunkType.CONFIG, None, None


def _find_jobs_section_start(
    raw_lines: list[str], start_idx: int, end_idx: int
) -> int | None:
    for idx in range(start_idx, end_idx + 1):
        no_comment = strip_yaml_comment(raw_lines[idx])
        stripped = no_comment.strip()
        if not stripped:
            continue
        indent = len(no_comment) - len(no_comment.lstrip(" "))
        if indent == 0 and _YAML_JOBS_RE.match(stripped):
            return idx
    return None


def _collect_workflow_job_entries(
    raw_lines: list[str], start_idx: int, end_idx: int
) -> list[tuple[int, str]]:
    jobs_idx = _find_jobs_section_start(raw_lines, start_idx, end_idx)
    if jobs_idx is None:
        return []

    job_indent: int | None = None
    job_entries: list[tuple[int, str]] = []
    for idx in range(jobs_idx + 1, end_idx + 1):
        no_comment = strip_yaml_comment(raw_lines[idx])
        stripped = no_comment.strip()
        if not stripped:
            continue
        indent = len(no_comment) - len(no_comment.lstrip(" "))
        if indent == 0:
            break
        if job_indent is None:
            job_indent = indent
        if indent == job_indent:
            m_job = _YAML_JOB_KEY_RE.match(stripped)
            if m_job:
                job_entries.append((idx, m_job.group(1)))
    return job_entries


def _match_job_name(
    s_line: int, e_line: int, job_idx_map: dict[int, str]
) -> str | None:
    for d_idx, j_name in job_idx_map.items():
        if s_line - 1 <= d_idx <= e_line - 1:
            return j_name
    return None


def split_yaml_workflow_jobs(
    raw_lines: list[str],
    bounds: tuple[int, int],
    workflow_name: str | None,
) -> list[SectionSpan]:
    """Split a GitHub Actions workflow document along `jobs` entry boundaries."""
    start_idx, end_idx = bounds
    job_entries = _collect_workflow_job_entries(raw_lines, start_idx, end_idx)
    if not job_entries:
        return []

    decl_indices = [j_idx for j_idx, _ in job_entries]
    spans = partition_by_decl_indices(
        raw_lines, decl_indices, bounds, _YAML_COMMENT_RULES
    )
    job_idx_map = dict(job_entries)
    results: list[SectionSpan] = []
    for s_line, e_line, text in spans:
        matched_job = _match_job_name(s_line, e_line, job_idx_map)
        hint: SymbolHint = (
            (matched_job, ChunkType.CONFIG, workflow_name, None)
            if matched_job
            else (workflow_name, ChunkType.CONFIG, None, None)
        )
        results.append((s_line, e_line, text, hint))
    return results


def _split_yaml_doc_ranges(raw_lines: list[str]) -> list[tuple[int, int]]:
    doc_ranges: list[tuple[int, int]] = []
    doc_start_idx = 0
    for idx, line in enumerate(raw_lines):
        if YAML_DOC_SEP_RE.match(line):
            if idx > doc_start_idx:
                doc_ranges.append((doc_start_idx, idx - 1))
            doc_start_idx = idx + 1
    if doc_start_idx <= len(raw_lines) - 1:
        doc_ranges.append((doc_start_idx, len(raw_lines) - 1))
    return doc_ranges


def _find_yaml_top_key_indices(
    raw_lines: list[str], start_idx: int, end_idx: int
) -> list[int]:
    indices: list[int] = []
    for idx in range(start_idx, end_idx + 1):
        line = raw_lines[idx]
        if HELM_LINE_RE.match(line) or not line or line[0].isspace():
            continue
        if not line.lstrip().startswith("#") and _YAML_TOP_KEY_RE.match(line):
            indices.append(idx)
    return indices


def _split_oversized_yaml_doc(
    raw_lines: list[str],
    trimmed: tuple[int, int, str],
    chunk_size: int,
    chunk_overlap: int,
) -> list[SectionSpan]:
    s_line, e_line, doc_text = trimmed
    meta = extract_yaml_metadata(doc_text)
    if meta["is_workflow"] and meta["job_names"]:
        job_sections = split_yaml_workflow_jobs(
            raw_lines, (s_line - 1, e_line - 1), meta["workflow_name"]
        )
        if job_sections:
            out: list[SectionSpan] = []
            for j_s, j_e, j_txt, j_hint in job_sections:
                out.extend(
                    subdivide_with_recursive_splitter(
                        (j_s, j_e, j_txt),
                        "yaml",
                        chunk_size,
                        chunk_overlap,
                        hint=j_hint,
                    )
                )
            return out

    top_keys = _find_yaml_top_key_indices(raw_lines, s_line - 1, e_line - 1)
    if len(top_keys) > 1:
        key_spans = partition_by_decl_indices(
            raw_lines, top_keys, (s_line - 1, e_line - 1), _YAML_COMMENT_RULES
        )
        out = []
        for k_span in key_spans:
            out.extend(
                subdivide_with_recursive_splitter(
                    k_span, "yaml", chunk_size, chunk_overlap
                )
            )
        return out

    return subdivide_with_recursive_splitter(trimmed, "yaml", chunk_size, chunk_overlap)


def split_yaml_sections_with_lines(
    content: str, chunk_size: int, chunk_overlap: int
) -> list[SectionSpan]:
    """Split multi-document YAML and oversized workflows into section spans."""
    raw_lines = content.splitlines()
    if not raw_lines:
        return []

    sections: list[SectionSpan] = []
    for d_start, d_end in _split_yaml_doc_ranges(raw_lines):
        trimmed = trim_span_lines(raw_lines, d_start, d_end)
        if not trimmed:
            continue
        s_line, e_line, doc_text = trimmed
        if len(doc_text) <= chunk_size:
            sections.append((s_line, e_line, doc_text, None))
        else:
            sections.extend(
                _split_oversized_yaml_doc(raw_lines, trimmed, chunk_size, chunk_overlap)
            )
    return sections


__all__ = [
    "detect_yaml_symbol",
    "extract_yaml_metadata",
    "split_yaml_sections_with_lines",
    "split_yaml_workflow_jobs",
]
