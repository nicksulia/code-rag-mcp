"""Declarative (SQL, Rego, HCL), Markdown, and generic section chunkers."""

import re
from collections.abc import Callable

from ...models.schema import ChunkType
from .._declarative import (
    HCL_BARE_RE,
    HCL_BLOCK_START_RE,
    HCL_RESOURCE_RE,
    HCL_SINGLE_RE,
    REGO_DEFAULT_RE,
    REGO_NON_RULE_KEYWORDS,
    REGO_PACKAGE_RE,
    REGO_RULE_RE,
    SQL_ALTER_RE,
    SQL_CREATE_RE,
    SQL_DDL_START_RE,
    align_stripped_lines,
    extract_leading_line_doc,
    update_heredoc_state,
)
from .._utils import strip_comments_and_strings
from .annotations import (
    AnnotationRules,
    extract_leading_brace_doc,
    partition_by_decl_indices,
)
from .brace_chunker import (
    _BRACE_LANGUAGES,
    detect_go_symbol,
    detect_java_csharp_symbol,
    detect_python_fallback_symbol,
    detect_rust_symbol,
    detect_ts_js_symbol,
    split_brace_sections_with_lines,
)
from .languages import SectionSpan, SupportedLanguage, SymbolHint
from .splitter_core import subdivide_with_recursive_splitter
from .yaml_chunker import detect_yaml_symbol, split_yaml_sections_with_lines

_PY_TRIPLE_DOC_RE = re.compile(r'"""(.*?)"""|\'\'\'(.*?)\'\'\'', re.DOTALL)
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+(.+)$")
_WS_RE = re.compile(r"\s+")
_PY_SECTION_SPLIT_RE = re.compile(r"(?=\n(?:class|def|async def)\s+)")
_MD_SECTION_SPLIT_RE = re.compile(r"(?=\n#{1,6}\s+)")
_BLANK_SECTION_SPLIT_RE = re.compile(r"(?=\n\n)")

_SQL_ANNOTATION_RULES = AnnotationRules(
    comment_prefixes=("--",), allow_c_block_comments=True
)
_REGO_ANNOTATION_RULES = AnnotationRules(comment_prefixes=("#",))
_HCL_ANNOTATION_RULES = AnnotationRules(
    comment_prefixes=("#", "//"), allow_c_block_comments=True
)


def detect_sql_symbol(chunk_text: str) -> SymbolHint:
    """Detect SQL DDL/DML object name and leading `--` comment summary."""
    docstring = extract_leading_line_doc(chunk_text, ("--",))
    clean = strip_comments_and_strings(chunk_text, "sql", keep_strings=True)

    m_create = SQL_CREATE_RE.search(clean)
    if m_create:
        obj_type = _WS_RE.sub(" ", m_create.group(1).upper())
        c_type = (
            ChunkType.FUNCTION
            if obj_type in ("FUNCTION", "PROCEDURE")
            else ChunkType.STRUCT
        )
        return m_create.group(2), c_type, None, docstring

    m_alter = SQL_ALTER_RE.search(clean)
    if m_alter:
        return m_alter.group(1), ChunkType.STRUCT, None, docstring

    return None, ChunkType.BLOCK, None, docstring


def _match_rego_line(
    stripped: str, pkg_name: str | None, docstring: str | None
) -> tuple[SymbolHint | None, str | None]:
    m_pkg = REGO_PACKAGE_RE.match(stripped)
    if m_pkg:
        return None, m_pkg.group(1)
    if stripped.startswith("import "):
        return None, pkg_name
    m_def = REGO_DEFAULT_RE.match(stripped)
    if m_def:
        return (m_def.group(1), ChunkType.CONFIG, pkg_name, docstring), pkg_name
    m_rule = REGO_RULE_RE.match(stripped)
    if m_rule and m_rule.group(1) not in REGO_NON_RULE_KEYWORDS:
        return (m_rule.group(1), ChunkType.FUNCTION, pkg_name, docstring), pkg_name
    return None, pkg_name


