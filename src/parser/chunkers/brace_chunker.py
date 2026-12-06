"""Brace-language structural splitting and symbol detection helpers."""

import re
from dataclasses import dataclass

from ...models.schema import ChunkType
from .._declarative import align_stripped_lines
from .._utils import strip_comments_and_strings
from .annotations import AnnotationRules, partition_by_decl_indices
from .languages import SectionSpan, SupportedLanguage, SymbolHint
from .splitter_core import subdivide_with_recursive_splitter

_BRACE_LANGUAGES: set[str] = {
    SupportedLanguage.TYPESCRIPT.value,
    SupportedLanguage.JAVASCRIPT.value,
    SupportedLanguage.GO.value,
    SupportedLanguage.RUST.value,
    SupportedLanguage.JAVA.value,
    SupportedLanguage.CSHARP.value,
}

_BRACE_TOP_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    SupportedLanguage.TYPESCRIPT.value: (
        re.compile(
            r"^(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:async\s+)?"
            r"(?:class|interface|type|enum|function|namespace|declare)\b"
        ),
        re.compile(
            r"^(?:export\s+)?(?:const|let|var)\s+[A-Za-z0-9_$]+"
            r"(?:\s*:\s*[^=]+)?\s*=\s*(?:async\s*)?(?:<[^>]+>\s*)?"
            r"(?:\([^)]*\)|[A-Za-z0-9_$]+)(?:\s*:\s*[^=]+?)?\s*=>"
        ),
        re.compile(
            r"^(?:export\s+)?(?:const|let|var)\s+[A-Za-z0-9_$]+\s*=\s*(?:async\s*)?function\b"
        ),
    ),
    SupportedLanguage.JAVASCRIPT.value: (
        re.compile(r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:class|function)\b"),
        re.compile(
            r"^(?:export\s+)?(?:const|let|var)\s+[A-Za-z0-9_$]+"
            r"\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z0-9_$]+)\s*=>"
        ),
        re.compile(
            r"^(?:export\s+)?(?:const|let|var)\s+[A-Za-z0-9_$]+\s*=\s*(?:async\s*)?function\b"
        ),
    ),
    SupportedLanguage.GO.value: (re.compile(r"^(?:func|type|package)\b"),),
    SupportedLanguage.RUST.value: (
        re.compile(
            r"^(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?(?:unsafe\s+)?"
            r"(?:const\s+)?(?:extern\s+(?:\"[^\"]+\"\s+)?)?"
            r"(?:fn|struct|enum|trait|impl|mod|type)\b"
        ),
    ),
    SupportedLanguage.JAVA.value: (
        re.compile(
            r"^(?:(?:public|protected|private|abstract|static|final|sealed|non-sealed)\s+)*"
            r"(?:class|interface|enum|record)\b"
        ),
    ),
    SupportedLanguage.CSHARP.value: (
        re.compile(
            r"^(?:(?:public|internal|protected|private|abstract|sealed|static|partial)\s+)*"
            r"(?:namespace|class|interface|struct|enum|record)\b"
        ),
    ),
}

_BRACE_MEMBER_PATTERNS: dict[str, re.Pattern[str]] = {
    SupportedLanguage.TYPESCRIPT.value: re.compile(
        r"^(?:(?:public|private|protected|readonly|static|override|abstract|async|get|set)\s+)*"
        r"([A-Za-z0-9_$]+)\s*(?:<[^>]+>)?\s*\([^;]*\)\s*(?::\s*[^{;]+)?(?:\{|$)"
    ),
    SupportedLanguage.JAVASCRIPT.value: re.compile(
        r"^(?:(?:static|async|get|set)\s+)*([A-Za-z0-9_$]+)\s*\([^;]*\)\s*\{?"
    ),
    SupportedLanguage.RUST.value: re.compile(
        r"^(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?fn\s+([A-Za-z0-9_]+)\b"
    ),
    SupportedLanguage.JAVA.value: re.compile(
        r"^(?:(?:public|protected|private|static|final|synchronized|abstract|native|default)\s+)*"
        r"(?:(?:<[^>]+>\s+)?[A-Za-z0-9_<>\[\],.?]+\s+)?([A-Za-z0-9_]+)\s*\("
    ),
    SupportedLanguage.CSHARP.value: re.compile(
        r"^(?:(?:public|internal|protected|private|static|virtual|override|abstract|async|sealed|extern|new)\s+)*"
        r"(?:(?:[A-Za-z0-9_<>\[\],.?]+\s+)+)?([A-Za-z0-9_]+)\s*(?:<[^>]+>)?\s*\("
    ),
}

