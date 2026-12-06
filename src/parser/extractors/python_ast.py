"""Python AST symbol and call-edge extractor with regex fallback."""

import ast

from ...models.schema import CallEdge, Symbol
from .brace_regex import ScopeTables, extract_regex_symbols


def _record_scope(
    scopes: dict[int, str] | None,
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    name: str,
) -> None:
    if scopes is None:
        return
    dec_lines = [getattr(d, "lineno", node.lineno) for d in node.decorator_list]
    start_ln = min([node.lineno, *dec_lines])
    end_ln = node.end_lineno or node.lineno
    for ln in range(start_ln, end_ln + 1):
        scopes[ln] = name


class _PythonSymbolVisitor(ast.NodeVisitor):
    """AST visitor collecting class/function definitions, scopes, and call edges."""

    def __init__(
        self,
        repo_id: str,
        file_path: str,
        scopes: ScopeTables | None = None,
    ) -> None:
        self.repo_id = repo_id
        self.file_path = file_path
        self.scopes = scopes
        self.symbols: list[Symbol] = []
        self.edges: list[CallEdge] = []
        self.current_class: str | None = None
        self.current_func: str | None = None

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """Record a class symbol and visit its body with enclosing class state."""
        sym_id = f"{self.repo_id}:{self.file_path}:{node.name}"
        self.symbols.append(
            Symbol(
                symbol_id=sym_id,
                repo_id=self.repo_id,
                name=node.name,
                kind="class",
                file_path=self.file_path,
                line_number=node.lineno,
                signature=f"class {node.name}",
                docstring=ast.get_docstring(node),
            )
        )
        if self.scopes is not None:
            _record_scope(self.scopes.class_scopes, node, node.name)
        old_class = self.current_class
        self.current_class = node.name
        self.generic_visit(node)
        self.current_class = old_class

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Record a synchronous function or method symbol."""
        self._handle_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Record an asynchronous function or method symbol."""
        self._handle_func(node)

    def _handle_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        kind = "method" if self.current_class else "function"
        prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
        sig = f"{prefix}def {node.name}(...)"
        qual = f"{self.current_class}.{node.name}" if self.current_class else node.name
        sym_id = f"{self.repo_id}:{self.file_path}:{qual}"

        self.symbols.append(
            Symbol(
                symbol_id=sym_id,
                repo_id=self.repo_id,
                name=node.name,
                kind=kind,
                file_path=self.file_path,
                line_number=node.lineno,
                signature=sig,
                docstring=ast.get_docstring(node),
                parent_symbol=self.current_class,
            )
        )
        if self.scopes is not None:
            _record_scope(self.scopes.line_scopes, node, node.name)

        old_func = self.current_func
        self.current_func = node.name
        self.generic_visit(node)
        self.current_func = old_func

    def visit_Call(self, node: ast.Call) -> None:
        """Record a `CALLS` edge from the active function/method to the callee."""
        target = ""
        if isinstance(node.func, ast.Name):
            target = node.func.id
        elif isinstance(node.func, ast.Attribute):
            target = node.func.attr

        if target and self.current_func:
            edge_id = (
                f"{self.repo_id}:{self.file_path}:"
                f"{self.current_func}->{target}:{node.lineno}"
            )
            self.edges.append(
                CallEdge(
                    edge_id=edge_id,
                    source_repo=self.repo_id,
                    source_file=self.file_path,
                    source_symbol=self.current_func,
                    target_repo=None,
                    target_file=None,
                    target_symbol=target,
                    edge_type="CALLS",
                    line_number=node.lineno,
                )
            )
        self.generic_visit(node)


def extract_python_symbols(
    repo_id: str,
    file_path: str,
    content: str,
    scopes: ScopeTables | None = None,
) -> tuple[list[Symbol], list[CallEdge]]:
    """Extract Python symbols, call edges, and line scopes using `ast`."""
    try:
        tree = ast.parse(content)
    except Exception:
        return extract_regex_symbols(
            repo_id, file_path, content, "python", scopes=scopes
        )

    visitor = _PythonSymbolVisitor(repo_id, file_path, scopes=scopes)
    visitor.visit(tree)
    return visitor.symbols, visitor.edges
