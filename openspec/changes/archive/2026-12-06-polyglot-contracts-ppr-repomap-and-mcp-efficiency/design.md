# Design

## Context

This change spans symbol extraction, graph storage, dense indexing context enrichment, retrieval packaging/session state, MCP/REST endpoints, and CLI/daemon coordination. See [proposal.md](./proposal.md) for motivation and the delta specs under `specs/` for normative behavioral contracts.

Key constraints discovered in the existing codebase:
1. `tests/test_advanced_indexing.py` (`test_vector_store_signature_and_body_path_metadata`) directly constructs a `CodeChunk` where `enriched_content == raw_content` and asserts `VectorStore._extract_body_text` sends `"repo: <repo_id> | file: <file_path>\n" + chunk.raw_content`.
2. `tests/test_structural_chunker_and_extractors.py` asserts `// [Context] Repository: ...` in `CodeChunk.enriched_content` and asserts that plain JSON/Markdown/TOML/Text files emit zero symbols/edges.
3. `tests/test_embedding_lifecycle.py` (`TestInstanceLock`) asserts both that a second `InstanceLock(data_dir).acquire()` raises `InstanceLockError` and that `.rag-instance.lock` remains on disk after `release()`.
4. `tests/test_mcp_server.py` and `tests/test_mcp_http_transport.py` assert that validation failures never enter `embedding_session` and that parsed stdio and HTTP `/mcp` responses match.
5. `web/app.js` renders `c.raw_content` (never `c.enriched_content`) for search results, and `src/cli/main.py` already calls `service.repo_manager.get_group(args.name)` even though `RepoManager.get_group` does not yet exist.

## Goals / Non-Goals

**Goals:**
- Upgrade cross-repository contract discovery from literal substring matching to normalized HTTP/OpenAPI routes, framework router prefixes, async events, env wiring, and DB table lineage, with bounded cycle-safe impact tracing.
- Improve dense body retrieval quality deterministically via zero-LLM contextual breadcrumbs without altering `CodeChunk` or `chunks_meta` SQLite schemas.
- Add query-seeded Personalized PageRank repository maps (`get_repo_map`), token-budgeted chunk folding, and opt-in session-aware MMR diversification/dedup without altering baseline `search()` output when optional flags are omitted.
- Cut MCP token overhead via compact JSON (`separators=(",", ":")`) and default `SearchResult.to_dict(include_enriched=False)`, restrict `embedding_session` to embedding-dependent MCP tools, and let CLI commands delegate to a live `serve` daemon transparently.

**Non-Goals:**
- Introducing LLM calls during indexing, context prefix generation, or repository map generation.
- Changing `CodeChunk.to_dict()` or migrating the 13-column `chunks_meta` table schema.
- Supporting CLI delegation over non-loopback network hosts or replacing `InstanceLock` single-writer semantics for `serve` / `mcp` / mutating catalog commands (`add`, `update`, `group`, `relation`).

## Decisions

### 1. Polyglot Contract Linker (`src/parser/symbol_extractor.py`, `src/indexer/graph_store.py`)

- **Canonical Route Normalization (`normalize_route_template`)**:
  - Normalize paths by stripping query strings (`?...`) and fragments (`#...`), removing scheme/authority if a full URL is given, collapsing duplicate slashes, stripping trailing `/` (except root `/`), and replacing path parameter tokens (`:param`, `{param}`, `{param:type}`, `<param>`, `<type:param>`, `${expr}`) with `{param}`.
  - Provide a helper to split optional HTTP method prefixes (`GET /path` vs `/path`) so verb-aware matching prefers exact method+path matches while falling back cleanly when a client call omits the verb or an OpenAPI/framework route differs only by parameter syntax.
- **Framework Router Prefix & NestJS Composition**:
  - In Python `_extract_api_signatures`: track `var = APIRouter(prefix="...")` assignments and join `prefix` with decorator subpaths on `@var.get("/...")` (etc.) using normalized slash joining.
  - In TypeScript/JavaScript `_extract_api_signatures`: track `@Controller('...')` / `@Controller({ path: '...' })` prefixes on enclosing classes and compose them with `@Get(...)`, `@Post(...)`, `@Put(...)`, `@Delete(...)`, `@Patch(...)` decorators into `api_endpoint` symbols.
