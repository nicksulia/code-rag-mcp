# Proposal

## Why

The symbol graph, dense indexing, MCP server, and CLI currently miss polyglot cross-repository contracts (router prefixes, OpenAPI specs, async event topics, environment config wiring, and database table lineage), lack query-seeded repository architectural overviews, emit redundant context and whitespace tokens in `search_codebases` MCP payloads, unnecessarily hold or activate the embedding model lifecycle for non-embedding MCP tools, and force standalone CLI commands to fail on `InstanceLockError` while `serve` is already running.

## What Changes

- **Polyglot Contract Linker & Cross-Repo Impact Tracing**: Extend `SymbolExtractor` and `GraphStore` with route template normalization (`normalize_route_template`), FastAPI `APIRouter(prefix=...)`, NestJS `@Controller(...)` and HTTP method decorators, OpenAPI `paths:` contracts, async event/queue contracts (`event_contract`, `PUBLISHES_EVENT`, `CONSUMES_EVENT`), GitOps/service env wiring (`env_config`, `READS_ENV`), and SQL/ORM table queries (`QUERIES_TABLE`); upgrade `GraphStore.get_cross_repo_api_links()` to resolve normalized route templates and multi-protocol contracts while preserving all 8 existing return keys; and add `trace_cross_repo_impact(symbol_or_endpoint, depth=2)` (clamped `1..4`) exposed via service, REST (`GET /api/v1/graph/impact`), and MCP (`trace_cross_repo_impact`).
- **Deterministic Contextual Breadcrumbs, PPR RepoMap & Token-Budget Packager**: Add `src/retriever/context_packager.py` with zero-LLM `build_contextual_prefix()` wired into `_sync_repository_impl` and dense body embeddings (preserving `CodeChunk` and `chunks_meta` schema compatibility), query-seeded Personalized PageRank repository maps (`compute_ppr_repo_map`, exposed via `GET /api/v1/repo-map` and MCP `get_repo_map`), and `fold_and_budget_results(results, token_budget=None)` for contiguous-chunk merging and character/token budget enforcement.
- **Session-Aware MMR Diversification & Context Deduplication**: Add `src/retriever/session_state.py` with bounded `RetrievalSessionStore` (LRU max 128, 30-min TTL) and `mmr_select(..., lambda_param=0.75)` over packed body vectors; extend `MultiRepoRAGService.search(..., session_id=None, diversify=False, token_budget=None)` while preserving identical baseline behavior when all three are omitted/False, and returning compact already-seen stubs with backfill when `session_id` is active.
- **MCP Token Efficiency & Selective Embedding Lifecycle**: Add `SearchResult.to_dict(include_enriched: bool = False)` (omitting duplicated `chunk["enriched_content"]` by default while keeping `CodeChunk.to_dict()` unchanged), serialize `MCPServer.handle_request` tool payloads and HTTP/stdio JSON-RPC envelopes compactly with `separators=(",", ":")`, and scope `MCPServer.execute_tool` `embedding_session` strictly to `search_codebases`, `sync_repository`, and `update_repository` when `auto_sync` is truthy.
- **Transparent CLI-to-Daemon HTTP Proxy & `RepoManager.get_group`**: Record bound loopback `http_host`/`http_port` in `.rag-instance.lock` via `InstanceLock.set_http_endpoint(host, port)` without breaking the `flock`-locked inode or `InstanceLockError` semantics, clear it on shutdown, delegate `search`/`list`/`sync`/`unload` CLI commands over loopback HTTP when a live daemon owns the lock, and implement the missing `RepoManager.get_group(name)` method called by `cmd_group`.

## Capabilities

### New Capabilities
- `embedding-model-lifecycle`: Defines selective embedding session activation for MCP tool execution (avoiding model residency activation for graph/file/metadata tools) and transparent CLI delegation to a live HTTP daemon when the data directory lock is held by `serve`.

### Modified Capabilities
- `symbol-graph-retrieval`: Adds polyglot cross-repository contract extraction and matching (normalized route templates, FastAPI/NestJS prefixes, OpenAPI, async events, env config wiring, and DB table query lineage), `trace_cross_repo_impact`, and query-seeded Personalized PageRank repository maps (`compute_ppr_repo_map`).
- `mcp-server`: Adds `trace_cross_repo_impact` and `get_repo_map` tools, optional `token_budget`, `session_id`, and `diversify` parameters on `search_codebases`, and token-efficient `SearchResult` serialization and session-aware deduplication/folding.
- `mcp-http-transport`: Amends `stdio transport unchanged` to permit additive MCP tools (`trace_cross_repo_impact`, `get_repo_map`), additive `search_codebases` arguments (`token_budget`, `session_id`, `diversify`), and compact JSON / default `SearchResult.to_dict(include_enriched=False)` parity identically across HTTP and stdio.

## Impact

- **Parser & Indexer**: `src/parser/symbol_extractor.py`, `src/indexer/graph_store.py`, `src/indexer/vector_store.py`
- **Retriever**: new `src/retriever/context_packager.py`, new `src/retriever/session_state.py`, `src/retriever/__init__.py`
- **Core Service, Schemas & Lock**: `src/models/schema.py`, `src/service.py`, `src/instance_lock.py`, `src/ingestion/repo_manager.py`
- **MCP, REST API & CLI**: `src/mcp/server.py`, `src/server/api.py`, `src/cli/main.py`
- **Tests**: Unit and integration coverage across parser contracts, graph impact tracing, PPR repo maps, session MMR/budgeting, MCP token efficiency and selective sessions, CLI-to-daemon proxying, `RepoManager.get_group`, and HTTP/stdio parity.
