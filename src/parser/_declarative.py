"""Shared declarative regex patterns and helpers for parser extractors and chunkers."""

import re

YAML_DOC_SEP_RE = re.compile(r"^\s*---\s*(?:#.*)?$")
HELM_LINE_RE = re.compile(r"^\s*\{\{-?.*?-?\}\}\s*$")
HELM_INLINE_RE = re.compile(r"\{\{-?.*?-?\}\}")
YAML_REF_BLOCK_RE = re.compile(
    r"^\s*(?:-\s+)?(compositionRef|compositeTypeRef|configMapRef|configMapKeyRef|secretRef|secretKeyRef)\s*:\s*(.*)$"
)

SQL_DDL_START_RE = re.compile(
    r"^(CREATE|ALTER|DROP|SELECT|INSERT|UPDATE|DELETE|WITH)\b",
    re.IGNORECASE,
)
SQL_CREATE_RE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:UNIQUE\s+)?(?:TEMP(?:ORARY)?\s+)?"
    r"(TABLE|VIEW|MATERIALIZED\s+VIEW|FUNCTION|PROCEDURE|INDEX|TYPE|TRIGGER|SCHEMA)\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?(?:CONCURRENTLY\s+)?"
    r"(?:[`\"\[]?[A-Za-z0-9_]+[`\"\]]?\.)?[`\"\[]?([A-Za-z0-9_]+)[`\"\]]?",
    re.IGNORECASE,
)
SQL_ALTER_RE = re.compile(
    r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?"
    r"(?:[`\"\[]?[A-Za-z0-9_]+[`\"\]]?\.)?[`\"\[]?([A-Za-z0-9_]+)[`\"\]]?",
    re.IGNORECASE,
)
SQL_REFERENCES_RE = re.compile(
    r"\bREFERENCES\s+(?:[`\"\[]?[A-Za-z0-9_]+[`\"\]]?\.)?[`\"\[]?([A-Za-z0-9_]+)[`\"\]]?",
    re.IGNORECASE,
)
SQL_KIND_MAP: dict[str, str] = {
    "TABLE": "sql_table",
    "VIEW": "sql_view",
    "MATERIALIZED VIEW": "sql_view",
    "FUNCTION": "sql_function",
    "PROCEDURE": "sql_procedure",
    "INDEX": "sql_index",
    "TYPE": "sql_type",
    "TRIGGER": "sql_trigger",
    "SCHEMA": "sql_schema",
}

REGO_PACKAGE_RE = re.compile(r"^package\s+([A-Za-z0-9_.]+)")
REGO_DEFAULT_RE = re.compile(r"^default\s+([A-Za-z_][A-Za-z0-9_]*)\b")
REGO_RULE_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)\s*(?:\(|\[|contains\b|if\b|:=|=|\{)"
)
REGO_NON_RULE_KEYWORDS: set[str] = {"package", "import", "default", "else"}

HCL_BLOCK_START_RE = re.compile(
    r"^(resource|data|module|variable|output|locals|provider|terraform|moved|import|check)\b"
)
HCL_RESOURCE_RE = re.compile(r'^(resource|data)\s+"([^"]+)"\s+"([^"]+)"')
HCL_SINGLE_RE = re.compile(r'^(module|variable|output|provider)\s+"([^"]+)"')
HCL_BARE_RE = re.compile(r"^(locals|terraform)\b")
_HEREDOC_START_RE = re.compile(r"<<(-?)([A-Za-z_][A-Za-z0-9_]*)\s*$")


def strip_yaml_comment(line: str) -> str:
    """Strip unquoted `# ...` comment from a YAML line."""
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "\\" and in_double and i + 1 < n:
            i += 2
            continue
        elif (
            ch == "#"
            and not in_single
            and not in_double
            and (i == 0 or line[i - 1].isspace())
        ):
            return line[:i]
        i += 1
    return line


def clean_yaml_scalar(value: str) -> str:
    """Strip inline comment and surrounding quotes from a YAML scalar string."""
    val = strip_yaml_comment(value).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        val = val[1:-1].strip()
    return val


def align_stripped_lines(raw_lines: list[str], stripped_text: str) -> list[str]:
    """Split *stripped_text* and pad with empty lines to match *raw_lines* length."""
    lines = stripped_text.splitlines()
    if len(lines) < len(raw_lines):
        lines.extend([""] * (len(raw_lines) - len(lines)))
    return lines


def update_heredoc_state(
    raw_line: str,
    heredoc_end: str | None,
    heredoc_indent: bool,
) -> tuple[bool, str | None, bool]:
    """Track HCL heredoc blocks; return `(in_heredoc, next_end, next_indent)`."""
    if heredoc_end is not None:
        check = raw_line.strip() if heredoc_indent else raw_line
        if check == heredoc_end:
            return True, None, heredoc_indent
        return True, heredoc_end, heredoc_indent

    match = _HEREDOC_START_RE.search(raw_line)
    if match:
        return False, match.group(2), match.group(1) == "-"
    return False, None, heredoc_indent


def extract_leading_line_doc(
    chunk_text: str,
    prefixes: tuple[str, ...],
) -> str | None:
    """Collect leading single-line comments matching *prefixes* until code starts."""
    comments: list[str] = []
    for raw in chunk_text.splitlines():
        s = raw.strip()
        if not s:
            continue
        matched = next((p for p in prefixes if s.startswith(p)), None)
        if matched is not None:
            comments.append(s[len(matched) :].strip())
            continue
        break
    return " ".join(c for c in comments if c).strip() or None
