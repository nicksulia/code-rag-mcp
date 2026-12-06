# Spec Delta

## Purpose

Defines selective on-demand embedding residency activation across MCP tools and transparent CLI delegation to a running HTTP daemon when single-instance data directory ownership is held by `serve`.

## ADDED Requirements

### Requirement: Selective embedding session activation for MCP tools

The MCP server SHALL activate `embedding_session` ONLY for tool invocations that require embedding inference or dense vector indexing/search:
- `search_codebases`
- `sync_repository` (after option validation succeeds)
- `update_repository` when `auto_sync` is truthy (after assignment/option validation succeeds)

Metadata, repository-relation, file-reading, symbol-graph, impact-tracing, repository-map, and configuration-only update operations (`list_repositories`, `read_file`, `get_symbol_definition`, `get_call_hierarchy`, `get_cross_repo_api_links`, `trace_cross_repo_impact`, `get_repo_map`, `manage_repository_relations`, `get_repository_relations`, and `update_repository` with `auto_sync=false`) SHALL execute without entering `embedding_session` or activating embedding model residency or idle timers.

#### Scenario: Non-embedding MCP tools do not activate embedding_session

- **WHEN** an MCP client invokes `list_repositories`, `read_file`, `get_symbol_definition`, `get_call_hierarchy`, `get_cross_repo_api_links`, `trace_cross_repo_impact`, `get_repo_map`, `manage_repository_relations`, or `get_repository_relations`
- **THEN** the tool completes accurately and `service.embedding_session` is not called

#### Scenario: update_repository activates embedding_session only when auto_sync is truthy

- **WHEN** `update_repository` is called with `auto_sync: false` versus `auto_sync: true` (or omitted)
- **THEN** `auto_sync: false` completes configuration updates without calling `service.embedding_session`, whereas truthy `auto_sync` enters `service.embedding_session` after passing validation

#### Scenario: search_codebases and sync_repository share embedding residency

- **WHEN** `search_codebases` or `sync_repository` executes concurrently over MCP
- **THEN** `service.embedding_session` is entered so overlapping operations share a single embedding model load and release

### Requirement: Transparent CLI delegation to running HTTP daemon

When the HTTP server (`serve`) starts for a data directory, `InstanceLock.set_http_endpoint(host, port)` SHALL persist the bound `http_host` and `http_port` in `.rag-instance.lock` while keeping the underlying `flock`-locked file descriptor/inode and `InstanceLockError` semantics intact for competing engine processes, and server shutdown SHALL clear the HTTP endpoint metadata without deleting `.rag-instance.lock`.

When the CLI runs `search`, `list`, `sync`, or `unload` against a data directory whose `InstanceLock` raises `InstanceLockError`, the CLI SHALL inspect `.rag-instance.lock`: if it advertises a loopback `http_host` and valid `http_port` whose `/api/v1/models/status` endpoint responds `200`, the CLI SHALL transparently proxy the command over loopback HTTP to that running daemon without constructing a second `MultiRepoRAGService` or loading a duplicate embedding model. If no live loopback daemon is reachable, or for commands that require direct process ownership (such as `serve` or `mcp`), the CLI SHALL fail with the `InstanceLockError` message and exit non-zero.

#### Scenario: Live HTTP server advertises bound endpoint without breaking flock ownership

- **WHEN** `start_server` binds a listener on a data directory owned by `InstanceLock`
- **THEN** `.rag-instance.lock` records `http_host` and `http_port`, a second `InstanceLock(data_dir).acquire()` still raises `InstanceLockError`, and server shutdown clears the HTTP endpoint fields while leaving `.rag-instance.lock` in place

#### Scenario: CLI search, list, sync, and unload delegate when daemon owns lock

- **WHEN** `serve` holds the instance lock and advertises a healthy loopback HTTP endpoint, and a user runs CLI `search`, `list`, `sync`, or `unload` targeting the same `--data-dir`
- **THEN** the CLI delegates the operation via the daemon's REST API, prints formatted CLI results, and exits cleanly without spawning a competing engine or raising `InstanceLockError`

#### Scenario: Stale or non-loopback endpoint still fails with InstanceLockError

- **WHEN** `InstanceLockError` is raised and `.rag-instance.lock` lacks a live loopback HTTP endpoint (unreachable port, non-loopback bind host, or non-200 status response)
- **THEN** the CLI prints the `InstanceLockError` message and exits with status `1`
