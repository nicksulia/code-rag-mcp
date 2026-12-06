# Proposal

## Why

`LangChainCodeChunker` currently splits all languages—including Python—with regex delimiters and an 800-character default window, which fragments mid-sized functions, detaches decorators and doc-comments from the declarations they annotate, misclassifies module-level Python functions after a class as methods, and lacks structural awareness for multi-document YAML, OPA Rego, and Terraform/HCL. Meanwhile, `SymbolExtractor` attributes non-Python call edges to synthetic `line_<N>` identifiers instead of enclosing function/method scopes and produces zero structured symbols or dependency edges for YAML, SQL, Rego, and Terraform files.

## What Changes

- Introduce Python AST-based hierarchical chunking (`_chunk_python_ast`) in `src/parser/langchain_chunker.py` that attaches decorators and contiguous leading `#` comments, emits compact class skeletons (`ChunkType.CLASS`) plus per-method chunks (`ChunkType.METHOD`), keeps top-level functions as `ChunkType.FUNCTION` with `parent_symbol=None`, subdivides oversized functions at AST statement boundaries, emits substantial module-level blocks, and falls back to recursive splitting on `SyntaxError`.
- Enhance brace-language chunking (`typescript`, `javascript`, `go`, `rust`, `java`, `csharp`) to walk backward from primary declaration splits so contiguous decorators/attributes (`@Decorator`, `#[attr]`, `[Attribute]`) and doc-comments (`/** ... */`, `/// ...`, `// ...`) remain attached to their declaration chunks.
- Increase default `LangChainCodeChunker` sizing from `chunk_size=800, chunk_overlap=100` to `chunk_size=2000, chunk_overlap=200` (preserving explicit constructor overrides) and leave `src/parser/ast_chunker.py` untouched for backwards compatibility.
- Add `SupportedLanguage.REGO` (`.rego`) and `SupportedLanguage.HCL` (`.tf`, `.tfvars`, `.hcl`), prioritize `"\n---\n"` separation for multi-document YAML, and extract structural `symbol_name` and `chunk_type` metadata for YAML (`kind:metadata.name`, GitHub Actions workflow/job names), SQL (`CREATE [OR REPLACE] (TABLE|VIEW|FUNCTION|PROCEDURE|INDEX|TYPE)` and `ALTER TABLE`), Rego (`package` and rule heads), and HCL (`resource`, `data`, `module`, `variable`, `output`).
- Upgrade `SymbolExtractor` in `src/parser/symbol_extractor.py` with comment/string-aware brace scope-stack tracking so non-Python symbols (`typescript`, `javascript`, `go`, `rust`, `java`, `csharp`) capture class/struct/impl methods with `parent_symbol` and real enclosing `CallEdge.source_symbol` names (including enclosing function scope for API client calls when available), skipping declaration-line self-calls and falling back to `line_<N>` only at top-level file scope.
- Add declarative infrastructure and schema symbol/edge extractors (`_extract_yaml_symbols`, `_extract_sql_symbols`, `_extract_rego_symbols`, `_extract_hcl_symbols`) emitting K8s/Crossplane/ArgoCD/GitHub Actions symbols and `YAML_REF` edges, SQL DDL symbols and `SQL_FK` edges, Rego package/rule symbols and rule call edges, and Terraform `tf_*` block symbols and references.

## Capabilities

### New Capabilities
- `code-chunking`: Structural AST-hierarchical Python chunking, brace-language decorator/doc-comment attachment, cohesive default chunk sizing, and multi-document YAML, SQL, Rego, and Terraform/HCL structural chunking in `LangChainCodeChunker`.

### Modified Capabilities
- `symbol-graph-retrieval`: Enclosing scope-stack tracking for non-Python call edges and declarative infrastructure/schema symbol and dependency extraction (YAML, SQL, Rego, HCL) in `SymbolExtractor`.

## Impact

- `src/parser/_utils.py`: Shared stdlib line-preserving `strip_comments_and_strings` helper (with safe Rust `'a` lifetime handling) used by both the chunker and symbol extractor.
- `src/parser/langchain_chunker.py`: `SupportedLanguage`, `LANGUAGE_EXTENSIONS`, `LANGCHAIN_SEPARATORS`, `LangChainCodeChunker` defaults, Python AST hierarchical chunker, brace-language backward attachment, and YAML/SQL/Rego/HCL structural chunking and symbol detection.
- `src/parser/symbol_extractor.py`: Scope-stack tracking in `_extract_regex_symbols`, scope-aware `_extract_api_signatures`, and `_extract_yaml_symbols`, `_extract_sql_symbols`, `_extract_rego_symbols`, `_extract_hcl_symbols`.
- `src/parser/ast_chunker.py`: Unchanged (existing `tests/test_ast_chunker.py` preserved).
- `tests/test_structural_chunker_and_extractors.py` (new) plus verification of existing parser, symbol graph, skills indexing, and e2e tests (`tests/test_langchain_chunker.py`, `tests/test_ast_chunker.py`, `tests/test_github_skills_indexing.py`, `tests/test_symbol_graph.py`, `tests/test_e2e_rag.py`).