def detect_rego_symbol(
    chunk_text: str, default_package: str | None = None
) -> SymbolHint:
    """Detect Rego package, default decision, or rule symbol."""
    docstring = extract_leading_line_doc(chunk_text, ("#",))
    clean = strip_comments_and_strings(chunk_text, "rego", keep_strings=True)
    pkg_name = default_package

    for line in clean.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        hint, pkg_name = _match_rego_line(stripped, pkg_name, docstring)
        if hint is not None:
            return hint

    if pkg_name:
        return pkg_name, ChunkType.MODULE, None, docstring
    return None, ChunkType.BLOCK, None, docstring


def _match_hcl_line(stripped: str, docstring: str | None) -> SymbolHint:
    m_res = HCL_RESOURCE_RE.match(stripped)
    if m_res:
        kind, b_type, b_name = m_res.group(1), m_res.group(2), m_res.group(3)
        sym = f"{b_type}.{b_name}" if kind == "resource" else f"data.{b_type}.{b_name}"
        return sym, ChunkType.CONFIG, None, docstring
    m_single = HCL_SINGLE_RE.match(stripped)
    if m_single:
        kind, b_name = m_single.group(1), m_single.group(2)
        prefix = "var" if kind == "variable" else kind
        return f"{prefix}.{b_name}", ChunkType.CONFIG, None, docstring
    m_bare = HCL_BARE_RE.match(stripped)
    if m_bare:
        return m_bare.group(1), ChunkType.CONFIG, None, docstring
    return None


def detect_hcl_symbol(chunk_text: str) -> SymbolHint:
    """Detect Terraform/HCL resource, data, module, variable, output, or bare block."""
    docstring = extract_leading_line_doc(chunk_text, ("#", "//"))
    clean = strip_comments_and_strings(chunk_text, "hcl", keep_strings=True)

    for line in clean.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        hint = _match_hcl_line(stripped, docstring)
        if hint is not None:
            return hint
    return None, ChunkType.CONFIG, None, docstring


def _extract_docstring_for_language(chunk_text: str, language: str) -> str | None:
    if language == "python":
        m_doc = _PY_TRIPLE_DOC_RE.search(chunk_text)
        return (m_doc.group(1) or m_doc.group(2) or "").strip() if m_doc else None
    if language in _BRACE_LANGUAGES:
        return extract_leading_brace_doc(chunk_text)
    return None


def _detect_markdown_symbol(lines: list[str], docstring: str | None) -> SymbolHint:
    for line in lines:
        m_hd = _MD_HEADING_RE.match(line.strip())
        if m_hd:
            return m_hd.group(1).strip(), ChunkType.DOC, None, docstring
    return None, ChunkType.BLOCK, None, docstring


type _BraceDetectorFn = Callable[[str, str, str | None], SymbolHint]

_BRACE_DETECTORS: dict[str, _BraceDetectorFn] = {
    SupportedLanguage.TYPESCRIPT.value: detect_ts_js_symbol,
    SupportedLanguage.JAVASCRIPT.value: detect_ts_js_symbol,
    SupportedLanguage.GO.value: lambda text, _lang, doc: detect_go_symbol(text, doc),
    SupportedLanguage.RUST.value: lambda text, _lang, doc: detect_rust_symbol(
        text, doc
    ),
    SupportedLanguage.JAVA.value: detect_java_csharp_symbol,
    SupportedLanguage.CSHARP.value: detect_java_csharp_symbol,
}

_DECLARATIVE_DETECTORS: dict[str, Callable[[str], SymbolHint]] = {
    SupportedLanguage.YAML.value: detect_yaml_symbol,
    SupportedLanguage.SQL.value: detect_sql_symbol,
    SupportedLanguage.REGO.value: detect_rego_symbol,
    SupportedLanguage.HCL.value: detect_hcl_symbol,
}


def detect_symbol_and_type(chunk_text: str, language: str) -> SymbolHint:
    """Infer `(symbol_name, chunk_type, parent_symbol, docstring)` for any language."""
    lines = [line for line in chunk_text.splitlines() if line.strip()]
    if not lines:
        return None, ChunkType.BLOCK, None, None

    docstring = _extract_docstring_for_language(chunk_text, language)
    if language == SupportedLanguage.PYTHON.value:
        return detect_python_fallback_symbol(lines, docstring)

    brace_detector = _BRACE_DETECTORS.get(language)
    if brace_detector is not None:
        return brace_detector(chunk_text, language, docstring)

    decl_detector = _DECLARATIVE_DETECTORS.get(language)
    if decl_detector is not None:
        return decl_detector(chunk_text)

    if language == SupportedLanguage.MARKDOWN.value:
        return _detect_markdown_symbol(lines, docstring)

    return None, ChunkType.BLOCK, None, docstring


