# Spec Delta: code-chunking

## MODIFIED Requirements

### Requirement: Cohesive structural chunk sizing

`LangChainCodeChunker` SHALL default to `chunk_size = 2000` and `chunk_overlap = 200` so typical functions, methods, classes, and infrastructure blocks remain intact as single cohesive chunks, while honoring explicit `chunk_size` and `chunk_overlap` constructor arguments. The dead legacy module `src/parser/ast_chunker.py` SHALL be removed while retaining the `ASTChunker` compatibility alias (`ASTChunker = LangChainCodeChunker`) exported from `src/parser/langchain_chunker.py` and `src/parser/__init__.py`.

#### Scenario: Default chunker keeps typical functions unfragmented while explicit overrides are respected

- **WHEN** `LangChainCodeChunker()` is instantiated with default parameters versus explicit `LangChainCodeChunker(chunk_size=500, chunk_overlap=80)`
- **THEN** the default instance uses `chunk_size = 2000` and `chunk_overlap = 200` to keep a ~1,200-character function in one chunk, whereas the explicitly configured instance retains `chunk_size = 500` and `chunk_overlap = 80`

#### Scenario: Legacy ASTChunker import path from src.parser remains compatible after ast_chunker removal

- **WHEN** `src/parser/ast_chunker.py` is deleted and a caller imports `ASTChunker` from `src.parser` or `src.parser.langchain_chunker`
- **THEN** `ASTChunker` resolves cleanly to `LangChainCodeChunker` and chunks code without errors
