# mcp-server Specification

## Purpose

Exposes the multi-repository code-intelligence tool catalog to AI coding assistants over the Model Context Protocol (JSON-RPC 2.0), so agents can search indexed codebases, navigate symbols, and read full files from registered repositories as native tools.

## Requirements

### Requirement: `read_file` Tool

The MCP server SHALL expose a `read_file` tool that returns the full text content of a single file from a registered repository, equivalent to the REST endpoint `GET /api/v1/file`.

Arguments:

- `repo_id` (`string`, **required**): the unique repository ID containing the file (e.g. `'auth-service'`).
- `path` (`string`, **required**): the file path relative to the repository root (e.g. `'src/auth/service.py'`).

On success, the tool SHALL return the repository ID, the requested file path, and the file's full text content. Missing or empty arguments SHALL be rejected with a structured tool error naming the missing argument. When the repository is not registered, or the path does not resolve to an existing file inside the repository root, the tool SHALL return a structured "not found" tool error and SHALL NOT leak filesystem paths outside the repository root.

#### Scenario: Reading an existing file through MCP

- **WHEN** the tool is called with `repo_id: "auth-service"` and `path: "src/auth/service.py"`, and that file exists in the repository
- **THEN** the tool returns the repository ID, the file path, and the file's full text content

#### Scenario: Missing required argument rejected

- **WHEN** the tool is called without `repo_id` or without `path`
- **THEN** the tool returns a structured error naming the missing argument
- **AND** no file is read

#### Scenario: Unknown repository rejected

- **WHEN** the tool is called with a `repo_id` that is not registered
- **THEN** the tool returns a structured "not found" error
- **AND** no file content is returned

#### Scenario: Nonexistent file rejected

- **WHEN** the tool is called for a registered repository with a `path` that does not exist as a file in that repository
- **THEN** the tool returns a structured "not found" error
- **AND** no file content is returned

#### Scenario: Path escape rejected

- **WHEN** the tool is called with a `path` that escapes the repository root (e.g. `'../../etc/passwd'`) or is an absolute filesystem path
- **THEN** the tool returns a structured "not found" error
- **AND** no file content is returned
- **AND** no filesystem path outside the repository root is leaked

### Requirement: Token-efficient search_codebases output and session-aware retrieval

`search_codebases` SHALL serialize retrieved results token-efficiently and support optional session-aware diversification, context folding, and budgeting:
- `SearchResult.to_dict(include_enriched: bool = False)` SHALL omit `chunk["enriched_content"]` by default (keeping `raw_content` and all other chunk and result fields intact), while `CodeChunk.to_dict()` SHALL retain `enriched_content` for direct callers.
- `MCPServer.handle_request` SHALL serialize `tools/call` text payloads compactly using `json.dumps(..., separators=(",", ":"))` instead of multi-line `indent=2` formatting.
- `search_codebases` SHALL accept optional arguments:
  - `token_budget` (`integer`, optional): approximate token budget (`~4 chars/token`) that folds contiguous/overlapping chunks from the same `(repo_id, file_path)` and truncates/trims returned payloads to fit within budget.
  - `session_id` (`string`, optional): identifier for a bounded in-memory session state store (LRU max 128 sessions, 30-minute idle TTL) that tracks previously delivered `(chunk_id, content_hash)` pairs, emits compact already-seen stub entries (`already_seen_in_session: true` with location/symbol metadata and without duplicating `raw_content`) for unchanged repeat hits, and backfills remaining slots from deeper unseen candidates.
  - `diversify` (`boolean`, optional, default `false`): when `true`, selects final results via Maximal Marginal Relevance (`lambda_param = 0.75`) over unpacked float16 body vectors (falling back safely to relevance order when vectors are unavailable).
- When `token_budget`, `session_id`, and `diversify` are omitted/`false`, ranking order and result membership SHALL preserve baseline hybrid retrieval semantics while benefiting from default `enriched_content` omission and compact JSON serialization.

#### Scenario: Default search omits enriched_content and emits compact JSON

- **WHEN** `search_codebases` is called with only `query` and `repos`
- **THEN** each returned result's `chunk` dictionary omits `enriched_content` while retaining `raw_content` and all standard fields, and the MCP response text is serialized compactly without indentation whitespace

#### Scenario: Optional diversify=true selects non-redundant candidates via MMR

- **WHEN** `search_codebases` is called with `diversify: true` across a pool containing near-duplicate body vectors alongside relevant distinct chunks
- **THEN** MMR selection (`lambda=0.75`) balances relevance and vector diversity to surface distinct files/implementations in the top results

#### Scenario: Active session_id emits compact stubs for unchanged repeats and backfills unseen chunks

