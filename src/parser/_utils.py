"""Shared internal utilities for language parsers and chunkers."""

import re
from dataclasses import dataclass, field
from functools import lru_cache

_HASH_COMMENT_LANGS: frozenset[str] = frozenset(
    {"python", "ruby", "bash", "yaml", "rego", "hcl", "toml", "php"}
)
_SLASH_COMMENT_LANGS: frozenset[str] = frozenset(
    {
        "typescript",
        "javascript",
        "go",
        "rust",
        "java",
        "csharp",
        "c",
        "cpp",
        "php",
        "solidity",
        "hcl",
    }
)
_BLOCK_COMMENT_LANGS: frozenset[str] = frozenset(
    {
        "typescript",
        "javascript",
        "go",
        "rust",
        "java",
        "csharp",
        "c",
        "cpp",
        "php",
        "solidity",
        "sql",
        "hcl",
    }
)
_BACKTICK_STRING_LANGS: frozenset[str] = frozenset(
    {"typescript", "javascript", "go", "rego", "bash"}
)
_RAW_BACKTICK_LANGS: frozenset[str] = frozenset({"go", "rego"})
_MULTILINE_SINGLE_QUOTE_LANGS: frozenset[str] = frozenset(
    {"sql", "bash", "ruby", "php"}
)
_MULTILINE_DOUBLE_QUOTE_LANGS: frozenset[str] = frozenset(
    {"hcl", "rego", "sql", "bash"}
)
_SINGLE_QUOTE_STRING_LANGS: frozenset[str] = frozenset(
    {
        "typescript",
        "javascript",
        "python",
        "sql",
        "java",
        "c",
        "cpp",
        "csharp",
        "go",
        "php",
        "ruby",
        "bash",
        "solidity",
    }
)

_RUST_CHAR_RE = re.compile(
    r"^'(?:[^'\\\n]|\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F_]+\}|.))'"
)


@dataclass(frozen=True, slots=True)
class _LangLexSpec:
    """Language-specific comment and string literal lexing rules."""

    has_hash: bool
    has_slash: bool
    has_block: bool
    has_dash_dash: bool
    has_backtick: bool
    raw_backtick: bool
    is_python: bool
    is_rust: bool
    is_sql: bool
    multiline_double: bool
    multiline_single: bool
    has_single_quote: bool


@dataclass(frozen=True, slots=True)
class _QuoteMode:
    """Delimiters and escape rules for a single-line or multi-line string literal."""

    quote: str
    keep_strings: bool
    allow_backslash: bool = True
    multiline: bool = False
    sql_doubled_quote: bool = False


@dataclass(slots=True)
class _LexContext:
    """Mutable lexer state while stripping comments and string literals."""

    content: str
    spec: _LangLexSpec
    keep_strings: bool
    out: list[str] = field(default_factory=list)


@lru_cache(maxsize=64)
def _spec_for_language(language: str) -> _LangLexSpec:
    lang = (language or "").lower()
    return _LangLexSpec(
        has_hash=lang in _HASH_COMMENT_LANGS,
        has_slash=lang in _SLASH_COMMENT_LANGS,
        has_block=lang in _BLOCK_COMMENT_LANGS,
        has_dash_dash=lang == "sql",
        has_backtick=lang in _BACKTICK_STRING_LANGS,
        raw_backtick=lang in _RAW_BACKTICK_LANGS,
        is_python=lang == "python",
        is_rust=lang == "rust",
        is_sql=lang == "sql",
        multiline_double=lang in _MULTILINE_DOUBLE_QUOTE_LANGS,
        multiline_single=lang in _MULTILINE_SINGLE_QUOTE_LANGS,
        has_single_quote=lang in _SINGLE_QUOTE_STRING_LANGS,
    )


def _emit_masked(out: list[str], raw: str, keep_strings: bool) -> None:
    out.append(raw if keep_strings else (" " * len(raw)))


def _advance_escaped(content: str, i: int, out: list[str], keep_strings: bool) -> int:
    """Consume a backslash escape sequence while preserving line breaks."""
    if content[i + 1] == "\n":
        _emit_masked(out, "\\", keep_strings)
        out.append("\n")
    else:
        _emit_masked(out, content[i : i + 2], keep_strings)
    return i + 2


def _consume_line_comment(content: str, i: int, out: list[str]) -> int:
    """Replace characters of a line comment with spaces up to the newline."""
    n = len(content)
    while i < n and content[i] != "\n":
        out.append(" ")
        i += 1
    return i


def _consume_block_comment(content: str, i: int, out: list[str], nested: bool) -> int:
    """Replace a `/* ... */` block comment with spaces, supporting Rust nesting."""
    n = len(content)
    depth = 1
    out.append("  ")
    i += 2
    while i < n and depth > 0:
        pair = content[i : i + 2]
        if nested and pair == "/*":
            depth += 1
            out.append("  ")
            i += 2
        elif pair == "*/":
            depth -= 1
            out.append("  ")
            i += 2
        elif content[i] == "\n":
            out.append("\n")
            i += 1
        else:
            out.append(" ")
            i += 1
    return i


