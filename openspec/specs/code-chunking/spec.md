# code-chunking Specification

## Purpose

Provides AST-hierarchical Python chunking, decorator- and doc-comment-preserving brace-language chunking, cohesive default chunk sizing, and structural splitting and symbol tagging for YAML, SQL, Rego, and Terraform/HCL files.

## Requirements

### Requirement: Decorator-preserving Python AST hierarchical chunking

The chunker SHALL parse valid Python files via the Python AST and partition them hierarchically with deterministic 1-indexed `start_line`/`end_line` coordinates, deterministic `chunk_id` values, and preserved `// [Context]` headers in `enriched_content`, falling back to recursive splitting when a file raises `SyntaxError`. Each class definition SHALL emit a compact class skeleton chunk (`ChunkType.CLASS`) and separate per-method chunks (`ChunkType.METHOD`, `parent_symbol` set to the enclosing class name); each top-level function SHALL emit `ChunkType.FUNCTION` with `parent_symbol = None` even when preceded by a class definition in the same file; every class, method, and function chunk SHALL include its attached decorators and contiguous leading `#` comments; functions or methods exceeding `chunk_size` SHALL subdivide at AST statement boundaries while preserving `symbol_name`, `chunk_type`, and `parent_symbol` across sub-chunks; and substantial top-level module blocks outside function and class definitions SHALL be emitted rather than dropped.

#### Scenario: Decorated routes and methods preserve decorators and leading comments

- **WHEN** a Python file contains a decorated FastAPI endpoint or decorated class method preceded by contiguous `#` comments
- **THEN** the emitted chunk's `raw_content` and `start_line` include both the contiguous `#` comments and all attached `@decorator` lines alongside the function or method definition

#### Scenario: Module-level function after a class keeps FUNCTION type and no parent

- **WHEN** a Python file defines a `class PaymentProcessor` followed later in the file by a module-level `def calculate_tax(...)`
- **THEN** `PaymentProcessor` emits a `ChunkType.CLASS` skeleton, its methods emit `ChunkType.METHOD` with `parent_symbol = "PaymentProcessor"`, and `calculate_tax` emits `ChunkType.FUNCTION` with `parent_symbol = None`

#### Scenario: Oversized Python function subdivides along AST statement boundaries

- **WHEN** a Python function or method exceeds the configured `chunk_size`
- **THEN** the chunker splits it along AST statement boundaries into sequential chunks that all retain `symbol_name`, `chunk_type`, and `parent_symbol`

#### Scenario: Substantial top-level module block is preserved and syntax errors fall back safely

- **WHEN** a Python file contains substantial module-level statements outside classes and functions, or another Python file contains a `SyntaxError`
- **THEN** the valid file emits chunks for its substantial top-level module block in addition to classes/functions, and the malformed file falls back to recursive text splitting without raising an exception

### Requirement: Brace-language decorator and doc-comment attachment

For brace-delimited programming languages (`typescript`, `javascript`, `go`, `rust`, `java`, `csharp`), primary declaration splitting SHALL walk backward across contiguous preceding lines to absorb attached decorators or attributes (`@Decorator(...)`, `#[attribute]`, `[Attribute]`) and contiguous doc-comments (`/** ... */`, `/// ...`, `// ...`) into the following declaration chunk rather than leaving them stranded at the end of a preceding chunk.

#### Scenario: JSDoc and decorators stay attached to TypeScript and Java declarations

- **WHEN** a TypeScript or Java file contains `/** ... */` doc-comments and `@Controller(...)` / `@RestController` decorators immediately above a class or method declaration
- **THEN** the doc-comment and decorator lines appear in the declaration's chunk rather than the trailing lines of the previous chunk

#### Scenario: Go doc-comments and Rust attributes stay attached to their declarations

- **WHEN** a Go file precedes `type` or `func` declarations with contiguous `// ...` comments, or a Rust file precedes a `struct` or `fn` with `/// ...` doc-comments and `#[derive(...)]` attributes
- **THEN** each declaration chunk starts at its leading doc-comment or attribute line and includes the full annotated header

### Requirement: Cohesive structural chunk sizing

`LangChainCodeChunker` SHALL default to `chunk_size = 2000` and `chunk_overlap = 200` so typical functions, methods, classes, and infrastructure blocks remain intact as single cohesive chunks, while honoring explicit `chunk_size` and `chunk_overlap` constructor arguments. The dead legacy module `src/parser/ast_chunker.py` SHALL be removed while retaining the `ASTChunker` compatibility alias (`ASTChunker = LangChainCodeChunker`) exported from `src/parser/langchain_chunker.py` and `src/parser/__init__.py`.

#### Scenario: Default chunker keeps typical functions unfragmented while explicit overrides are respected

- **WHEN** `LangChainCodeChunker()` is instantiated with default parameters versus explicit `LangChainCodeChunker(chunk_size=500, chunk_overlap=80)`
- **THEN** the default instance uses `chunk_size = 2000` and `chunk_overlap = 200` to keep a ~1,200-character function in one chunk, whereas the explicitly configured instance retains `chunk_size = 500` and `chunk_overlap = 80`

#### Scenario: Legacy ASTChunker import path from src.parser remains compatible after ast_chunker removal

- **WHEN** `src/parser/ast_chunker.py` is deleted and a caller imports `ASTChunker` from `src.parser` or `src.parser.langchain_chunker`
- **THEN** `ASTChunker` resolves cleanly to `LangChainCodeChunker` and chunks code without errors

### Requirement: Multi-document YAML, SQL, Rego, and Terraform structural chunking

The chunker SHALL recognize `.rego` as `rego` and `.tf`, `.tfvars`, and `.hcl` as `hcl`, prioritize `"\n---\n"` document boundaries when chunking YAML, and assign structural symbol and chunk-type metadata across declarative files: YAML documents SHALL emit `ChunkType.CONFIG` with `kind:metadata.name` (or GitHub Actions workflow/job name) as `symbol_name`; SQL DDL chunks SHALL extract object names from `CREATE [OR REPLACE] (TABLE|VIEW|FUNCTION|PROCEDURE|INDEX|TYPE)` and `ALTER TABLE` statements; Rego chunks SHALL extract `package` and rule head names; and HCL/Terraform chunks SHALL emit `ChunkType.CONFIG` with `resource`, `data`, `module`, `variable`, and `output` block identifiers.

#### Scenario: Multi-document YAML splits on document markers and tags resource or workflow names

- **WHEN** a multi-document Kubernetes/Crossplane YAML file separated by `---` and a GitHub Actions workflow YAML file are chunked
- **THEN** each YAML document becomes a separate `ChunkType.CONFIG` chunk tagged with `symbol_name` such as `Deployment:auth-service` or the workflow/job name

#### Scenario: SQL, Rego, and Terraform files produce structurally named chunks

- **WHEN** `.sql` migrations (`CREATE TABLE`, `CREATE OR REPLACE VIEW`, `ALTER TABLE`), `.rego` policies (`package`, rule heads), and `.tf`/`.hcl` manifests (`resource`, `data`, `module`, `variable`, `output`) are chunked
- **THEN** each chunk carries accurate `language`, extracted `symbol_name` (such as `aws_s3_bucket.assets` or `var.region` with `ChunkType.CONFIG` for Terraform), and deterministic line coordinates
