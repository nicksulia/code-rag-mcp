# Specification: Model Context Protocol (MCP) Server

## Status: ACTIVE
## Domain: AI Tooling Integration
## Version: 2.5.0

> For detailed normative requirements and test scenarios, see [mcp-server/spec.md](mcp-server/spec.md) and [mcp-http-transport/spec.md](mcp-http-transport/spec.md).

---

## 1. Overview
The MCP Server implements the JSON-RPC 2.0 Model Context Protocol specification over `stdio` (`python3 main.py mcp`, always strictly non-interactive) and Streamable HTTP (`POST /mcp` on the running HTTP server, default `http://127.0.0.1:8001/mcp`), enabling AI coding assistants (Claude Code, Cursor, Windsurf, GitHub Copilot, Antigravity, etc.) to interact with multi-repository code intelligence, hybrid semantic/lexical search, symbol and contract graph navigation, architectural repository maps, targeted file reads, and repository synchronization as native agent tools.

---

## 2. Complete MCP Tool Specifications (12 Tools)

### 2.1 `search_codebases`
- **Description**: Perform hybrid multi-vector semantic and BM25F keyword search across indexed codebases with query-intent weighting, graph centrality boost, caller-callee relationship enrichment, optional Git co-change context, and optional Stage-3 cross-encoder reranking.
- **Arguments**:
  - `query` (`string`, **required**): The search query, code concept, identifier, symbol name, or architectural keyword (e.g. `'authenticate user'` or `'verify_token'`).
  - `repos` (`string[]`, *optional*, default: `null` / all repos): Array of repository IDs or repository names to filter search results (e.g. `["auth-service"]`).
  - `groups` (`string[]`, *optional*, default: `null`): Group names whose members join the primary repository set.
  - `expand` (`string`, *optional*, default: `"none"`): One of `none`, `upstream`, `downstream`, `both` — expands the search scope along declared dependency edges.
  - `expand_depth` (`integer`, *optional*, default: `1`): Maximum traversal depth when expanding.
  - `limit` (`integer`, *optional*, default: `8`): Maximum number of ranked code chunks to return (must be a positive integer).
  - `token_budget` (`integer`, *optional*): Approximate token budget (`~4 chars/token`) that folds contiguous/overlapping chunks from the same file and trims payloads to fit.
  - `session_id` (`string`, *optional*): Session identifier for bounded LRU session deduplication (emits compact `already_seen_in_session` stubs for unchanged repeats and backfills unseen candidates).
  - `diversify` (`boolean`, *optional*, default: `false`): Enable Maximal Marginal Relevance (`lambda=0.75`) over body vectors to reduce redundant results.
  - `rerank` (`boolean`, *optional*): Explicitly enable (`true`) or disable (`false`) Stage-3 local cross-encoder reranking; omitting uses server `RERANKER_ENABLED` default.
- **Example Input**:
  ```json
  {
    "query": "authenticate user session",
    "repos": ["auth-service"],
    "limit": 5
  }
  ```

---

### 2.2 `get_symbol_definition`
- **Description**: Locate where a symbol (function, class, interface, method) is defined, its enclosing source file, line range, docstring, implementation code, and `co_changed_files`.
- **Arguments**:
  - `symbol_name` (`string`, **required**): Exact, qualified (`Class.method`), or partial identifier of the symbol to locate (e.g. `'AuthService.verify_token'`).
  - `repo_id` (`string`, *optional*, default: `null` / all repos): Specific repository ID to narrow symbol search.
- **Example Input**:
  ```json
  {
    "symbol_name": "AuthService.verify_token",
    "repo_id": "auth-service"
  }
  ```

---

### 2.3 `get_call_hierarchy`
- **Description**: Retrieve incoming callers, outgoing callees, and `co_changed_files` for a function or method across repositories via the code graph.
- **Arguments**:
  - `symbol_name` (`string`, **required**): The target function or method name to trace callers and callees for.
  - `repo_id` (`string`, *optional*, default: `null`): Optional repository ID to constrain search.
- **Example Input**:
  ```json
  {
    "symbol_name": "verify_token"
  }
  ```

---

### 2.4 `get_cross_repo_api_links`
- **Description**: Discover cross-repository contract linkages across HTTP/OpenAPI endpoints, async event topics, environment configuration wiring, and SQL/ORM table lineage.
- **Arguments**: None (`{}`)
- **Example Input**: `{}`

---

### 2.5 `trace_cross_repo_impact`
- **Description**: Trace upstream and downstream cross-repository impact across code calls, HTTP/OpenAPI endpoints, async events, environment configuration wiring, and SQL/ORM tables.
- **Arguments**:
  - `symbol_or_endpoint` (`string`, **required**): Symbol name, qualified `Class.method`, HTTP route (e.g. `POST /api/v1/orders/{id}`), event topic, env key, or SQL table name.
  - `depth` (`integer`, *optional*, default: `2`): Maximum traversal hop depth, clamped to `[1, 4]`.
- **Example Input**:
  ```json
  {
    "symbol_or_endpoint": "/api/v1/auth/login",
    "depth": 2
  }
  ```

---

