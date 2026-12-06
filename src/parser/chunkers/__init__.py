"""Modular language-specific chunking and structural splitting package."""

from .infra_chunker import detect_symbol_and_type, split_sections_with_lines
from .languages import (
    DEFAULT_SEPARATORS,
    LANGCHAIN_SEPARATORS,
    LANGUAGE_EXTENSIONS,
    ChunkFileContext,
    SectionSpan,
    SupportedLanguage,
    SymbolHint,
    extract_file_imports,
)
from .python_ast import PythonAstOptions, chunk_python_ast
from .splitter_core import RecursiveCharacterTextSplitterCore, reserve_unique_span

__all__ = [
    "ChunkFileContext",
    "DEFAULT_SEPARATORS",
    "LANGCHAIN_SEPARATORS",
    "LANGUAGE_EXTENSIONS",
    "PythonAstOptions",
    "RecursiveCharacterTextSplitterCore",
    "SectionSpan",
    "SupportedLanguage",
    "SymbolHint",
    "chunk_python_ast",
    "detect_symbol_and_type",
    "extract_file_imports",
    "reserve_unique_span",
    "split_sections_with_lines",
]
