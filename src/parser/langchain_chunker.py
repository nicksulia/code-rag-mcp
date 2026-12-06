"""Facade for multi-language AST and structural code chunking."""

import hashlib
from pathlib import Path

from ..models.schema import ChunkType, CodeChunk
from .chunkers import (
    DEFAULT_SEPARATORS,
    LANGCHAIN_SEPARATORS,
    LANGUAGE_EXTENSIONS,
    ChunkFileContext,
    PythonAstOptions,
    RecursiveCharacterTextSplitterCore,
    SectionSpan,
    SupportedLanguage,
    SymbolHint,
    chunk_python_ast,
    detect_symbol_and_type,
    extract_file_imports,
    reserve_unique_span,
    split_sections_with_lines,
)


class LangChainCodeChunker:
    """Multi-language chunker combining Python AST and structural section splitting."""

    def __init__(
        self,
        chunk_size: int = 2000,
        chunk_overlap: int = 200,
        min_chunk_lines: int = 2,
        max_chunk_lines: int = 150,
    ) -> None:
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.min_chunk_lines = min_chunk_lines
        self.max_chunk_lines = max_chunk_lines

    def detect_language(self, file_path: str) -> str:
        """Detect language identifier from file extension."""
        ext = Path(file_path).suffix.lower()
        return LANGUAGE_EXTENSIONS.get(ext, "text")

    def _make_chunk_id(
        self, repo_id: str, file_path: str, start_line: int, end_line: int
    ) -> str:
        raw = f"{repo_id}:{file_path}:{start_line}:{end_line}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _build_context_header(
        self, file_ctx: ChunkFileContext, symbol_hint: SymbolHint
    ) -> str:
        symbol_name, chunk_type, parent_symbol, docstring = symbol_hint or (
            None,
            ChunkType.BLOCK,
            None,
            None,
        )
        header_lines = [
            f"// [Context] Repository: {file_ctx.repo_id} | "
            f"File: {file_ctx.file_path} | Language: {file_ctx.language}"
        ]
        if parent_symbol and symbol_name:
            header_lines.append(
                f"// Scope: {parent_symbol} -> {symbol_name} ({chunk_type.value})"
            )
        elif symbol_name:
            header_lines.append(f"// Symbol: {symbol_name} ({chunk_type.value})")
        elif chunk_type != ChunkType.BLOCK:
            header_lines.append(f"// Type: {chunk_type.value}")

        clean_imports = [
            imp.strip() for imp in file_ctx.file_imports[:4] if imp.strip()
        ]
        if clean_imports:
            header_lines.append(f"// Top Imports: {', '.join(clean_imports)}")

        if docstring:
            clean_doc = docstring.strip().replace("\n", " ")[:150]
            header_lines.append(f"// Doc: {clean_doc}")

        return "\n".join(header_lines)

    def _build_code_chunk(
        self, file_ctx: ChunkFileContext, section: SectionSpan
    ) -> CodeChunk:
        start_line, end_line, raw_content, hint = section
        symbol_name, chunk_type, parent_symbol, docstring = hint or (
            None,
            ChunkType.BLOCK,
            None,
            None,
        )
        header = self._build_context_header(
            file_ctx, (symbol_name, chunk_type, parent_symbol, docstring)
        )
        return CodeChunk(
            chunk_id=self._make_chunk_id(
                file_ctx.repo_id, file_ctx.file_path, start_line, end_line
            ),
            repo_id=file_ctx.repo_id,
            file_path=file_ctx.file_path,
            language=file_ctx.language,
            start_line=start_line,
            end_line=end_line,
            raw_content=raw_content,
            enriched_content=f"{header}\n{raw_content}",
            symbol_name=symbol_name,
            chunk_type=chunk_type,
            parent_symbol=parent_symbol,
            imports=file_ctx.file_imports[:5],
            docstring=docstring,
        )

    def _chunk_sections(
        self, repo_id: str, file_path: str, content: str, language: str
    ) -> list[CodeChunk]:
        sections = split_sections_with_lines(
            content, language, self.chunk_size, self.chunk_overlap
        )
        if not sections:
            return []

        file_ctx = ChunkFileContext(
            repo_id=repo_id,
            file_path=file_path,
            language=language,
            file_imports=extract_file_imports(content, language),
        )
        chunks: list[CodeChunk] = []
        used_spans: set[tuple[int, int]] = set()

        for start_line, end_line, clean_split, hint in sections:
            if not clean_split.strip():
                continue
            resolved_hint = (
                hint
                if hint is not None
                else detect_symbol_and_type(clean_split, language)
            )
            span = reserve_unique_span(start_line, end_line, used_spans)
            chunks.append(
                self._build_code_chunk(
                    file_ctx, (span[0], span[1], clean_split, resolved_hint)
                )
            )
        return chunks

    def chunk_file(self, repo_id: str, file_path: str, content: str) -> list[CodeChunk]:
        """Split a source file into AST or structural chunks with context headers."""
        if not content or not content.strip():
            return []

        normalized = content.replace("\r\n", "\n").replace("\r", "\n")
        language = self.detect_language(file_path)
        if language == SupportedLanguage.PYTHON.value:
            options = PythonAstOptions(
                chunk_size=self.chunk_size,
                build_chunk=self._build_code_chunk,
                fallback_fn=lambda text: self._chunk_sections(
                    repo_id, file_path, text, "python"
                ),
            )
            return chunk_python_ast(repo_id, file_path, normalized, options)

        return self._chunk_sections(repo_id, file_path, normalized, language)


ASTChunker = LangChainCodeChunker
LangChainChunker = LangChainCodeChunker
CodeChunker = LangChainCodeChunker

__all__ = [
    "ASTChunker",
    "CodeChunker",
    "DEFAULT_SEPARATORS",
    "LANGCHAIN_SEPARATORS",
    "LANGUAGE_EXTENSIONS",
    "LangChainChunker",
    "LangChainCodeChunker",
    "RecursiveCharacterTextSplitterCore",
    "SectionSpan",
    "SupportedLanguage",
    "SymbolHint",
]
