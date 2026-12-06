"""AST-driven hierarchical Python chunking with class skeletons and method subdivision."""

import ast
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ...models.schema import ChunkType, CodeChunk
from .._utils import strip_comments_and_strings
from .annotations import AnnotationRules, walk_back_annotations
from .languages import ChunkFileContext, SectionSpan, SymbolHint, extract_file_imports
from .splitter_core import reserve_unique_span, split_line_range

type _PyFuncNode = ast.FunctionDef | ast.AsyncFunctionDef
type _PyDefNode = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
type ChunkBuilderFn = Callable[[ChunkFileContext, SectionSpan], CodeChunk]
type FallbackChunkFn = Callable[[str], list[CodeChunk]]

_FUNC_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)
_DEF_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_BODY = (ast.If, ast.For, ast.AsyncFor, ast.While)
_BODY_STMTS = (*_BODY, ast.With, ast.AsyncWith, ast.Try)
_COMPOUND_NODES = (*_BODY_STMTS, ast.Match)
_PY_RULES = AnnotationRules(comment_prefixes=("#",))


@dataclass(frozen=True)
class PythonAstOptions:
    """Configuration and callbacks for AST-based Python chunking."""

    chunk_size: int
    build_chunk: ChunkBuilderFn
    fallback_fn: FallbackChunkFn


@dataclass
class _PyEnv:
    ctx: ChunkFileContext
    lines: list[str]
    chunk_size: int
    used: set[tuple[int, int]]
    build: ChunkBuilderFn


def _emit_one(env: _PyEnv, s: int, e: int, text: str, hint: SymbolHint) -> CodeChunk:
    span = reserve_unique_span(s, e, env.used)
    return env.build(env.ctx, (span[0], span[1], text, hint))


def _emit_ranges(
    env: _PyEnv, ranges: list[tuple[int, int]], hint: SymbolHint
) -> list[CodeChunk]:
    out: list[CodeChunk] = []
    for s, e in ranges:
        text = "\n".join(env.lines[s - 1 : e]).strip()
        if text:
            out.append(_emit_one(env, s, e, text, hint))
    return out


def _extract_ast_imports(tree: ast.Module, lines: list[str], content: str) -> list[str]:
    imports = [
        lines[n.lineno - 1].strip()
        for n in tree.body
        if isinstance(n, (ast.Import, ast.ImportFrom)) and lines[n.lineno - 1].strip()
    ][:6]
    return imports or extract_file_imports(content, "python")


def _node_start(node: ast.stmt, lines: list[str], floor: int = 0) -> int:
    decs = node.decorator_list if isinstance(node, _DEF_TYPES) else ()
    decl = max(floor, min([node.lineno, *(d.lineno for d in decs)]) - 1)
    return walk_back_annotations(lines, decl, floor, _PY_RULES) + 1


def _scan_colon(clean_line: str, depth: int) -> tuple[int | None, int]:
    for col, ch in enumerate(clean_line):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0:
            return col, depth
    return None, depth


def _find_python_header_end(
    node: _PyDefNode, lines: list[str]
) -> tuple[int, int | None]:
    """Return `(header_end_lineno, inline_colon_col)` for a Python def or class."""
    start_idx = node.lineno - 1
    end_idx = min(len(lines) - 1, (node.end_lineno or node.lineno) - 1)
    clean_lines = strip_comments_and_strings(
        "\n".join(lines[start_idx : end_idx + 1]), "python", keep_strings=False
    ).split("\n")
    depth, first_body = 0, (node.body[0].lineno if node.body else None)
    for offset, clean_line in enumerate(clean_lines):
        col, depth = _scan_colon(clean_line, depth)
        if col is not None:
            lineno = start_idx + offset + 1
            return lineno, (col if first_body == lineno else None)
    return node.lineno, None


def _collect_compound_child_lists(stmt: ast.stmt) -> list[list[ast.stmt]]:
    lists: list[list[ast.stmt]] = []
    if isinstance(stmt, _BODY_STMTS):
        lists.append(stmt.body)
    if isinstance(stmt, ast.Try):
        lists.extend(h.body for h in stmt.handlers)
        lists.extend((stmt.orelse, stmt.finalbody))
    elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
        lists.append(stmt.orelse)
    elif isinstance(stmt, ast.Match):
        lists.extend(c.body for c in stmt.cases)
    return [lst for lst in lists if lst]


