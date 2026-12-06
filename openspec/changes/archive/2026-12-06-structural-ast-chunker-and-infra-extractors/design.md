# Design

## Context

See `proposal.md` for motivation and `specs/code-chunking/spec.md` and `specs/symbol-graph-retrieval/spec.md` for behavioral contracts.

Current parser and indexer constraints shaped this design:
- `src/service.py` instantiates `LangChainCodeChunker()` and `SymbolExtractor()` with default arguments.
- `VectorStore` and `BM25LexicalStore` key chunks by `chunk_id = sha256(f"{repo_id}:{file_path}:{start_line}:{end_line}")[:16]`, so every emitted chunk within a file MUST span a unique `(start_line, end_line)` pair.
- `HybridRetriever.search()` passes each chunk's `symbol_name` directly into `GraphStore.get_symbol_centrality(chunk.symbol_name, owning_repo=chunk.repo_id)`, `get_callers(chunk.symbol_name, repo_id=None)`, and `get_callees(chunk.symbol_name, repo_id=chunk.repo_id)`. Aligning `CodeChunk.symbol_name`, `Symbol.name`, `CallEdge.source_symbol`, and `CallEdge.target_symbol` enables graph centrality and neighborhood enrichment for both code and declarative infra chunks automatically.
- `GraphStore.get_cross_repo_api_links()` joins `call_edges` (`edge_type = 'CROSS_REPO_API'`) against `symbols` (`kind = 'api_endpoint'`) using `s.name LIKE '%' || e.target_symbol || '%'` and returns `e.source_symbol` as `client_symbol`.
- `requirements.txt` does not include `PyYAML` or tree-sitter binaries; all new parsing and YAML/HCL/Rego/SQL extraction must use Python standard library primitives.
- `src/parser/ast_chunker.py` has its own dedicated legacy unit test suite (`tests/test_ast_chunker.py`) and must remain unmodified.

## Goals / Non-Goals

**Goals:**
- Replace fragile regex-based Python chunking in `LangChainCodeChunker` with AST-hierarchical partitioning while preserving `// [Context] ...` headers, deterministic IDs, and `SyntaxError` fallback.
- Attach contiguous decorators/attributes and doc-comments to brace-language declarations (`typescript`, `javascript`, `go`, `rust`, `java`, `csharp`) and prevent false symbol detection inside comments.
- Raise `LangChainCodeChunker` default sizing to `chunk_size=2000`, `chunk_overlap=200` while honoring explicit kwargs.
- Add first-class `rego` and `hcl` language support and structural chunking/symbol tagging for multi-document `yaml`, `sql`, `rego`, and `hcl`.
- Upgrade `SymbolExtractor` with comment/string-aware brace scope-stack tracking (including API client scope enrichment) and declarative extractors (`_extract_yaml_symbols`, `_extract_sql_symbols`, `_extract_rego_symbols`, `_extract_hcl_symbols`).

**Non-Goals:**
- Modifying `src/parser/ast_chunker.py` or breaking `tests/test_ast_chunker.py`.
- Adding external parser dependencies (`PyYAML`, `tree-sitter`, `sqlglot`).
- Changing SQLite schema definitions in `VectorStore`, `BM25LexicalStore`, or `GraphStore`.

## Decisions

### 1. Language Registration, Separators, and Default Chunk Sizing (`src/parser/langchain_chunker.py`)
- Add `REGO = "rego"` and `HCL = "hcl"` to `SupportedLanguage`.
- Add `".rego": SupportedLanguage.REGO.value` and `".tf": SupportedLanguage.HCL.value`, `".tfvars": SupportedLanguage.HCL.value`, `".hcl": SupportedLanguage.HCL.value` to `LANGUAGE_EXTENSIONS`.
- Update `LANGCHAIN_SEPARATORS`:
  - `yaml`: `["\n---\n", "\n\n", "\n", " ", ""]` so multi-document YAML splits on `---` boundaries first before paragraph/line fallback.
  - `rego`: `["\npackage ", "\nimport ", "\ndefault ", "\n\n", "\n", " ", ""]`.
  - `hcl`: `['\nresource "', '\ndata "', '\nmodule "', '\nvariable "', '\noutput "', '\nlocals {', '\nprovider "', '\nterraform {', "\n\n", "\n", " ", ""]`.