def _subdivide_spans(
    spans: list[tuple[int, int, str]],
    language: str,
    chunk_size: int,
    chunk_overlap: int,
    hint_fn: Callable[[str], SymbolHint] | None = None,
) -> list[SectionSpan]:
    sections: list[SectionSpan] = []
    for span in spans:
        hint = hint_fn(span[2]) if hint_fn is not None else None
        sections.extend(
            subdivide_with_recursive_splitter(
                span, language, chunk_size, chunk_overlap, hint=hint
            )
        )
    return sections


def _find_sql_decl_indices(clean_lines: list[str]) -> list[int]:
    decl_indices: list[int] = []
    stmt_open = False
    paren_depth = 0

    for idx, cl in enumerate(clean_lines):
        stripped = cl.strip()
        if not stripped:
            continue
        if paren_depth == 0:
            m_kw = SQL_DDL_START_RE.match(stripped)
            if m_kw and (
                not stmt_open or m_kw.group(1).upper() in ("CREATE", "ALTER", "DROP")
            ):
                decl_indices.append(idx)
                stmt_open = True
        paren_depth = max(0, paren_depth + cl.count("(") - cl.count(")"))
        if paren_depth == 0 and cl.rstrip().endswith(";"):
            stmt_open = False

    return decl_indices


def split_sql_sections_with_lines(
    content: str, chunk_size: int, chunk_overlap: int
) -> list[SectionSpan]:
    """Split SQL scripts along top-level DDL/DML statement boundaries."""
    raw_lines = content.splitlines()
    if not raw_lines:
        return []
    stripped = strip_comments_and_strings(content, "sql", keep_strings=False)
    clean_lines = align_stripped_lines(raw_lines, stripped)
    decl_indices = _find_sql_decl_indices(clean_lines)
    spans = partition_by_decl_indices(
        raw_lines, decl_indices, (0, len(raw_lines) - 1), _SQL_ANNOTATION_RULES
    )
    return _subdivide_spans(spans, "sql", chunk_size, chunk_overlap)


def _is_rego_decl_line(stripped: str) -> bool:
    if REGO_DEFAULT_RE.match(stripped):
        return True
    m_rule = REGO_RULE_RE.match(stripped)
    return bool(m_rule and m_rule.group(1) not in REGO_NON_RULE_KEYWORDS)


def _find_rego_decl_indices(clean_lines: list[str]) -> tuple[str | None, list[int]]:
    pkg_name: str | None = None
    decl_indices: list[int] = []
    depth = 0

    for idx, cl in enumerate(clean_lines):
        stripped = cl.strip()
        if depth == 0 and stripped:
            m_pkg = REGO_PACKAGE_RE.match(stripped)
            if m_pkg:
                pkg_name = m_pkg.group(1)
            elif not stripped.startswith("import ") and _is_rego_decl_line(stripped):
                decl_indices.append(idx)
        depth = max(0, depth + cl.count("{") - cl.count("}"))

    return pkg_name, decl_indices


def split_rego_sections_with_lines(
    content: str, chunk_size: int, chunk_overlap: int
) -> list[SectionSpan]:
    """Split Rego policy files by package, default values, and rule heads."""
    raw_lines = content.splitlines()
    if not raw_lines:
        return []
    stripped = strip_comments_and_strings(content, "rego", keep_strings=False)
    clean_lines = align_stripped_lines(raw_lines, stripped)
    pkg_name, decl_indices = _find_rego_decl_indices(clean_lines)
    spans = partition_by_decl_indices(
        raw_lines, decl_indices, (0, len(raw_lines) - 1), _REGO_ANNOTATION_RULES
    )
    return _subdivide_spans(
        spans,
        "rego",
        chunk_size,
        chunk_overlap,
        hint_fn=lambda sec: detect_rego_symbol(sec, default_package=pkg_name),
    )