- **OpenAPI, Async Events, Env Config & DB Table Lineage**:
  - **OpenAPI**: Parse YAML `openapi:` / `swagger:` documents containing `paths:` and JSON documents (ONLY when valid JSON parses as a dict containing `"openapi"` or `"swagger"` plus `"paths"`, preserving zero-symbol behavior for regular `.json` files in `test_structural_chunker_and_extractors.py`) to emit `api_endpoint` symbols.
  - **Async Events**: Detect producer calls (`producer.send`, `produce`, `basic_publish`, `redis.publish`, `emit`, `send_message`, `sns.publish`, `send_task`, `queue.add`) and consumer decorators/handlers (`@kafka_consumer`, `@consumer`, `subscribe`, `consume`, `@OnEvent`, `@EventPattern`, `@MessagePattern`, `@RabbitSubscribe`, `@celery_app.task`, `basic_consume`) to emit `event_contract` symbols and `PUBLISHES_EVENT` / `CONSUMES_EVENT` edges using `line_scopes` for `source_symbol`.
  - **Environment Wiring**: Extract `env:`/`envFrom:`/`environment:` variable names in K8s/Helm/Compose YAML as `env_config` symbols (additive alongside existing `k8s_resource` symbols and `YAML_REF` edges), and extract `os.environ[...]`, `os.getenv(...)`, `process.env.*`, `os.Getenv(...)`, `std::env::var(...)`, `System.getenv(...)` in source files as `READS_ENV` edges.
  - **DB Table Lineage**: Extract SQL DML/query table references (`SELECT ... FROM`, `INSERT INTO`, `UPDATE`, `DELETE FROM`, `JOIN`) and ORM model table bindings (`__tablename__`, `@Entity('...')`, `prisma.<table>`) as `QUERIES_TABLE` edges (after stripping comments where appropriate).
- **Upgraded `GraphStore.get_cross_repo_api_links()` & `trace_cross_repo_impact()`**:
  - Replace the brittle SQL `LIKE` clause in `get_cross_repo_api_links()` with Python-side normalized route matching over `CROSS_REPO_API` edges and `api_endpoint` symbols (`source_repo != server_repo`), plus matching cross-repo contracts for `PUBLISHES_EVENT` -> `CONSUMES_EVENT` (`contract_type="async_event"`), `READS_ENV` -> `env_config` (`contract_type="env_config"`), and `QUERIES_TABLE` -> `sql_table` (`contract_type="db_table"`).
  - Every returned dict preserves all 8 legacy keys (`client_repo`, `client_file`, `client_symbol`, `api_route`, `client_line`, `server_repo`, `server_file`, `server_line`) and adds `contract_type` (`"http_api"` for HTTP/OpenAPI) and `confidence`.
  - `trace_cross_repo_impact(symbol_or_endpoint, depth=2)` clamps `depth = max(1, min(4, int(depth)))` and runs cycle-safe BFS across incoming/outgoing graph edges (`CALLS`, `CROSS_REPO_API`, `PUBLISHES_EVENT`, `CONSUMES_EVENT`, `READS_ENV`, `QUERIES_TABLE`, `SQL_FK`, `YAML_REF`, `TF_REF`) and cross-repo contract matches, returning `{root, depth, matched_seeds, affected_repos, nodes, edges, cross_repo_links}`.

*Alternative considered*: Adding new SQLite tables for contracts. Rejected because storing typed `Symbol.kind` and `CallEdge.edge_type` in existing `symbols` and `call_edges` tables requires zero DB migration and immediately participates in `get_symbol_definition`, `get_callers`, `get_callees`, and centrality recomputation.

### 2. Deterministic Contextual Prefix, PPR RepoMap & Context Packager (`src/retriever/context_packager.py`)

- **`build_contextual_prefix()`**:
  - Generates a deterministic breadcrumb prefix combining `repo_id`, `file_path`, `language`, enclosing `parent_symbol -> symbol_name`, top `imports`, and 1-hop file/graph neighbor symbol names derived from the already-extracted `(syms, edges)` in `_sync_repository_impl`.
  - `_sync_repository_impl` updates each chunk's `enriched_content = f"{prefix}\n{chunk.raw_content}"` before `add_chunks()`, while leaving `LangChainCodeChunker.chunk_file()` output format intact for chunker unit tests.
  - `VectorStore._extract_body_text(chunk)` preserves exact baseline `"repo: {chunk.repo_id} | file: {chunk.file_path}\n{chunk.raw_content}"` whenever `enriched_content == raw_content` (keeping `test_vector_store_signature_and_body_path_metadata` exact), and injects the prefix lines before `raw_content` when `enriched_content` carries a prefix ending in `raw_content`. Consequently both initial indexing and `reembed_repo()` embed the contextual prefix with zero schema change to `chunks_meta`.
