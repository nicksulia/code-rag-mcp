# Spec Delta: mcp-server

## ADDED Requirements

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
