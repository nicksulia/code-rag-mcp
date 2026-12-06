# Spec Delta

## ADDED Requirements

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
