"""Comment, decorator, and attribute attachment helpers for section partitioning."""

import re
from dataclasses import dataclass

from .splitter_core import trim_span_lines

_CSHARP_ATTR_RE = re.compile(r"^\[[^\]]+\]$")

_BRACKET_DELTAS: dict[str, tuple[int, int, int]] = {
    ")": (1, 0, 0),
    "(": (-1, 0, 0),
    "]": (0, 1, 0),
    "[": (0, -1, 0),
    "}": (0, 0, 1),
    "{": (0, 0, -1),
}


@dataclass(frozen=True)
class AnnotationRules:
    """Language-specific rules for backward comment, decorator, and attribute attachment."""

    comment_prefixes: tuple[str, ...]
    allow_c_block_comments: bool = False
    allow_decorators: bool = False
    allow_rust_attrs: bool = False
    allow_csharp_attrs: bool = False


def _find_block_comment_start(
    lines: list[str], end_idx: int, floor_idx: int
) -> int | None:
    for idx in range(end_idx, floor_idx - 1, -1):
        pos = lines[idx].find("/*")
        if pos != -1:
            return idx if lines[idx][:pos].strip() == "" else None
    return None


def _is_single_line_annotation(stripped: str, rules: AnnotationRules) -> bool:
    if rules.comment_prefixes and stripped.startswith(rules.comment_prefixes):
        return True
    if rules.allow_decorators and stripped.startswith("@"):
        return True
    if rules.allow_rust_attrs and stripped.startswith(("#[", "#![")):
        return True
    return bool(rules.allow_csharp_attrs and _CSHARP_ATTR_RE.match(stripped))


def _step_bracket_depths(
    line: str, depths: tuple[int, int, int]
) -> tuple[int, int, int]:
    paren, bracket, brace = depths
    for ch in reversed(line):
        delta = _BRACKET_DELTAS.get(ch)
        if delta is not None:
            paren += delta[0]
            bracket += delta[1]
            brace += delta[2]
    return paren, bracket, brace


def _is_annotation_opener(stripped: str, rules: AnnotationRules) -> bool:
    return (
        (rules.allow_decorators and stripped.startswith("@"))
        or (rules.allow_rust_attrs and stripped.startswith(("#[", "#![")))
        or (rules.allow_csharp_attrs and stripped.startswith("["))
    )


def _match_multiline_annotation_start(
    lines: list[str],
    end_idx: int,
    floor_idx: int,
    rules: AnnotationRules,
) -> int | None:
    """Scan backward across balanced delimiters inside a multi-line decorator or attribute."""
    depths = (0, 0, 0)
    for idx in range(end_idx, floor_idx - 1, -1):
        stripped = lines[idx].strip()
        if not stripped and depths == (0, 0, 0):
            return None
        depths = _step_bracket_depths(lines[idx], depths)
        if depths[0] <= 0 and depths[1] <= 0 and depths[2] <= 0:
            return idx if _is_annotation_opener(stripped, rules) else None
    return None


def _is_multiline_annotation_end(stripped: str, rules: AnnotationRules) -> bool:
    if rules.allow_decorators and stripped.endswith((")", "})")):
        return True
    return bool(
        (rules.allow_rust_attrs or rules.allow_csharp_attrs) and stripped.endswith("]")
    )


def _step_block_or_multiline(
    lines: list[str],
    idx: int,
    floor_idx: int,
    rules: AnnotationRules,
) -> int | None:
    stripped = lines[idx].strip()
    if rules.allow_c_block_comments and stripped.endswith("*/"):
        return _find_block_comment_start(lines, idx, floor_idx)
    if _is_multiline_annotation_end(stripped, rules):
        return _match_multiline_annotation_start(lines, idx, floor_idx, rules)
    return None


def walk_back_annotations(
    lines: list[str],
    decl_idx: int,
    floor_idx: int,
    rules: AnnotationRules,
) -> int:
    """Walk backward from `decl_idx` down to `floor_idx` to absorb leading annotations."""
    start_idx = decl_idx
    idx = decl_idx - 1

    while idx >= floor_idx:
        stripped = lines[idx].strip()
        if not stripped:
            break
        if _is_single_line_annotation(stripped, rules):
            start_idx = idx
            idx -= 1
            continue
        next_idx = _step_block_or_multiline(lines, idx, floor_idx, rules)
        if next_idx is None:
            break
        start_idx = next_idx
        idx = next_idx - 1

    return start_idx


def _collect_attached_starts(
    raw_lines: list[str],
    decl_indices: list[int],
    bounds: tuple[int, int],
    rules: AnnotationRules,
) -> list[int]:
    attached_starts: list[int] = []
    floor_idx, end_idx = bounds
    for decl_idx in decl_indices:
        if decl_idx < floor_idx or decl_idx > end_idx:
            continue
        a_start = walk_back_annotations(raw_lines, decl_idx, floor_idx, rules)
        if not attached_starts or a_start > attached_starts[-1]:
            attached_starts.append(a_start)
            floor_idx = decl_idx + 1
    return attached_starts


def partition_by_decl_indices(
    raw_lines: list[str],
    decl_indices: list[int],
    bounds: tuple[int, int],
    rules: AnnotationRules,
) -> list[tuple[int, int, str]]:
    """Attach annotations backward per declaration and partition `[start_idx, end_idx]`."""
    start_idx, end_idx = bounds
    attached_starts = _collect_attached_starts(raw_lines, decl_indices, bounds, rules)
    if not attached_starts:
        trimmed = trim_span_lines(raw_lines, start_idx, end_idx)
        return [trimmed] if trimmed else []

    spans: list[tuple[int, int, str]] = []
    if attached_starts[0] > start_idx:
        preamble = trim_span_lines(raw_lines, start_idx, attached_starts[0] - 1)
        if preamble:
            spans.append(preamble)

    for idx, s_idx in enumerate(attached_starts):
        e_idx = (
            attached_starts[idx + 1] - 1 if idx + 1 < len(attached_starts) else end_idx
        )
        section = trim_span_lines(raw_lines, s_idx, e_idx)
        if section:
            spans.append(section)
    return spans


def _extract_block_brace_doc(lines: list[str]) -> str | None:
    buf: list[str] = []
    for line in lines:
        stripped = line.strip()
        cleaned = stripped.lstrip("/*").rstrip("*/").strip().lstrip("*").strip()
        if cleaned:
            buf.append(cleaned)
        if "*/" in stripped:
            break
    return " ".join(buf).strip() or None


def _extract_line_brace_doc(lines: list[str]) -> str | None:
    buf: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("///", "//!")):
            buf.append(stripped[3:].strip())
        elif stripped.startswith("//"):
            buf.append(stripped[2:].strip())
        else:
            break
    return " ".join(part for part in buf if part).strip() or None


def extract_leading_brace_doc(chunk_text: str) -> str | None:
    """Extract leading JSDoc, Javadoc, Rust, or Go comment summary from a chunk."""
    lines = chunk_text.splitlines()
    if not lines:
        return None
    first = lines[0].strip()
    if first.startswith(("/**", "/*")):
        return _extract_block_brace_doc(lines)
    if first.startswith(("///", "//!", "//")):
        return _extract_line_brace_doc(lines)
    return None


__all__ = [
    "AnnotationRules",
    "extract_leading_brace_doc",
    "partition_by_decl_indices",
    "walk_back_annotations",
]