def _find_hcl_decl_indices(raw_lines: list[str], clean_lines: list[str]) -> list[int]:
    decl_indices: list[int] = []
    depth = 0
    heredoc_end: str | None = None
    heredoc_indent = False

    for idx, raw_line in enumerate(raw_lines):
        in_heredoc, heredoc_end, heredoc_indent = update_heredoc_state(
            raw_line, heredoc_end, heredoc_indent
        )
        if in_heredoc:
            continue
        cl = clean_lines[idx]
        stripped = cl.strip()
        if depth == 0 and stripped and HCL_BLOCK_START_RE.match(stripped):
            decl_indices.append(idx)
        depth = max(0, depth + cl.count("{") - cl.count("}"))

    return decl_indices


def split_hcl_sections_with_lines(
    content: str, chunk_size: int, chunk_overlap: int
) -> list[SectionSpan]:
    """Split Terraform/HCL files by top-level block declarations."""
    raw_lines = content.splitlines()
    if not raw_lines:
        return []
    stripped = strip_comments_and_strings(content, "hcl", keep_strings=False)
    clean_lines = align_stripped_lines(raw_lines, stripped)
    decl_indices = _find_hcl_decl_indices(raw_lines, clean_lines)
    spans = partition_by_decl_indices(
        raw_lines, decl_indices, (0, len(raw_lines) - 1), _HCL_ANNOTATION_RULES
    )
    return _subdivide_spans(spans, "hcl", chunk_size, chunk_overlap)


def _generic_split_pattern(language: str) -> re.Pattern[str]:
    if language == SupportedLanguage.PYTHON.value:
        return _PY_SECTION_SPLIT_RE
    if language == SupportedLanguage.MARKDOWN.value:
        return _MD_SECTION_SPLIT_RE
    return _BLANK_SECTION_SPLIT_RE


def _find_section_offset(content: str, sec: str, clean_sec: str, cursor: int) -> int:
    pos = content.find(sec, cursor)
    if pos == -1:
        pos = content.find(clean_sec, cursor)
    return cursor if pos == -1 else pos


def split_generic_sections_with_lines(
    content: str, language: str, chunk_size: int, chunk_overlap: int
) -> list[SectionSpan]:
    """Split Markdown, Python fallback, or generic text on structural boundaries."""
    raw_lines = content.splitlines()
    if not raw_lines:
        return []

    pattern = _generic_split_pattern(language)
    raw_sections = [sec for sec in pattern.split(content) if sec.strip()]
    if not raw_sections:
        raw_sections = [content]

    sections: list[SectionSpan] = []
    cursor = 0
    for sec in raw_sections:
        clean_sec = sec.strip()
        pos = _find_section_offset(content, sec, clean_sec, cursor)
        cursor = max(cursor, pos + 1)
        s_line = content[:pos].count("\n") + 1
        e_line = min(len(raw_lines), max(s_line, s_line + clean_sec.count("\n")))
        sections.extend(
            subdivide_with_recursive_splitter(
                (s_line, e_line, clean_sec), language, chunk_size, chunk_overlap
            )
        )
    return sections


type _SectionSplitterFn = Callable[[str, int, int], list[SectionSpan]]

_DECLARATIVE_SPLITTERS: dict[str, _SectionSplitterFn] = {
    SupportedLanguage.YAML.value: split_yaml_sections_with_lines,
    SupportedLanguage.SQL.value: split_sql_sections_with_lines,
    SupportedLanguage.REGO.value: split_rego_sections_with_lines,
    SupportedLanguage.HCL.value: split_hcl_sections_with_lines,
}


def split_sections_with_lines(
    content: str, language: str, chunk_size: int, chunk_overlap: int
) -> list[SectionSpan]:
    """Dispatch content to the appropriate language structural section splitter."""
    if language in _BRACE_LANGUAGES:
        return split_brace_sections_with_lines(
            content, language, chunk_size, chunk_overlap
        )
    splitter = _DECLARATIVE_SPLITTERS.get(language)
    if splitter is not None:
        return splitter(content, chunk_size, chunk_overlap)
    return split_generic_sections_with_lines(
        content, language, chunk_size, chunk_overlap
    )


__all__ = [
    "detect_hcl_symbol",
    "detect_rego_symbol",
    "detect_sql_symbol",
    "detect_symbol_and_type",
    "split_generic_sections_with_lines",
    "split_hcl_sections_with_lines",
    "split_rego_sections_with_lines",
    "split_sections_with_lines",
    "split_sql_sections_with_lines",
]