- Update `LangChainCodeChunker.__init__` defaults to `chunk_size: int = 2000, chunk_overlap: int = 200`, keeping `min_chunk_lines` and `max_chunk_lines` parameters and honoring explicit kwargs (e.g., `chunk_size=500, chunk_overlap=80` in `tests/test_langchain_chunker.py`).

### 2. Python AST Hierarchical Chunking (`_chunk_python_ast`)
- In `LangChainCodeChunker.chunk_file`, when `language == "python"`, invoke `self._chunk_python_ast(repo_id, file_path, content)`.
- Parse via `ast.parse(content)`. On `SyntaxError` (or unexpected AST error), fall back directly to the recursive section-splitting path so malformed/partial Python still indexes cleanly.
- Extract `file_imports` from AST `Import` / `ImportFrom` (or existing `_extract_file_imports`) and preserve the exact `// [Context] Repository: ...` header format in `_build_context_header`.
- **Attached decorators & contiguous `#` comments helper (`_python_node_start_line(node, lines)`)**:
  - Compute `ast_start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])`.
  - Walk backward from `ast_start - 2` (0-indexed) while `idx >= floor_idx` and `lines[idx].strip().startswith("#")` (stopping immediately at blank lines or non-comment code lines) to capture contiguous leading `#` comments without pulling comments belonging to an earlier blank-line-separated block.
- **Top-level functions (`ast.FunctionDef` / `ast.AsyncFunctionDef` in `tree.body`)**:
  - Emit `ChunkType.FUNCTION` with `parent_symbol = None` (removing the legacy post-class bug where `"class " in content[:start_pos]` mutated later top-level functions into `ChunkType.METHOD`).
- **Classes (`ast.ClassDef`)**:
  - Emit a compact **Class Skeleton** chunk (`ChunkType.CLASS`, `symbol_name = class_node.name`, `parent_symbol = parent_class`):
    - Include attached leading comments, class decorators, `class <Name>(...):` signature lines, class docstring (`ast.get_docstring(class_node)`), non-method class-level attributes/assignments (such as dataclass fields or constants), and compact signature stubs (e.g., decorators + `def method(args) -> ret: ...`) for methods inside `class_node.body`.
    - Set `start_line` to `_python_node_start_line(class_node, lines)` and `end_line` to the class header/attribute span before the first method (or `class_node.end_lineno` if the class has no methods) so `(start_line, end_line)` is guaranteed distinct from every child method chunk and `chunk_id` never collides.
    - If the skeleton itself exceeds `self.chunk_size`, split along line boundaries while keeping `ChunkType.CLASS` and `symbol_name = class_node.name`.
  - Emit an individual **Method** chunk (`ChunkType.METHOD`, `symbol_name = method_node.name`, `parent_symbol = class_node.name`) for every `FunctionDef`/`AsyncFunctionDef` in `class_node.body`, with full decorators and contiguous leading `#` comments attached. Recurse into nested `ast.ClassDef` nodes with `parent_symbol = class_node.name`.
- **Oversized function/method subdivision**:
  - When a function or method chunk exceeds `self.chunk_size`, subdivide along AST statement boundaries (`node.body`) using a small recursive helper that packs consecutive statements up to `self.chunk_size` (and descends into compound statement bodies or recursive line splits if an individual statement still exceeds `self.chunk_size`).
  - Include the function/method signature + decorators on the first sub-chunk and preserve `symbol_name`, `chunk_type`, `parent_symbol`, and `docstring` metadata on every sub-chunk so retrieval and context headers remain consistent.