def _split_compound_units(
    stmt: ast.stmt, lines: list[str], cursor: int, u_end: int, max_size: int
) -> list[tuple[int, int]] | None:
    if not isinstance(stmt, _COMPOUND_NODES):
        return None
    non_empty = _collect_compound_child_lists(stmt)
    if not non_empty:
        return None
    out: list[tuple[int, int]] = []
    sub_cur = cursor
    for children in non_empty:
        first_ln = children[0].lineno
        if first_ln - 1 >= sub_cur + 1:
            out.extend(split_line_range(lines, sub_cur + 1, first_ln - 1, max_size))
            sub_cur = first_ln - 1
        sub_units = _python_stmt_units(children, lines, sub_cur, max_size)
        out.extend(sub_units)
        if sub_units:
            sub_cur = sub_units[-1][1]
    if sub_cur < u_end:
        out.extend(split_line_range(lines, sub_cur + 1, u_end, max_size))
    return out


def _python_stmt_units(
    stmts: list[ast.stmt], lines: list[str], prev_end: int, max_size: int
) -> list[tuple[int, int]]:
    units: list[tuple[int, int]] = []
    cursor = prev_end
    for stmt in stmts:
        u_start, u_end = cursor + 1, stmt.end_lineno or stmt.lineno
        if u_end < u_start:
            if units:
                units[-1] = (units[-1][0], max(units[-1][1], u_end))
            cursor = max(cursor, u_end)
            continue
        if len("\n".join(lines[u_start - 1 : u_end])) <= max_size:
            units.append((u_start, u_end))
            cursor = u_end
            continue
        sub = _split_compound_units(stmt, lines, cursor, u_end, max_size)
        if sub is None:
            sub = split_line_range(lines, u_start, u_end, max_size)
        units.extend(sub)
        cursor = u_end
    return units


def _pack_unit_ranges(
    lines: list[str],
    init_span: tuple[int, int],
    units: list[tuple[int, int]],
    chunk_size: int,
    *,
    has_body: bool,
) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    cur_s, cur_e = init_span
    first_limit = chunk_size if has_body else int(chunk_size * 1.15)
    for u_s, u_e in units:
        cand = "\n".join(lines[cur_s - 1 : u_e]).strip()
        fits_first = cur_s == init_span[0] and not has_body and len(cand) <= first_limit
        if len(cand) <= chunk_size or fits_first:
            cur_e, has_body = u_e, True
            continue
        if cur_e >= cur_s and (has_body or cur_s == init_span[0]):
            ranges.append((cur_s, cur_e))
        cur_s, cur_e, has_body = u_s, u_e, True
    if cur_e >= cur_s:
        ranges.append((cur_s, cur_e))
    return ranges


def _emit_subdivided_python_func(
    env: _PyEnv, func_node: _PyFuncNode, bounds: tuple[int, int], parent: str | None
) -> list[CodeChunk]:
    f_start, f_end = bounds
    c_type = ChunkType.METHOD if parent else ChunkType.FUNCTION
    hint = (func_node.name, c_type, parent, ast.get_docstring(func_node))
    raw_full = "\n".join(env.lines[f_start - 1 : f_end])
    if len(raw_full) <= env.chunk_size:
        return [_emit_one(env, f_start, f_end, raw_full, hint)]

    sig_end, inline_col = _find_python_header_end(func_node, env.lines)
    if inline_col is not None or not func_node.body:
        ranges = split_line_range(env.lines, f_start, f_end, env.chunk_size)
        return _emit_ranges(env, ranges, hint)

    sig_len = len("\n".join(env.lines[f_start - 1 : sig_end]))
    c_size = env.chunk_size
    budget = max(160, c_size - sig_len - 2) if sig_len < c_size // 2 else c_size
    units = _python_stmt_units(func_node.body, env.lines, sig_end, budget)
    if units and units[-1][1] < f_end:
        units[-1] = (units[-1][0], f_end)
    ranges = (
        _pack_unit_ranges(env.lines, (f_start, sig_end), units, c_size, has_body=False)
        if units
        else split_line_range(env.lines, f_start, f_end, c_size)
    )
    return _emit_ranges(env, ranges, hint)


