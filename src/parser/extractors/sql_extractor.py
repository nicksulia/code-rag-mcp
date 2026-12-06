"""SQL DDL/DML symbol and foreign-key / table-query edge extractor."""

import re
from dataclasses import dataclass, field

from ...models.schema import CallEdge, Symbol
from .._declarative import SQL_ALTER_RE, SQL_CREATE_RE, SQL_KIND_MAP, SQL_REFERENCES_RE
from .._utils import strip_comments_and_strings
from .contracts import TableQueryContext, emit_table_query_edges


@dataclass(slots=True)
class _SqlFileState:
    repo_id: str
    file_path: str
    content: str
    raw_lines: list[str]
    comment_free: str
    no_str: str
    symbols: list[Symbol] = field(default_factory=list)
    query_ctx: TableQueryContext = field(init=False)

    def __post_init__(self) -> None:
        self.query_ctx = TableQueryContext(self.repo_id, self.file_path)


def _split_sql_statements(no_str: str) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    start_pos = 0
    for idx, ch in enumerate(no_str):
        if ch == ";":
            ranges.append((start_pos, idx + 1))
            start_pos = idx + 1
    if start_pos < len(no_str):
        ranges.append((start_pos, len(no_str)))
    return ranges


def _line_sig(raw_lines: list[str], lineno: int, fallback: str = "") -> str:
    return (
        raw_lines[lineno - 1].strip()[:100]
        if 1 <= lineno <= len(raw_lines)
        else fallback
    )


def extract_sql_fks(
    ctx: TableQueryContext,
    full_content: str,
    source_table: str,
    stmt_no_str: str,
    offset: int,
) -> None:
    """Extract `SQL_FK` edges from `REFERENCES` clauses inside DDL statements."""
    seen: set[tuple[str, int]] = set()
    repo, fp = ctx.repo_id, ctx.file_path
    for m_ref in SQL_REFERENCES_RE.finditer(stmt_no_str):
        ref_tbl = m_ref.group(1)
        ref_lineno = full_content[: offset + m_ref.start()].count("\n") + 1
        if (ref_tbl, ref_lineno) in seen:
            continue
        seen.add((ref_tbl, ref_lineno))
        eid = f"{repo}:{fp}:{ref_lineno}:SQL_FK:{source_table}->{ref_tbl}"
        ctx.edges.append(
            CallEdge(
                eid, repo, fp, source_table, None, None, ref_tbl, "SQL_FK", ref_lineno
            )
        )


def _handle_create_stmt(
    state: _SqlFileState,
    m_create: re.Match[str],
    span: tuple[int, int],
    stmt_lineno: int,
) -> None:
    s_pos, e_pos = span
    raw_obj_type = re.sub(r"\s+", " ", m_create.group(1).upper())
    obj_name = m_create.group(2)
    kind = SQL_KIND_MAP.get(raw_obj_type, "sql_object")
    obj_lineno = state.content[: s_pos + m_create.start()].count("\n") + 1
    obj_sig = _line_sig(
        state.raw_lines, obj_lineno, _line_sig(state.raw_lines, stmt_lineno)
    )
    sid = f"{state.repo_id}:{state.file_path}:{obj_name}"
    state.symbols.append(
        Symbol(sid, state.repo_id, obj_name, kind, state.file_path, obj_lineno, obj_sig)
    )
    stmt_no_str = state.no_str[s_pos:e_pos]
    if raw_obj_type == "TABLE":
        extract_sql_fks(state.query_ctx, state.content, obj_name, stmt_no_str, s_pos)
    else:
        base_lineno = state.content[:s_pos].count("\n") + 1
        emit_table_query_edges(state.query_ctx, stmt_no_str, base_lineno, obj_name)


def _handle_alter_stmt(
    state: _SqlFileState,
    m_alter: re.Match[str],
    span: tuple[int, int],
    stmt_lineno: int,
) -> None:
    s_pos, e_pos = span
    tbl_name = m_alter.group(1)
    alter_lineno = state.content[: s_pos + m_alter.start()].count("\n") + 1
    alter_sig = _line_sig(
        state.raw_lines, alter_lineno, _line_sig(state.raw_lines, stmt_lineno)
    )
    sid = f"{state.repo_id}:{state.file_path}:{tbl_name}:alter:{alter_lineno}"
    state.symbols.append(
        Symbol(
            sid,
            state.repo_id,
            tbl_name,
            "sql_table",
            state.file_path,
            alter_lineno,
            alter_sig,
        )
    )
    extract_sql_fks(
        state.query_ctx, state.content, tbl_name, state.no_str[s_pos:e_pos], s_pos
    )


def _process_sql_statement(state: _SqlFileState, s_pos: int, e_pos: int) -> None:
    stmt_clean = state.comment_free[s_pos:e_pos]
    if not stmt_clean.strip():
        return
    leading_ws = len(stmt_clean) - len(stmt_clean.lstrip())
    stmt_lineno = state.content[: s_pos + leading_ws].count("\n") + 1

    if m_create := SQL_CREATE_RE.search(stmt_clean):
        _handle_create_stmt(state, m_create, (s_pos, e_pos), stmt_lineno)
    elif m_alter := SQL_ALTER_RE.search(stmt_clean):
        _handle_alter_stmt(state, m_alter, (s_pos, e_pos), stmt_lineno)
    else:
        base_lineno = state.content[:s_pos].count("\n") + 1
        emit_table_query_edges(
            state.query_ctx,
            state.no_str[s_pos:e_pos],
            base_lineno,
            f"line_{stmt_lineno}",
        )


def extract_sql_symbols(
    repo_id: str, file_path: str, content: str
) -> tuple[list[Symbol], list[CallEdge]]:
    """Extract SQL DDL symbols, `SQL_FK` relations, and `QUERIES_TABLE` edges."""
    comment_free = strip_comments_and_strings(content, "sql", keep_strings=True)
    no_str = strip_comments_and_strings(content, "sql", keep_strings=False)
    state = _SqlFileState(
        repo_id=repo_id,
        file_path=file_path,
        content=content,
        raw_lines=content.splitlines(),
        comment_free=comment_free,
        no_str=no_str,
    )
    for s_pos, e_pos in _split_sql_statements(no_str):
        _process_sql_statement(state, s_pos, e_pos)
    return state.symbols, state.query_ctx.edges