def _consume_triple_quoted(
    content: str, i: int, out: list[str], keep_strings: bool
) -> int:
    """Consume a Python `'''` or `\"\"\"` string literal preserving offsets."""
    n = len(content)
    quote3 = content[i : i + 3]
    _emit_masked(out, quote3, keep_strings)
    i += 3
    while i < n:
        ch = content[i]
        if ch == "\\" and i + 1 < n:
            i = _advance_escaped(content, i, out, keep_strings)
        elif content[i : i + 3] == quote3:
            _emit_masked(out, quote3, keep_strings)
            return i + 3
        elif ch == "\n":
            out.append("\n")
            i += 1
        else:
            _emit_masked(out, ch, keep_strings)
            i += 1
    return i


def _step_quoted_char(
    content: str, i: int, out: list[str], mode: _QuoteMode
) -> tuple[int, bool]:
    ch = content[i]
    if mode.sql_doubled_quote and content[i : i + 2] == "''":
        _emit_masked(out, "''", mode.keep_strings)
        return i + 2, False
    if mode.allow_backslash and ch == "\\" and i + 1 < len(content):
        return _advance_escaped(content, i, out, mode.keep_strings), False
    if ch == mode.quote:
        _emit_masked(out, mode.quote, mode.keep_strings)
        return i + 1, True
    if ch == "\n":
        out.append("\n")
        return i + 1, not mode.multiline
    _emit_masked(out, ch, mode.keep_strings)
    return i + 1, False


def _consume_quoted_literal(
    content: str, i: int, out: list[str], mode: _QuoteMode
) -> int:
    """Consume a delimited string literal according to *mode*."""
    n = len(content)
    _emit_masked(out, mode.quote, mode.keep_strings)
    i += 1
    done = False
    while i < n and not done:
        i, done = _step_quoted_char(content, i, out, mode)
    return i


def _consume_rust_single_quote(
    content: str, i: int, out: list[str], keep_strings: bool
) -> int:
    """Consume a Rust character literal or preserve a lifetime tick verbatim."""
    m_char = _RUST_CHAR_RE.match(content[i : i + 16])
    if m_char:
        lit = m_char.group(0)
        out.append(lit if keep_strings else (" " * len(lit)))
        return i + len(lit)
    out.append("'")
    return i + 1


def _starts_line_comment(content: str, i: int, spec: _LangLexSpec) -> bool:
    ch = content[i]
    if spec.has_hash and ch == "#":
        return True
    pair = content[i : i + 2]
    return (spec.has_slash and pair == "//") or (spec.has_dash_dash and pair == "--")


def _quote_mode_for(
    ch: str, spec: _LangLexSpec, keep_strings: bool
) -> _QuoteMode | None:
    if ch == '"':
        return _QuoteMode(
            quote='"',
            keep_strings=keep_strings,
            multiline=spec.multiline_double,
        )
    if ch == "`" and spec.has_backtick:
        return _QuoteMode(
            quote="`",
            keep_strings=keep_strings,
            allow_backslash=not spec.raw_backtick,
            multiline=True,
        )
    if ch == "'" and spec.has_single_quote:
        return _QuoteMode(
            quote="'",
            keep_strings=keep_strings,
            allow_backslash=not spec.is_sql,
            multiline=spec.multiline_single,
            sql_doubled_quote=spec.is_sql,
        )
    return None


def _try_consume_comment(ctx: _LexContext, i: int) -> int | None:
    if _starts_line_comment(ctx.content, i, ctx.spec):
        return _consume_line_comment(ctx.content, i, ctx.out)
    if ctx.spec.has_block and ctx.content[i : i + 2] == "/*":
        return _consume_block_comment(ctx.content, i, ctx.out, nested=ctx.spec.is_rust)
    return None


def _try_consume_string(ctx: _LexContext, i: int) -> int | None:
    ch = ctx.content[i]
    if ctx.spec.is_python and ctx.content[i : i + 3] in ('"""', "'''"):
        return _consume_triple_quoted(ctx.content, i, ctx.out, ctx.keep_strings)
    if ch == "'" and ctx.spec.is_rust:
        return _consume_rust_single_quote(ctx.content, i, ctx.out, ctx.keep_strings)
    mode = _quote_mode_for(ch, ctx.spec, ctx.keep_strings)
    if mode is not None:
        return _consume_quoted_literal(ctx.content, i, ctx.out, mode)
    return None


def strip_comments_and_strings(
    content: str,
    language: str,
    *,
    keep_strings: bool = False,
) -> str:
    """Replace comments and optionally strings with spaces, preserving offsets.

    Handles Rust lifetimes (`'a`, `'static`) without treating them as strings,
    SQL `''` escapes, nested Rust block comments, and raw backticks.
    """
    n = len(content)
    if n == 0:
        return ""

    ctx = _LexContext(
        content=content,
        spec=_spec_for_language(language),
        keep_strings=keep_strings,
    )
    i = 0
    while i < n:
        ch = content[i]
        if ch == "\n":
            ctx.out.append("\n")
            i += 1
            continue
        next_i = _try_consume_comment(ctx, i)
        if next_i is None:
            next_i = _try_consume_string(ctx, i)
        if next_i is not None:
            i = next_i
            continue
        ctx.out.append(ch)
        i += 1
    return "".join(ctx.out)