def _build_header_stub(
    node: _PyDefNode, lines: list[str], *, include_decorators: bool
) -> list[tuple[int, str]]:
    items: list[tuple[int, str]] = []
    if include_decorators:
        for d in node.decorator_list:
            d_end = d.end_lineno or d.lineno
            items.extend((ln, lines[ln - 1]) for ln in range(d.lineno, d_end + 1))
    sig_end, inline_col = _find_python_header_end(node, lines)
    for ln in range(node.lineno, sig_end + 1):
        txt = lines[ln - 1]
        if ln == sig_end:
            if include_decorators and inline_col is not None:
                txt = f"{txt[: inline_col + 1]} ..."
            else:
                txt = f"{txt.rstrip()} ..."
        items.append((ln, txt))
    return items


def _build_class_skeleton_items(
    class_node: ast.ClassDef, class_start: int, header_end: int, lines: list[str]
) -> list[tuple[int, str]]:
    """Build compact `(lineno, text)` skeleton lines for a Python class body."""
    items = [(ln, lines[ln - 1]) for ln in range(class_start, header_end + 1)]
    for stmt in class_node.body:
        if isinstance(stmt, _FUNC_TYPES):
            items.extend(_build_header_stub(stmt, lines, include_decorators=True))
        elif isinstance(stmt, ast.ClassDef):
            items.extend(_build_header_stub(stmt, lines, include_decorators=False))
        else:
            s_end = stmt.end_lineno or stmt.lineno
            items.extend((ln, lines[ln - 1]) for ln in range(stmt.lineno, s_end + 1))
    return items


def _emit_class_children(
    env: _PyEnv, class_node: ast.ClassDef, header_end: int
) -> list[CodeChunk]:
    """Emit child method and nested class chunks inside `class_node`."""
    out: list[CodeChunk] = []
    floor = header_end
    for stmt in class_node.body:
        if isinstance(stmt, _FUNC_TYPES):
            m_s, m_e = (
                _node_start(stmt, env.lines, floor),
                stmt.end_lineno or stmt.lineno,
            )
            out.extend(
                _emit_subdivided_python_func(env, stmt, (m_s, m_e), class_node.name)
            )
            floor = m_e
        elif isinstance(stmt, ast.ClassDef):
            c_end = stmt.end_lineno or stmt.lineno
            out.extend(_emit_python_class(env, stmt, floor, class_node.name))
            floor = c_end
        else:
            floor = max(floor, stmt.end_lineno or stmt.lineno)
    return out


def _pack_skeleton_items(
    skeleton_items: list[tuple[int, str]], chunk_size: int
) -> list[list[tuple[int, str]]]:
    """Pack oversized class skeleton lines into bounded groups at item boundaries."""
    packed: list[list[tuple[int, str]]] = []
    cur_group: list[tuple[int, str]] = []
    cur_len = 0
    for ln, txt in skeleton_items:
        added = len(txt) + (1 if cur_group else 0)
        if cur_group and cur_len + added > chunk_size:
            packed.append(cur_group)
            cur_group, cur_len = [(ln, txt)], len(txt)
        else:
            cur_group.append((ln, txt))
            cur_len += added
    if cur_group:
        packed.append(cur_group)
    return packed


def _emit_skeleton_chunks(
    env: _PyEnv, bounds: tuple[int, int], items: list[tuple[int, str]], hint: SymbolHint
) -> list[CodeChunk]:
    c_start, skel_end = bounds
    skeleton_text = "\n".join(txt for _, txt in items).strip()
    if len(skeleton_text) <= env.chunk_size:
        return [_emit_one(env, c_start, skel_end, skeleton_text, hint)]
    chunks: list[CodeChunk] = []
    packed = _pack_skeleton_items(items, env.chunk_size)
    for g_idx, group in enumerate(packed):
        raw_sub = "\n".join(txt for _, txt in group).strip()
        if not raw_sub:
            continue
        g_start = c_start if g_idx == 0 else group[0][0]
        g_end = skel_end if len(packed) == 1 else max(g_start, group[-1][0])
        chunks.append(_emit_one(env, g_start, g_end, raw_sub, hint))
    return chunks