- **`compute_ppr_repo_map(...)`**:
  - Pure-Python Personalized PageRank (`alpha=0.85`, 20 iterations, dangling mass redistributed via personalization vector `p`) over `graph_store` symbols and edges, scoped optionally by `repo_ids`.
  - Query terms are tokenized using camelCase/snake_case splitting to weight matching symbol names, signatures, and file path segments; when `query` is omitted or matches no symbols, falls back to degree-weighted/uniform architectural priors.
  - Groups ranked symbols by `repo_id` and `file_path`, renders a compact structural map truncated cleanly within `token_budget` (`~4 chars/token`), and executes purely against `graph.db` without touching `embedding_session`.
- **`fold_and_budget_results(results, token_budget=None)`**:
  - Merges contiguous or overlapping `SearchResult` chunks in the same `(repo_id, file_path)` (`next.start_line <= prev.end_line + 3`) without duplicating overlapping lines, then trims/truncates results within `token_budget` (`~4 chars/token`) when `token_budget` is a positive integer.

### 3. Session-Aware MMR Diversification & Context Dedup (`src/retriever/session_state.py`)

- **`RetrievalSessionStore`**:
  - Thread-safe (`RLock`) `OrderedDict` capped at `max_sessions=128` with `ttl_seconds=1800` (30 minutes).
  - Maps `session_id` -> `{chunk_id: sha256_prefix(raw_content)}` so re-indexed/modified chunks invalidate their seen status automatically.
- **`mmr_select(..., lambda_param=0.75)`**:
  - Iteratively picks `argmax [lambda_param * norm_score(c) - (1 - lambda_param) * max_selected cos(vec_c, vec_s)]` using `VectorStore.get_body_vectors`, gracefully treating missing vectors as zero inter-chunk redundancy so mock/empty vector stores never fail.
- **`MultiRepoRAGService.search(..., session_id=None, diversify=False, token_budget=None)`**:
  - When all three parameters are omitted/`False`, delegates straight to `self.retriever.search(..., top_k=top_k_int)` with no extra vector reads or state mutations.
  - When `diversify=True` or `session_id` is set, retrieves a deeper candidate pool (`min(max(top_k * 3, top_k + 12), 48)`), applies `mmr_select` if `diversify=True`, emits compact stub `SearchResult(already_seen_in_session=True)` entries for unchanged previously delivered chunks while backfilling remaining slots from unseen candidates, records newly served unseen chunks, and applies `fold_and_budget_results` when `token_budget` is specified.

### 4. MCP Token Efficiency & Selective `embedding_session` (`src/models/schema.py`, `src/mcp/server.py`, `src/server/api.py`)

- **`SearchResult.to_dict(include_enriched: bool = False)`**:
  - Calls `self.chunk.to_dict()` and pops `"enriched_content"` unless `include_enriched=True`; when `already_seen_in_session=True`, returns a compact stub containing `{already_seen_in_session, score, repo_relation, chunk: {chunk_id, repo_id, file_path, start_line, end_line, symbol_name}}`.
  - `CodeChunk.to_dict()` remains untouched.
- **Compact JSON Serialization**:
  - `MCPServer.handle_request` serializes tool result and error JSON strings using `json.dumps(..., separators=(",", ":"))`, `MCPServer.run_stdio` writes `json.dumps(resp, separators=(",", ":")) + "\n"`, and `_send_mcp_json` in `src/server/api.py` uses `json.dumps(data, separators=(",", ":")).encode("utf-8")` so both transports maintain exact JSON parity and line-delimited stdio framing.
- **Selective `embedding_session`**:
  - `MCPServer.execute_tool` runs post-validation checks first (preserving `session.assert_not_called()` on invalid `sync_repository` / `update_repository` arguments) and enters `self.service.embedding_session(f"mcp:{tool_name}")` ONLY for `search_codebases`, `sync_repository`, and `update_repository` when `bool(args.get("auto_sync", True))` is `True`.