_BRACE_CONTROL_KEYWORDS: set[str] = {
    "if",
    "for",
    "foreach",
    "while",
    "switch",
    "catch",
    "return",
    "sizeof",
    "typeof",
    "await",
    "throw",
    "new",
    "match",
    "else",
    "using",
    "lock",
    "try",
    "finally",
    "do",
    "case",
}

_CSHARP_NESTED_TYPE_RE = re.compile(
    r"^(?:(?:public|internal|protected|private|abstract|sealed|static|partial)\s+)*"
    r"(?:class|interface|struct|enum|record)\b"
)
_CSHARP_ATTR_RE = re.compile(r"^\[[^\]]+\]$")
_PY_CLASS_RE = re.compile(r"^class\s+([A-Za-z0-9_]+)")
_PY_DEF_RE = re.compile(r"^(?:async\s+)?def\s+([A-Za-z0-9_]+)")

_TS_JS_DECL_RE = re.compile(
    r"^(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:async\s+)?"
    r"(class|interface|type|enum|function|namespace)\s+([A-Za-z0-9_$]+)"
)
_TS_JS_ARROW_RE = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z0-9_$]+)"
    r"(?:\s*:\s*[^=]+)?\s*=\s*(?:async\s*)?(?:<[^>]+>\s*)?"
    r"(?:\([^)]*\)|[A-Za-z0-9_$]+)(?:\s*:\s*[^=]+?)?\s*=>"
)
_TS_JS_FN_EXPR_RE = re.compile(
    r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z0-9_$]+)\s*=\s*(?:async\s*)?function\b"
)
_DECL_TYPE_MAP: dict[str, ChunkType] = {
    "class": ChunkType.CLASS,
    "interface": ChunkType.INTERFACE,
    "type": ChunkType.STRUCT,
    "struct": ChunkType.STRUCT,
    "enum": ChunkType.STRUCT,
    "record": ChunkType.STRUCT,
    "function": ChunkType.FUNCTION,
    "namespace": ChunkType.MODULE,
}

_GO_RECV_RE = re.compile(
    r"^func\s+\(\s*(?:[A-Za-z0-9_]+\s+)?\*?([A-Za-z0-9_]+)\s*\)\s+([A-Za-z0-9_]+)\b"
)
_GO_FN_RE = re.compile(r"^func\s+([A-Za-z0-9_]+)\b")
_GO_TYPE_KIND_RE = re.compile(r"^type\s+([A-Za-z0-9_]+)\s+(struct|interface)\b")
_GO_TYPE_ALIAS_RE = re.compile(r"^type\s+([A-Za-z0-9_]+)\b")

_RUST_IMPL_RE = re.compile(
    r"^impl(?:<[^>]+>)?\s+(?:[A-Za-z0-9_:<>]+\s+for\s+)?([A-Za-z0-9_]+)"
)
_RUST_ITEM_RE = re.compile(
    r"^(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?"
    r"(?:extern\s+(?:\"[^\"]+\"\s+)?)?(fn|struct|enum|trait|mod|type)\s+([A-Za-z0-9_]+)"
)
_RUST_KIND_MAP = {"trait": ChunkType.INTERFACE, "mod": ChunkType.MODULE}

_JAVA_CS_DECL_RE = re.compile(
    r"^(?:(?:public|internal|protected|private|abstract|sealed|static|final|partial|non-sealed)\s+)*"
    r"(class|interface|struct|enum|record|namespace)\s+([A-Za-z0-9_]+)"
)


@dataclass(frozen=True)
class _BraceParseContext:
    raw_lines: list[str]
    clean_lines: list[str]
    depths_at_start: list[int]
    language: str
    rules: AnnotationRules
    chunk_size: int
    chunk_overlap: int


def iter_code_lines(chunk_text: str, language: str) -> list[str]:
    """Return comment-stripped lines, skipping blank lines, decorators, and attributes."""
    stripped = strip_comments_and_strings(chunk_text, language, keep_strings=True)
    code_lines: list[str] = []
    for line in stripped.splitlines():
        s = line.strip()
        if not s or s.startswith(("@", "#[", "#![")) or _CSHARP_ATTR_RE.match(s):
            continue
        code_lines.append(line)
    return code_lines


def detect_python_fallback_symbol(
    lines: list[str], docstring: str | None
) -> SymbolHint:
    """Detect Python class, function, or method symbols via regex fallback."""
    for line in lines:
        sline = line.strip()
        if sline.startswith(("#", "@")):
            continue
        m_cls = _PY_CLASS_RE.match(sline)
        if m_cls:
            return m_cls.group(1), ChunkType.CLASS, None, docstring
        m_fn = _PY_DEF_RE.match(sline)
        if m_fn:
            is_indented = line.startswith(("    ", "\t"))
            c_type = ChunkType.METHOD if is_indented else ChunkType.FUNCTION
            return m_fn.group(1), c_type, None, docstring
    return None, ChunkType.BLOCK, None, docstring