def _emit_python_class(
    env: _PyEnv, class_node: ast.ClassDef, floor: int, parent: str | None
) -> list[CodeChunk]:
    c_start = _node_start(class_node, env.lines, floor)
    c_end = class_node.end_lineno or class_node.lineno
    hint = (class_node.name, ChunkType.CLASS, parent, ast.get_docstring(class_node))
    header_end, inline_col = _find_python_header_end(class_node, env.lines)
    if inline_col is not None and any(
        isinstance(s, _DEF_TYPES) for s in class_node.body
    ):
        return [
            _emit_one(
                env, c_start, c_end, "\n".join(env.lines[c_start - 1 : c_end]), hint
            )
        ]

    items = _build_class_skeleton_items(class_node, c_start, header_end, env.lines)
    children = _emit_class_children(env, class_node, header_end)
    if not children:
        skel_end = c_end
    else:
        skel_end = min(c.start_line for c in children) - 1
        while skel_end > c_start and not env.lines[skel_end - 1].strip():
            skel_end -= 1
        skel_end = max(c_start, skel_end)
    return _emit_skeleton_chunks(env, (c_start, skel_end), items, hint) + children


def _select_active_module_group(
    group: list[ast.stmt], has_defs: bool
) -> list[ast.stmt]:
    if not has_defs:
        return group
    for idx, s in enumerate(group):
        if isinstance(s, (ast.Import, ast.ImportFrom)):
            continue
        is_doc = (
            isinstance(s, ast.Expr)
            and isinstance(s.value, ast.Constant)
            and isinstance(s.value.value, str)
        )
        if not is_doc:
            return group[idx:]
    return []


def _emit_python_module_group(
    env: _PyEnv, group: list[ast.stmt], floor: int, has_defs: bool
) -> tuple[list[CodeChunk], int]:
    if not group:
        return [], floor
    last_end = max(s.end_lineno or s.lineno for s in group)
    active = _select_active_module_group(group, has_defs)
    if not active:
        return [], last_end

    m_start = _node_start(active[0], env.lines, floor)
    m_end = active[-1].end_lineno or active[-1].lineno
    raw = "\n".join(env.lines[m_start - 1 : m_end]).strip()
    if not raw:
        return [], last_end
    if has_defs and len(raw) < 40 and sum(1 for s in raw.splitlines() if s.strip()) < 2:
        return [], last_end

    c_size = env.chunk_size
    hint = (Path(env.ctx.file_path).stem or None, ChunkType.MODULE, None, None)
    if len(raw) <= c_size:
        return [_emit_one(env, m_start, m_end, raw, hint)], m_end
    units = _python_stmt_units(active, env.lines, m_start - 1, c_size)
    if units:
        ranges = _pack_unit_ranges(
            env.lines, units[0], units[1:], c_size, has_body=True
        )
    else:
        ranges = split_line_range(env.lines, m_start, m_end, c_size)
    return _emit_ranges(env, ranges, hint), m_end


def _emit_top_level_def(
    env: _PyEnv, stmt: _PyDefNode, floor: int
) -> tuple[list[CodeChunk], int]:
    end = stmt.end_lineno or stmt.lineno
    if isinstance(stmt, ast.ClassDef):
        return _emit_python_class(env, stmt, floor, None), end
    start = _node_start(stmt, env.lines, floor)
    return _emit_subdivided_python_func(env, stmt, (start, end), None), end


def chunk_python_ast(
    repo_id: str, file_path: str, content: str, options: PythonAstOptions
) -> list[CodeChunk]:
    """Split Python source via AST hierarchy, falling back on syntax errors."""
    try:
        tree = ast.parse(content)
    except Exception:
        return options.fallback_fn(content)
    lines = content.splitlines()
    if not lines:
        return []

    imports = _extract_ast_imports(tree, lines, content)
    ctx = ChunkFileContext(repo_id, file_path, "python", imports)
    env = _PyEnv(ctx, lines, options.chunk_size, set(), options.build_chunk)
    has_defs = any(isinstance(n, _DEF_TYPES) for n in tree.body)
    chunks: list[CodeChunk] = []
    floor, pending = 0, []

    for stmt in tree.body:
        if isinstance(stmt, _DEF_TYPES):
            if pending:
                mod, floor = _emit_python_module_group(env, pending, floor, has_defs)
                chunks.extend(mod)
                pending = []
            defs, floor = _emit_top_level_def(env, stmt, floor)
            chunks.extend(defs)
        else:
            pending.append(stmt)

    if pending:
        mod, _ = _emit_python_module_group(env, pending, floor, has_defs)
        chunks.extend(mod)
    if not chunks and content.strip():
        hint = (Path(file_path).stem or None, ChunkType.MODULE, None, None)
        chunks.append(_emit_one(env, 1, len(lines), content.strip(), hint))
    return chunks


__all__ = ["ChunkBuilderFn", "FallbackChunkFn", "PythonAstOptions", "chunk_python_ast"]
