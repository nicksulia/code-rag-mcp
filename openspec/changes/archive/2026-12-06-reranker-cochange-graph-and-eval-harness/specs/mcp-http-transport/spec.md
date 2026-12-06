# Spec Delta: mcp-http-transport

## MODIFIED Requirements

### Requirement: stdio transport unchanged

The existing stdio transport SHALL retain its line-delimited JSON-RPC framing, methods, stderr-only diagnostic logging, and behavior of unrelated tools. Protocol-version negotiation SHALL continue to follow the protocol-version-negotiation requirement.

Repository synchronization and updates SHALL retain the corrected shared repository-operation success/failure contract introduced by the prerequisite sync-reliability change. The `sync_repository` tool SHALL retain optional boolean `local_only`, defaulting to false. The `update_repository` tool SHALL add optional nullable `ssh_key_id`, with omission preserving the assignment and null explicitly clearing it, and repository-list payloads SHALL add nullable `ssh_key_id` without private-key paths or material.

Both transports SHALL use consistent assignment, identity selection, and safe operation-result semantics, subject to the HTTP-specific credential boundary. Successful existing sync/update calls without new options SHALL retain their existing fields; unrelated tool results SHALL not change. These additions SHALL not change JSON-RPC framing, protocol negotiation, configured bearer authentication, or private-file not-found protections.

Additionally, both HTTP and stdio transports SHALL advertise the additive `trace_cross_repo_impact` and `get_repo_map` tools in `tools/list`, accept optional `token_budget`, `session_id`, `diversify`, and `rerank` parameters on `search_codebases`, omit duplicated `enriched_content` from default serialized `SearchResult` chunks (`include_enriched=False`), omit empty `co_changed_files` while surfacing populated `co_changed_files` on search results and symbol inspection responses, and emit compact JSON payloads (`separators=(",", ":")`) identically across both transports while keeping parsed JSON-RPC response objects and line-delimited stdio framing intact.

#### Scenario: stdio initialize still works

- **WHEN** a client sends `initialize` requesting `2024-11-05`, followed by `tools/list`
- **THEN** the responses retain their existing framing and shape
- **AND** the tool catalog retains `local_only` and advertises the additive nullable update assignment

#### Scenario: Corrected sync errors match both transports

- **WHEN** equivalent permitted sync calls fail a required Git operation over stdio and loopback HTTP
- **THEN** both return `isError: true` with equivalent safe operation information
- **AND** neither silently retries cached content or a different SSH identity

#### Scenario: Existing successful tool calls remain compatible

- **WHEN** a client makes a previously supported successful sync/update call without new options or invokes an unrelated tool
- **THEN** existing successful fields and unrelated-tool payloads retain their semantics

#### Scenario: Assignment metadata contains no private path

- **WHEN** either transport lists repositories
- **THEN** it includes only additive nullable key IDs for associations
- **AND** it does not return profile private paths, private-key contents, or passphrases

#### Scenario: Additive tools and compact search responses match across HTTP and stdio

- **WHEN** clients invoke `tools/list`, `trace_cross_repo_impact`, `get_repo_map`, or `search_codebases` (with or without `token_budget`, `session_id`, `diversify`, and `rerank`) over both stdio and POST `/mcp`
- **THEN** both transports return identical parsed JSON-RPC results and `SearchResult` payloads omit `enriched_content` by default

#### Scenario: Compact JSON wire serialization preserves line-delimited stdio framing

- **WHEN** tool results and JSON-RPC responses are emitted over stdio and POST `/mcp`
- **THEN** serialized JSON strings omit indentation whitespace (`separators=(",", ":")`) while stdio continues to emit one valid JSON-RPC object per newline

#### Scenario: Optional rerank parameter and co-change enrichment match across HTTP and stdio

- **WHEN** clients invoke `search_codebases` with explicit `rerank` (true or false) or invoke `get_symbol_definition` over both stdio and POST `/mcp`
- **THEN** both transports return identical parsed JSON-RPC results including `co_changed_files` when populated and omitting `co_changed_files` on search results when empty