def _ts_js_symbol_from_line(
    sline: str, language: str, docstring: str | None
) -> SymbolHint:
    m_decl = _TS_JS_DECL_RE.match(sline)
    if m_decl:
        return m_decl.group(2), _DECL_TYPE_MAP[m_decl.group(1)], None, docstring
    m_arrow = _TS_JS_ARROW_RE.match(sline)
    if m_arrow:
        return m_arrow.group(1), ChunkType.FUNCTION, None, docstring
    m_fn_expr = _TS_JS_FN_EXPR_RE.match(sline)
    if m_fn_expr:
        return m_fn_expr.group(1), ChunkType.FUNCTION, None, docstring
    m_method = _BRACE_MEMBER_PATTERNS[language].match(sline)
    if m_method and "=" not in sline.split("(", 1)[0]:
        name = m_method.group(1)
        if name not in _BRACE_CONTROL_KEYWORDS:
            return name, ChunkType.METHOD, None, docstring
    return None


def detect_ts_js_symbol(
    chunk_text: str, language: str, docstring: str | None
) -> SymbolHint:
    """Detect TypeScript or JavaScript declaration, arrow, or method symbol."""
    for line in iter_code_lines(chunk_text, language):
        hint = _ts_js_symbol_from_line(line.strip(), language, docstring)
        if hint is not None:
            return hint
    return None, ChunkType.BLOCK, None, docstring


def _go_symbol_from_line(sline: str, docstring: str | None) -> SymbolHint:
    m_recv = _GO_RECV_RE.match(sline)
    if m_recv:
        return m_recv.group(2), ChunkType.METHOD, m_recv.group(1), docstring
    m_fn = _GO_FN_RE.match(sline)
    if m_fn:
        return m_fn.group(1), ChunkType.FUNCTION, None, docstring
    m_typ = _GO_TYPE_KIND_RE.match(sline)
    if m_typ:
        c_type = ChunkType.STRUCT if m_typ.group(2) == "struct" else ChunkType.INTERFACE
        return m_typ.group(1), c_type, None, docstring
    m_alias = _GO_TYPE_ALIAS_RE.match(sline)
    if m_alias:
        return m_alias.group(1), ChunkType.STRUCT, None, docstring
    return None


def detect_go_symbol(chunk_text: str, docstring: str | None) -> SymbolHint:
    """Detect Go function, receiver method, struct, interface, or type alias."""
    for line in iter_code_lines(chunk_text, "go"):
        hint = _go_symbol_from_line(line.strip(), docstring)
        if hint is not None:
            return hint
    return None, ChunkType.BLOCK, None, docstring


def _rust_symbol_from_line(line: str, docstring: str | None) -> SymbolHint:
    sline = line.strip()
    m_impl = _RUST_IMPL_RE.match(sline)
    if m_impl:
        return m_impl.group(1), ChunkType.STRUCT, None, docstring
    m_item = _RUST_ITEM_RE.match(sline)
    if not m_item:
        return None
    kind, name = m_item.group(1), m_item.group(2)
    if kind == "fn":
        c_type = (
            ChunkType.METHOD if line.startswith((" ", "\t")) else ChunkType.FUNCTION
        )
    else:
        c_type = _RUST_KIND_MAP.get(kind, ChunkType.STRUCT)
    return name, c_type, None, docstring


def detect_rust_symbol(chunk_text: str, docstring: str | None) -> SymbolHint:
    """Detect Rust impl blocks, functions, methods, traits, modules, or structs."""
    for line in iter_code_lines(chunk_text, "rust"):
        hint = _rust_symbol_from_line(line, docstring)
        if hint is not None:
            return hint
    return None, ChunkType.BLOCK, None, docstring


def _java_csharp_symbol_from_line(
    sline: str, language: str, docstring: str | None
) -> SymbolHint:
    m_decl = _JAVA_CS_DECL_RE.match(sline)
    if m_decl:
        return m_decl.group(2), _DECL_TYPE_MAP[m_decl.group(1)], None, docstring
    m_method = _BRACE_MEMBER_PATTERNS[language].match(sline)
    if m_method and "=" not in sline.split("(", 1)[0]:
        name = m_method.group(1)
        if name not in _BRACE_CONTROL_KEYWORDS:
            return name, ChunkType.METHOD, None, docstring
    return None