### 2.6 `get_repo_map`
- **Description**: Generate a query-seeded Personalized PageRank architectural repository map over the indexed symbol graph within a token budget (without activating the embedding model).
- **Arguments**:
  - `query` (`string`, *optional*): Search query or symbol/topic focus used to seed Personalized PageRank weights.
  - `repos` (`string[]`, *optional*): Repository IDs or names to scope the repository map.
  - `token_budget` (`integer`, *optional*, default: `2000`): Maximum approximate token budget for the rendered repository map.
- **Example Input**:
  ```json
  {
    "query": "authentication jwt",
    "repos": ["auth-service"],
    "token_budget": 1200
  }
  ```

---

### 2.7 `list_repositories`
- **Description**: List all registered and indexed code repositories with their file, chunk, and symbol counts, active Git branch, sync status, and nullable `ssh_key_id` (without exposing profile paths or key material).
- **Arguments**: None (`{}`)
- **Example Input**: `{}`

---

### 2.8 `update_repository`
- **Description**: Update a repository's active Git branch, remote URL/path, display name, or `ssh_key_id`, and optionally re-sync.
- **Arguments**:
  - `repo_id` (`string`, **required**): The unique repository ID to update (e.g. `'auth-service'`).
  - `branch` (`string`, *optional*): Target Git branch to check out and track (e.g. `'main'`, `'develop'`).
  - `url` (`string`, *optional*): New Git remote clone URL or local directory filesystem path.
  - `name` (`string`, *optional*): New human-readable display name for the repository.
  - `auto_sync` (`boolean`, *optional*, default: `true`): Whether to immediately check out the branch, pull, and re-index modified files.
  - `ssh_key_id` (`string | null`, *optional*): Assign an SSH key profile ID, or pass `null` to clear assignment; omitting preserves the current assignment.
- **Example Input**:
  ```json
  {
    "repo_id": "auth-service",
    "branch": "main",
    "auto_sync": true
  }
  ```

---

### 2.9 `sync_repository`
- **Description**: Trigger synchronization and incremental indexing for a specific repository.
- **Arguments**:
  - `repo_id` (`string`, **required**): The unique repository ID to synchronize.
  - `force` (`boolean`, *optional*, default: `false`): Force full re-indexing of all files ignoring cache.
  - `local_only` (`boolean`, *optional*, default: `false`): Re-index the local working tree without running remote Git fetch/pull.
- **Example Input**:
  ```json
  {
    "repo_id": "auth-service",
    "force": false
  }
  ```

---

### 2.10 `manage_repository_relations`
- **Description**: Declare or remove repository groups and dependency edges (the `group`/`depends_on` relation model), used to scope subsequent searches.
- **Arguments**:
  - `action` (`string`, **required**): One of `create_group`, `delete_group`, `add_to_group`, `remove_from_group`, `add_dependency`, `remove_dependency`.
  - `group` (`string`, *optional*): The group name, required for group actions.
  - `repos` (`string[]`, *optional*): Repository identifiers or names to add to or remove from a group.
  - `repo` (`string`, *optional*): The dependent repository, required for dependency actions.
  - `depends_on` (`string`, *optional*): The depended-upon repository, required for dependency actions.
- **Example Input**:
  ```json
  {
    "action": "add_dependency",
    "repo": "web-client",
    "depends_on": "auth-service"
  }
  ```

---

### 2.11 `get_repository_relations`
- **Description**: Report the repository relation graph (groups and dependency edges) so an agent can decide how to scope a subsequent search.
- **Arguments**:
  - `repo` (`string`, *optional*, default: `null` / whole graph): A repository identifier or name. When supplied, returns that repository's group memberships, direct dependencies, and direct dependents. When omitted, returns all groups with their members and all dependency edges.
- **Example Input**:
  ```json
  {
    "repo": "web-client"
  }
  ```

---

### 2.12 `read_file`
- **Description**: Return the full text content of a single file from a registered repository, equivalent to `GET /api/v1/file`. Missing or empty arguments return a structured error naming the missing argument. An unregistered repository, nonexistent file, protected private-key file, or path escaping the repository root returns a structured "not found" error without leaking filesystem paths.
- **Arguments**:
  - `repo_id` (`string`, **required**): The unique repository ID containing the file (e.g. `'auth-service'`).
  - `path` (`string`, **required**): The file path relative to the repository root (e.g. `'src/auth/service.py'`).
- **Example Input**:
  ```json
  {
    "repo_id": "auth-service",
    "path": "src/auth/service.py"
  }
  ```

---

## 3. Protocol Guarantees
- **JSON-RPC 2.0 Compliance**: All methods return a `jsonrpc: "2.0"` envelope with compact JSON serialization (`separators=(",", ":")`) for tool results.
- **Selective Embedding Activation**: Only `search_codebases`, `sync_repository`, and `update_repository(auto_sync=true)` enter `embedding_session`; all metadata, graph, repo-map, and file-read tools run without loading the embedding model.
- **Safe Nullability & Error Formatting**: Null, omitted, or empty dictionaries for `arguments` are gracefully accepted; failures return standard JSON-RPC error objects or `isError: true` tool results.
- **Stderr Logging**: All diagnostic logging writes to `stderr` so `stdout` remains pure JSON-RPC for stdio MCP clients.