- **WHEN** `search_codebases` is called twice with the same `session_id` and overlapping candidate results where chunk content is unchanged
- **THEN** the second response represents previously delivered chunks as compact stub items (`already_seen_in_session: true` without full `raw_content`) and backfills remaining slots with unseen candidate chunks

#### Scenario: Optional token_budget folds contiguous chunks and caps output size

- **WHEN** `search_codebases` is called with `token_budget`
- **THEN** contiguous chunks from the same file are folded into merged line spans and the serialized result set fits within the requested token budget

### Requirement: trace_cross_repo_impact Tool

The MCP server SHALL expose a `trace_cross_repo_impact` tool that traces upstream, downstream, and cross-repository contract impact across code calls, HTTP/OpenAPI endpoints, async events, environment configuration, and SQL/ORM table lineage.

Arguments:
- `symbol_or_endpoint` (`string`, **required**): symbol name, qualified `Class.method`, HTTP route (e.g. `POST /api/v1/orders/{id}`), event topic, env key, or SQL table name to trace.
- `depth` (`integer`, *optional*, default `2`): maximum traversal hop depth, clamped to `[1, 4]`.

Missing or empty `symbol_or_endpoint` SHALL return a structured tool error (`isError: true`) naming the missing argument.

#### Scenario: Tracing cross-repo impact via MCP

- **WHEN** `trace_cross_repo_impact` is called with `symbol_or_endpoint: "/api/v1/auth/login"` and `depth: 2`
- **THEN** the tool returns a structured JSON impact graph listing affected repositories, files, symbols, and contract edges within the bounded hop depth without activating the embedding model

#### Scenario: Missing symbol_or_endpoint is rejected with structured tool error

- **WHEN** `trace_cross_repo_impact` is called without `symbol_or_endpoint` or with whitespace only
- **THEN** the tool returns `isError: true` naming `symbol_or_endpoint`

### Requirement: get_repo_map Tool

The MCP server SHALL expose a `get_repo_map` tool that generates a query-seeded Personalized PageRank architectural repository map over the indexed symbol graph.

Arguments:
- `query` (`string`, *optional*): search query or symbol/topic focus used to seed Personalized PageRank weights.
- `repos` (`array` of `string`, *optional*): repository IDs or names to scope the repository map.
- `token_budget` (`integer`, *optional*, default `2000`): maximum approximate token budget for the rendered repository map.

#### Scenario: Generating a query-seeded repository map via MCP

- **WHEN** `get_repo_map` is called with `query: "authentication jwt"`, `repos: ["auth-service"]`, and `token_budget: 1200`
- **THEN** the tool returns a structured response containing `repo_map`, scoped `repos`, symbol statistics, and estimated tokens within the budget without activating the embedding model

### Requirement: Optional rerank control and co-change enrichment on retrieval and symbol inspection

The MCP server SHALL expose opt-in cross-encoder reranking on `search_codebases` and additive git co-change enrichment on retrieval and symbol-inspection payloads while preserving default payload compactness and selective embedding-session activation:

- `search_codebases` SHALL advertise an optional boolean `rerank` argument in its tool schema and forward `rerank` to the search service only when explicitly provided (`true` or `false`), leaving default retrieval behavior unchanged when omitted.
- Serialized `search_codebases` results SHALL omit `co_changed_files` when a chunk's file has no persisted co-change neighbors and SHALL include `co_changed_files` when persisted intra-repo or cross-repo co-change neighbors exist.
- `get_symbol_definition` and `get_call_hierarchy` SHALL include `co_changed_files` derived from the resolved symbol definitions' files without activating the embedding model residency session.
- REST `POST /api/v1/search` SHALL likewise accept optional boolean `rerank` and return the same conditional `co_changed_files` enrichment on serialized search results, while `GET /api/v1/symbols/<name>` SHALL include `co_changed_files` via the shared symbol inspection response.

#### Scenario: search_codebases advertises and forwards optional rerank parameter

- **WHEN** a client calls `tools/list` and then invokes `search_codebases` with `rerank: true` or `rerank: false`
- **THEN** `tools/list` includes optional boolean `rerank` in `search_codebases.inputSchema.properties` and the tool forwards the explicit `rerank` flag to the retrieval service

#### Scenario: search_codebases omits empty co_changed_files and includes populated co_changed_files

- **WHEN** `search_codebases` returns a chunk from a file without co-change history and a chunk from a file with persisted co-change neighbors
- **THEN** the first result's serialized object omits `co_changed_files` and the second result's serialized object includes `co_changed_files`

#### Scenario: Symbol inspection tools return co_changed_files without activating embeddings

- **WHEN** a client invokes `get_symbol_definition` or `get_call_hierarchy` for a symbol defined in a file with persisted co-change history
- **THEN** the response includes `co_changed_files` listing top co-changed files and the embedding session is not activated