def detect_java_csharp_symbol(
    chunk_text: str, language: str, docstring: str | None
) -> SymbolHint:
    """Detect Java or C# type, namespace, or method symbol."""
    for line in iter_code_lines(chunk_text, language):
        hint = _java_csharp_symbol_from_line(line.strip(), language, docstring)
        if hint is not None:
            return hint
    return None, ChunkType.BLOCK, None, docstring


def _compute_brace_depths(clean_lines: list[str]) -> list[int]:
    depths: list[int] = []
    depth = 0
    for cl in clean_lines:
        depths.append(depth)
        depth = max(0, depth + cl.count("{") - cl.count("}"))
    return depths


def _find_top_decl_indices(
    clean_lines: list[str], depths_at_start: list[int], language: str
) -> list[int]:
    patterns = _BRACE_TOP_PATTERNS.get(language, ())
    indices: list[int] = []
    for idx, cl in enumerate(clean_lines):
        if depths_at_start[idx] != 0:
            continue
        stripped = cl.strip()
        if stripped and any(pat.match(stripped) for pat in patterns):
            indices.append(idx)
    return indices


def _is_member_decl(cs: str, language: str, member_pat: re.Pattern[str]) -> bool:
    if not cs:
        return False
    if language == "csharp" and _CSHARP_NESTED_TYPE_RE.match(cs):
        return True
    if "=" in cs.split("(", 1)[0]:
        return False
    m_mem = member_pat.match(cs)
    return bool(m_mem and m_mem.group(1) not in _BRACE_CONTROL_KEYWORDS)


def _find_member_decl_indices(
    ctx: _BraceParseContext, s_line: int, e_line: int
) -> list[int]:
    member_pat = _BRACE_MEMBER_PATTERNS.get(ctx.language)
    if member_pat is None:
        return []
    base = ctx.depths_at_start[s_line - 1]
    targets = {base + 1, base + 2} if ctx.language == "csharp" else {base + 1}
    return [
        li
        for li in range(s_line - 1, e_line)
        if ctx.depths_at_start[li] in targets
        and _is_member_decl(ctx.clean_lines[li].strip(), ctx.language, member_pat)
    ]


def _subdivide_brace_section(
    ctx: _BraceParseContext, top_span: tuple[int, int, str]
) -> list[SectionSpan]:
    s_line, e_line, _ = top_span
    m_idx = _find_member_decl_indices(ctx, s_line, e_line)
    bounds = (s_line - 1, e_line - 1)
    spans = (
        partition_by_decl_indices(ctx.raw_lines, m_idx, bounds, ctx.rules)
        if m_idx
        else [top_span]
    ) or [top_span]
    out: list[SectionSpan] = []
    for sub in spans:
        out.extend(
            subdivide_with_recursive_splitter(
                sub, ctx.language, ctx.chunk_size, ctx.chunk_overlap
            )
        )
    return out


def _brace_rules(language: str) -> AnnotationRules:
    return AnnotationRules(
        comment_prefixes=("//", "///", "//!"),
        allow_c_block_comments=True,
        allow_decorators=language in ("typescript", "javascript", "java"),
        allow_rust_attrs=language == "rust",
        allow_csharp_attrs=language == "csharp",
    )


def split_brace_sections_with_lines(
    content: str, language: str, chunk_size: int, chunk_overlap: int
) -> list[SectionSpan]:
    """Split brace-delimited source along top-level and member declarations."""
    raw_lines = content.splitlines()
    if not raw_lines:
        return []
    clean_lines = align_stripped_lines(
        raw_lines, strip_comments_and_strings(content, language, keep_strings=False)
    )
    depths = _compute_brace_depths(clean_lines)
    top_idx = _find_top_decl_indices(clean_lines, depths, language)
    rules = _brace_rules(language)
    top_spans = partition_by_decl_indices(
        raw_lines, top_idx, (0, len(raw_lines) - 1), rules
    )
    ctx = _BraceParseContext(
        raw_lines, clean_lines, depths, language, rules, chunk_size, chunk_overlap
    )
    sections: list[SectionSpan] = []
    for s_line, e_line, sec_text in top_spans:
        if len(sec_text) <= chunk_size:
            sections.append((s_line, e_line, sec_text, None))
        else:
            sections.extend(_subdivide_brace_section(ctx, (s_line, e_line, sec_text)))
    return sections


__all__ = [
    "_BRACE_CONTROL_KEYWORDS",
    "_BRACE_LANGUAGES",
    "_BRACE_MEMBER_PATTERNS",
    "_BRACE_TOP_PATTERNS",
    "detect_go_symbol",
    "detect_java_csharp_symbol",
    "detect_python_fallback_symbol",
    "detect_rust_symbol",
    "detect_ts_js_symbol",
    "iter_code_lines",
    "split_brace_sections_with_lines",
]
