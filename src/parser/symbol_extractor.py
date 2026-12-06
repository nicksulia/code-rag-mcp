"""Symbol and dependency extractor facade delegating to language extractors."""

from collections.abc import Callable

from ..models.routes import (
    join_route_paths,
    normalize_route_template,
    split_route_method,
)
from ..models.schema import CallEdge, Symbol
from ._utils import strip_comments_and_strings
from .extractors import (
    CLIENT_CALL_PATTERN,
    FETCH_CALL_PATTERN,
    JS_ENDPOINT_PATTERN,
    PY_ENDPOINT_PATTERN,
    RoutePatterns,
    ScopeContext,
    ScopeTables,
    extract_api_and_contract_edges,
    extract_hcl_symbols,
    extract_openapi_json_symbols,
    extract_python_symbols,
    extract_regex_symbols,
    extract_rego_symbols,
    extract_sql_symbols,
    extract_yaml_symbols,
)

_NON_CODE_LANGUAGES: frozenset[str] = frozenset({"markdown", "json", "toml", "text"})

_DeclarativeExtractor = Callable[[str, str, str], tuple[list[Symbol], list[CallEdge]]]
_DECLARATIVE_EXTRACTORS: dict[str, _DeclarativeExtractor] = {
    "yaml": extract_yaml_symbols,
    "sql": extract_sql_symbols,
    "rego": extract_rego_symbols,
    "hcl": extract_hcl_symbols,
    "json": extract_openapi_json_symbols,
}


class SymbolExtractor:
    """Extracts symbols, call edges, API routes, and polyglot contracts."""

    def __init__(self) -> None:
        """Initialize compiled endpoint and HTTP client regex attributes."""
        self.py_endpoint_pattern = PY_ENDPOINT_PATTERN
        self.js_endpoint_pattern = JS_ENDPOINT_PATTERN
        self.client_call_pattern = CLIENT_CALL_PATTERN
        self.fetch_call_pattern = FETCH_CALL_PATTERN

    def _strip_comments_and_strings(self, content: str, language: str) -> str:
        """Replace comments and string literals with spaces preserving offsets."""
        return strip_comments_and_strings(content, language, keep_strings=False)

    def extract_symbols_and_edges(
        self, repo_id: str, file_path: str, content: str, language: str
    ) -> tuple[list[Symbol], list[CallEdge]]:
        """Extract symbols and dependency edges for *content* in *language*."""
        if not content or not content.strip():
            return [], []

        normalized = content.replace("\r\n", "\n").replace("\r", "\n")
        lang = (language or "").lower()

        declarative = _DECLARATIVE_EXTRACTORS.get(lang)
        if declarative is not None:
            return declarative(repo_id, file_path, normalized)
        if lang in _NON_CODE_LANGUAGES:
            return [], []

        scopes = ScopeTables()
        if lang == "python":
            symbols, edges = extract_python_symbols(
                repo_id, file_path, normalized, scopes=scopes
            )
        else:
            symbols, edges = extract_regex_symbols(
                repo_id, file_path, normalized, lang, scopes=scopes
            )

        patterns = RoutePatterns(
            py_endpoint=self.py_endpoint_pattern,
            js_endpoint=self.js_endpoint_pattern,
            client_call=self.client_call_pattern,
            fetch_call=self.fetch_call_pattern,
        )
        api_symbols, api_edges = extract_api_and_contract_edges(
            ScopeContext(repo_id, file_path, lang, scopes),
            normalized,
            patterns,
        )
        symbols.extend(api_symbols)
        edges.extend(api_edges)
        return symbols, edges


__all__ = [
    "SymbolExtractor",
    "join_route_paths",
    "normalize_route_template",
    "split_route_method",
]