- **Substantial top-level module blocks**:
  - Group contiguous top-level statements in `tree.body` outside `ClassDef`/`FunctionDef`/`AsyncFunctionDef` (and outside pure-import preambles when the file also defines classes/functions). Emit as `ChunkType.MODULE` (with module-stem `symbol_name` or `None`) whenever a group contains non-import executable/constant code (e.g., `app = FastAPI()`, router bindings, `CONFIG = {...}`, `if __name__ == "__main__":`) meeting substance criteria (`>= 2` non-empty lines or `>= 40` characters, or when the file has zero classes/functions so non-empty scripts never return `[]`).

### 3. Brace-Language Decorator & Doc-Comment Attachment
- For `typescript`, `javascript`, `go`, `rust`, `java`, and `csharp`, replace naive regex splitting with line-indexed declaration detection + backward attachment in `_split_brace_sections(content, language)`:
  - Identify primary declaration lines (top-level or class-level type/function/class/interface/trait/impl/namespace/record/arrow-function starts, ignoring lines inside `/* ... */` block comments).
  - Add primary patterns for `java` and `csharp` (missing previously) and expand `rust` (`pub(crate)`, `pub(super)`, `async`, `unsafe`, `impl<...>`) and `typescript`/`javascript` typed arrow functions (e.g. `export const UserProfileView: React.FC = () =>`).
  - From each declaration line index `decl_idx`, walk backward up to `prev_end_idx` to absorb contiguous preceding:
    - Single-line comments (`// ...`, `/// ...`, `//! ...`),
    - Multi-line block/doc comments (`/* ... */`, `/** ... */`) matched from closing `*/` back to opening `/*`,
    - Decorators and attributes (`@Decorator`, `@Decorator(...)` including multi-line balanced `(...)`, Rust `#[attribute(...)]` / `#![...]`, C# `[Attribute(...)]`).
    - Stop on any blank line (outside multi-line block comments or multi-line decorator parens) or non-annotation code line.
- Update `_detect_symbol_and_type` for brace languages:
  - Extract doc-comment summary (`/** ... */`, `/// ...`, contiguous leading `// ...`) into `docstring`.
  - Skip comment lines and `@`/`#[`/`[` decorator/attribute lines when scanning for the declaration keyword so prose words like `class` or `type` inside comments cannot shadow the true symbol name.
  - Detect Go receiver methods (`func (r *Type) Method(...)` -> `ChunkType.METHOD`, `parent_symbol = "Type"`), Rust/Java/C#/TS classes/structs/interfaces/enums/functions, and typed TS arrow functions.

### 4. Multi-Document YAML, SQL, Rego, and Terraform Structural Chunking
- **YAML (`yaml`)**:
  - Split multi-document YAML on lines matching `^\s*---\s*(?:#.*)?$` (ignoring an empty preamble before a leading `---` on line 1), tracking accurate 1-indexed line offsets.
  - If an individual YAML document exceeds `self.chunk_size`, split along top-level keys (`^\S[^:]*:`) or GitHub Actions `jobs:` individual job entries (`^  [A-Za-z0-9_-]+:` under `jobs:`) before falling back to `RecursiveCharacterTextSplitterCore`.
  - Pure stdlib indentation-aware detection sets `chunk_type = ChunkType.CONFIG` and extracts `symbol_name`:
    - K8s/Crossplane/ArgoCD manifest: `f"{kind}:{metadata_name}"` when both `kind:` and `metadata:` -> `name:` exist (or `kind` when `metadata.name` is absent).
    - GitHub Actions workflow: job name when chunked per-job (`parent_symbol = workflow_name`), or workflow `name:` (or first job key) when whole workflow fits in one chunk.
- **SQL (`sql`)**:
  - Primary split along top-level DDL/DML boundaries (`CREATE [OR REPLACE]`, `ALTER`, `DROP`, `SELECT`, `INSERT`, `UPDATE`, `DELETE`) while walking backward to absorb contiguous `-- ...` leading comments and `/* ... */` block comments.
  - `_detect_symbol_and_type` extracts object name from `CREATE [OR REPLACE] [UNIQUE] [TEMP|TEMPORARY] (TABLE|VIEW|MATERIALIZED VIEW|FUNCTION|PROCEDURE|INDEX|TYPE|TRIGGER|SCHEMA) [IF NOT EXISTS] [schema.]<name>` or `ALTER TABLE [IF EXISTS] [ONLY] [schema.]<name>` (stripping quotes/backticks), setting `ChunkType.FUNCTION` for `FUNCTION`/`PROCEDURE` and `ChunkType.STRUCT` for schema DDL objects.
- **Rego (`rego`)**:
  - Split along `default ` and column-0 rule/function heads while keeping `package` + `import` header lines as a package chunk (`ChunkType.MODULE`, `symbol_name = <package_path>`) and walking backward to absorb contiguous `#` comments above each rule.
  - `_detect_symbol_and_type` extracts `package <name>` and rule head names (`default <name>`, `<name>(...)`, `<name> contains ...`, `<name>[...]`, `<name> := ...`, `<name> if {`, `<name> {`), tagging rule chunks with `parent_symbol = <package_name>` and `ChunkType.FUNCTION` (or `ChunkType.CONFIG` for `default`).
- **HCL / Terraform (`hcl`)**:
  - Split along column-0 HCL top-level blocks (`resource`, `data`, `module`, `variable`, `output`, `locals`, `provider`, `terraform`, `moved`, `import`, `check`) while absorbing contiguous `#`, `//`, and `/* ... */` leading comments.
  - `_detect_symbol_and_type` emits `ChunkType.CONFIG` with canonical block identifiers:
    - `resource "<type>" "<name>"` -> `f"{type}.{name}"`
    - `data "<type>" "<name>"` -> `f"data.{type}.{name}"`
    - `module "<name>"` -> `f"module.{name}"`
    - `variable "<name>"` -> `f"var.{name}"`
    - `output "<name>"` -> `f"output.{name}"`
    - `provider "<name>"` -> `f"provider.{name}"` and `locals`/`terraform` -> `"locals"`/`"terraform"`.

### 5. Scope-Stack Tracking in `SymbolExtractor._extract_regex_symbols` (`src/parser/symbol_extractor.py`)
- **Line-preserving comment & string stripping (`src/parser/_utils.py`: `strip_comments_and_strings`, delegated by `SymbolExtractor._strip_comments_and_strings`)**:
  - Single-pass character state machine producing a same-line-count string where `//` line comments, `/* ... */` block comments (nested in Rust), `#` comments (for hash-comment languages), `--` comments (SQL), `"..."`, `` `...` `` (JS template literals / Go & Rego raw strings), and `'...'` literals have their inner characters replaced with spaces while preserving `\n` (with an optional `keep_strings=True` mode when only comments should be stripped).
  - **Rust lifetime safety**: when `language == "rust"`, recognize single-quoted character literals (`'([^'\\]|\\.)'`) without letting lifetime annotations (`'a`, `'static`, `<'a>`) open a string state.
- **Scope-stack & brace tracking**:
  - Maintain `scope_stack: List[Tuple[str, str, int]]` (`("container" | "callable", name, entry_depth)`) and `pending_scope: Optional[Tuple[str, str]]` (for Allman-style `{` on the following line in C#/Java/C++/Rust).
  - Track `brace_depth`:
    - Recognize containers (`class`, `interface`, `struct`, `enum`, `trait`, `impl` target type) and callables (TS/JS `function` and typed/untyped arrow functions, TS/JS/Java/C# class methods when inside a container outside a callable, Go top-level `func` and receiver methods `func (r *Type) Name(...)`, Rust `fn` with `parent_symbol` from enclosing `impl`/`trait` container). Nested functions declared inside another function push onto the callable scope stack for inner `source_symbol` attribution while preserving `kind="method"` and `parent_symbol=<container>` specifically for class/struct/interface/impl methods.
    - Include `parent_symbol` in `Symbol.symbol_id` (`f"{repo_id}:{file_path}:{parent + '.' if parent else ''}{sym_name}"`) to avoid collisions across classes in one file.
    - Record `line_scopes: Dict[int, str]` mapping 1-indexed line numbers to the innermost enclosing callable name.
    - Before pushing/popping braces at the end of line `i`:
      - Determine `effective_caller` (newly declared callable on line `i`, or innermost `"callable"` on `scope_stack`, or `f"line_{i + 1}"` at top-level file scope).
      - Scan calls `([A-Za-z0-9_$]+)\s*\(` on the **comment/string-stripped** line `i`:
        - If a callable was declared on line `i`, only scan calls *after* its parameter signature (or skip matches equal to the declared symbol name on the declaration signature) so declaration lines never emit self-call edges (`foo -> foo`).
        - Filter control/syntax keywords (`if`, `for`, `while`, `switch`, `catch`, `return`, `sizeof`, `typeof`, `await`, `throw`, `new`, `match`, `else`, `foreach`, `using`, `lock`, `fn`, `func`, `function`).
    - Update `brace_depth` using `{` and `}` counts on the stripped line `i` and pop scopes whose `entry_depth > brace_depth`.
- **API Signature Scope Association**:
  - Populate `line_scopes` in both `_extract_python` (from AST function/method line ranges) and `_extract_regex_symbols` (from the scope stack), and pass `line_scopes` into `_extract_api_signatures(repo_id, file_path, content, line_scopes=line_scopes)`.
  - Client call `CallEdge` records (`edge_type="CROSS_REPO_API"`) set `source_symbol = line_scopes.get(idx + 1, f"line_{idx + 1}")`, preserving all existing endpoint symbols, route targets, and `GraphStore.get_cross_repo_api_links()` semantics.

### 6. Declarative Infrastructure & Schema Extractors (`src/parser/symbol_extractor.py`)
Route `extract_symbols_and_edges` by `language`:
- `python` -> `_extract_python` + `_extract_api_signatures`
- `yaml` -> `_extract_yaml_symbols`
- `sql` -> `_extract_sql_symbols`
- `rego` -> `_extract_rego_symbols`
- `hcl` -> `_extract_hcl_symbols`
- `markdown`, `json`, `toml`, `text` -> return `[], []` (prevents spurious regex call edges on prose/data)
- all other code languages -> `_extract_regex_symbols` + `_extract_api_signatures`

Extractor contracts:
- **`_extract_yaml_symbols`**:
  - Split multi-document YAML on `---` tracking document line offsets.
  - For K8s/Crossplane/ArgoCD manifests (`kind:` + `metadata.name:`): emit `Symbol(name=f"{kind}:{name}", kind="k8s_resource", ...)`. Scan indentation-scoped blocks for `compositionRef` (`name: <x>` -> target `f"Composition:{x}"`), `compositeTypeRef` (`kind: <k>` -> target `k`), `configMapRef`/`configMapKeyRef` (`name: <x>` -> target `f"ConfigMap:{x}"`), and `secretRef`/`secretKeyRef` (`name: <x>` -> target `f"Secret:{x}"`), emitting `CallEdge(source_symbol=doc_symbol, target_symbol=target, edge_type="YAML_REF", line_number=...)`.
  - For GitHub Actions workflows (`on:` / `jobs:`): emit optional workflow `Symbol(kind="github_workflow")` plus per-job `Symbol(name=job_id, kind="github_job", parent_symbol=workflow_name)` for each key under `jobs:`.
- **`_extract_sql_symbols`**:
  - Strip SQL `--` and `/* ... */` comments (preserving line numbers) and split statements on `;` (or DDL boundaries).
  - Emit `Symbol` for `CREATE [OR REPLACE] [UNIQUE] [TEMP|TEMPORARY] (TABLE|VIEW|MATERIALIZED VIEW|FUNCTION|PROCEDURE|INDEX|TYPE|TRIGGER|SCHEMA)` (`sql_table`, `sql_view`, `sql_function`, `sql_procedure`, `sql_index`, `sql_type`, etc.) and `ALTER TABLE <name>` (`sql_table`), using line-aware `symbol_id` on `ALTER TABLE` to avoid overwriting the `CREATE TABLE` row.
  - Inside `CREATE TABLE <src>` and `ALTER TABLE <src>`, emit `CallEdge(source_symbol=src, target_symbol=ref_tbl, edge_type="SQL_FK", line_number=...)` for every `REFERENCES [schema.]<ref_tbl>` clause.
- **`_extract_rego_symbols`**:
  - Strip `#` comments and strings (line-preserving).
  - Emit `Symbol(name=pkg, kind="rego_package")` for `package <pkg>`.
  - Emit `Symbol(name=rule, kind="rego_rule", parent_symbol=pkg)` for `default <rule>` and column-0 rule/function definitions.
  - Inside each rule body, emit `CallEdge(source_symbol=rule, target_symbol=target, edge_type="CALLS")` for helper function calls `helper(...)` and references to declared rule names or `data.<...>.<rule>` targets (excluding self-references, `input`, `data`, and Rego built-ins/keywords).
- **`_extract_hcl_symbols`**:
  - Strip `#`, `//`, and `/* ... */` comments and track top-level `{`/`}` block boundaries.
  - Emit symbols with matching `kind` and canonical Terraform names:
    - `resource "<t>" "<n>"` -> `name=f"{t}.{n}"`, `kind="tf_resource"`
    - `data "<t>" "<n>"` -> `name=f"data.{t}.{n}"`, `kind="tf_data"`
    - `module "<n>"` -> `name=f"module.{n}"`, `kind="tf_module"`
    - `variable "<n>"` -> `name=f"var.{n}"`, `kind="tf_variable"`
    - `output "<n>"` -> `name=f"output.{n}"`, `kind="tf_output"`
  - Emit `CallEdge(..., edge_type="TF_REF")` inside block bodies for `var.<name>`, `module.<name>`, `data.<type>.<name>`, and declared `<resource_type>.<resource_name>` references.

## Risks / Trade-offs

- **Default `chunk_size` increase (`800 -> 2000`)** -> Existing tests explicitly pass `chunk_size=500` or `chunk_size=400`, while production indexing in `src/service.py` uses defaults. Verify `test_e2e_rag.py` and `test_langchain_chunker.py` remain green and multi-construct files still split cleanly on primary boundaries.
- **Regex/heuristic parsing for YAML/SQL/HCL/Rego without external parser libraries** -> Helm Go-template braces `{{ ... }}` or complex nested HCL expressions could confuse naive brace/indent checks. Mitigation: ignore `{{ ... }}` interpolation sequences when tracking YAML/HCL structure and fall back gracefully on malformed syntax without raising exceptions.
- **Rust lifetimes vs single-quoted chars in comment/string stripper** -> Treating `'` unconditionally as a string delimiter breaks Rust files containing `'a` lifetimes. Mitigation: special-case Rust character literals `'([^'\\]|\\.)'` instead of opening a multi-character single-quoted string state.
- **Non-Python declaration regex false positives on method calls** -> Scanning bare `name(...) {` inside a class could match control keywords (`if (...) {`). Mitigation: explicitly exclude language control keywords and require valid method declaration syntax at the start of the stripped line inside an active container scope (`enclosing_callable is None`).