- **New MCP Tools & REST Routes**:
  - Add `trace_cross_repo_impact` and `get_repo_map` to `TOOLS_SPEC` and `_execute_tool_impl`, plus `token_budget`, `session_id`, and `diversify` optional properties on `search_codebases`.
  - Expose `GET /api/v1/graph/impact` and `GET /api/v1/repo-map` in `src/server/api.py`, and forward optional `session_id`, `diversify`, `token_budget` in `POST /api/v1/search` without altering baseline response keys when omitted.

### 5. CLI-to-Daemon HTTP Proxy & `RepoManager.get_group` (`src/instance_lock.py`, `src/server/api.py`, `src/cli/main.py`, `src/ingestion/repo_manager.py`)

- **Inode-Preserving `.rag-instance.lock` Update**:
  - POSIX `fcntl.flock` locks the underlying inode/open file description, NOT the filesystem path. Using `os.replace()` on `.rag-instance.lock` while holding the lock would assign a new inode and allow a competing `InstanceLock` to acquire `flock` on the replacement file, violating `TestInstanceLock`.
  - Therefore, `InstanceLock.set_http_endpoint(host, port)` updates the already-open, `flock`-locked `self._fh` in place under a threading lock (`seek(0)`, write compact JSON containing `pid`, `started_at`, `data_dir`, plus optional `http_host`/`http_port` when non-None, `truncate()`, `flush()`, `os.fsync(...)`).
  - `start_server()` calls `set_http_endpoint(bound_host, bound_port)` right after bind/activate and clears it (`set_http_endpoint(None, None)`) in `finally:` before `service.shutdown()`. `InstanceLock.release()` also strips `http_host`/`http_port` before unlocking while leaving `.rag-instance.lock` on disk (preserving `test_stale_lock_file_from_dead_process_is_reclaimed`).
- **Transparent CLI Proxy on `InstanceLockError`**:
  - When `MultiRepoRAGService(...)` in `src/cli/main.py` raises `InstanceLockError` for `command in {"search", "list", "sync", "unload"}`, the CLI resolves `resolve_data_dir(args.data_dir)` to read `.rag-instance.lock`, checks `http_host` is loopback (`listener_is_loopback`) and `http_port` is an integer `1..65535`, probes `GET /api/v1/models/status` (short timeout, HTTP 200), and delegates the operation via `urllib.request` to `/api/v1/search`, `/api/v1/repos`, `/api/v1/repos/{id}/sync`, or `/api/v1/models/unload`, rendering identical CLI output and exit codes.
  - Non-proxied commands (`serve`, `mcp`, `add`, `update`, `group`, `relation`) and any unreachable/non-loopback endpoint continue to exit `1` with the `InstanceLockError` message.
- **`RepoManager.get_group(self, name: str)`**:
  - Implements `get_group(name: str) -> Optional[RepoGroup]` in `src/ingestion/repo_manager.py` querying `repo_groups` and `repo_group_members`, fixing the existing `AttributeError` in `cmd_group` (`remove` action).

## Risks / Trade-offs

- **[Risk] Replacing `.rag-instance.lock` path breaks POSIX `flock` mutual exclusion** → **Mitigation**: Mutate the open locked `self._fh` descriptor in-place (`seek(0)` + write + `truncate()` + `flush()`) rather than `os.replace()`.
- **[Risk] Regex-based event/SQL/env extractors generating false edges in docs or non-code JSON** → **Mitigation**: Preserve `_NON_CODE_LANGUAGES` rejection for Markdown/TOML/Text and inspect `.json` files strictly when valid JSON declares OpenAPI (`openapi`/`swagger` + `paths`); strip comments/strings before scanning SQL/env/event call patterns.
- **[Risk] Default omission of `enriched_content` or compact JSON breaking callers expecting pretty-printed or enriched payloads** → **Mitigation**: Verified zero references to `enriched_content` in `web/app.js` and `SearchResult.to_dict()` tests; retained `include_enriched=True` opt-in on `SearchResult.to_dict()` and left `CodeChunk.to_dict()` unchanged; HTTP and stdio tests parse JSON via `json.loads`.
- **[Risk] Modifying `VectorStore._extract_body_text` breaking baseline metadata assertions** → **Mitigation**: Only append prefix lines when `enriched_content` carries a prefix distinct from `raw_content` and ending in `raw_content`, keeping exact string equality when `enriched_content == raw_content`.
