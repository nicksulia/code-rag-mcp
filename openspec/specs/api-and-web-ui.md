# Specification: REST API & Interactive Web UI

## Status: ACTIVE
## Domain: Interface & Visualization

---

## 1. Overview
The REST API and Web UI provide developers with an interactive command center to manage multi-repo synchronization, SSH key profiles, JSON project export/import, hybrid codebase search, cross-repo symbol and contract graphs, architectural PPR repository maps, and local embedding runtime telemetry.

---

## 2. Requirements

### 2.1 REST API Endpoints

The system SHALL expose the following REST API endpoints (defaulting to `http://127.0.0.1:8001`, overridable via `RAG_PORT` or `--port`):

- `GET /api/v1/repos`: List all registered repositories with file/chunk/symbol metrics and nullable `ssh_key_id`.
- `POST /api/v1/repos`: Register a new repository (`repo_id`, `name`, `source_type`, `url_or_path`, `branch`, optional `ssh_key_id`).
- `PUT /api/v1/repos/{repo_id}`: Update repository metadata (`url_or_path`, `branch`, `name`, `auto_sync`, optional nullable `ssh_key_id`).
- `DELETE /api/v1/repos/{repo_id}`: Delete a registered repository and purge its index, graph, co-change, and relation data.
- `POST /api/v1/repos/{repo_id}/sync`: Trigger repository indexing (supports optional `force` and `local_only`).
- `POST /api/v1/search`: Hybrid search across codebases with dense + lexical ranking. Accepts optional `repo_ids`, `groups` (string array), `expand` (`none`|`upstream`|`downstream`|`both`, default `none`), `expand_depth` (integer, default `1`), `top_k`, `rerank`, `diversify`, `token_budget`, and `session_id`; the response reports the resolved repository scope (primary vs. expanded) when relation parameters are used and marks individual results with their expansion provenance and optional `co_changed_files`. Returns HTTP `503` while dense re-indexing is in progress.
- `GET /api/v1/file`: Return full file content for a registered repository and relative path (`repo_id`, `path`).
- `GET /api/v1/graph/cross-repo`: List cross-repository API, event, env-config, and DB table contract linkages.
- `GET /api/v1/graph/impact`: Trace upstream/downstream cross-repository impact (`symbol_or_endpoint`, `depth` in `1..4`).
- `GET /api/v1/repo-map`: Generate a query-seeded Personalized PageRank architectural repository map (`query`, `repos`, `groups`, `token_budget`).
- `GET /api/v1/symbols/{name}`: Get symbol definitions, callers, callees, and `co_changed_files`.
- `GET /api/v1/models/status`: Report active embedding provider, model, residency state, and active operation count.
- `POST /api/v1/models/unload`: Release the resident embedding model when idle (returns HTTP `409` with `busy: true` if an operation is in flight).
- `GET /api/v1/groups`: List all repository groups with their member repository identifiers.
- `POST /api/v1/groups`: Create a group (`name`, optional initial `repo_ids`).
- `DELETE /api/v1/groups/{name}`: Delete a group without deleting its member repositories.
- `POST /api/v1/groups/{name}/members`: Add one or more repositories to a group.
- `DELETE /api/v1/groups/{name}/members/{repo_id}`: Remove a repository from a group (`404` if not a member).
- `GET /api/v1/repos/{repo_id}/relations`: Return the repository's group memberships, direct dependencies, and direct dependents.
- `POST /api/v1/repos/{repo_id}/dependencies`: Declare that this repository depends on a target repository (`depends_on`).
- `DELETE /api/v1/repos/{repo_id}/dependencies/{target_repo_id}`: Remove a dependency edge.
- `GET /api/v1/ssh-keys`, `POST /api/v1/ssh-keys`, `PUT /api/v1/ssh-keys/{key_id}`, `DELETE /api/v1/ssh-keys/{key_id}`: Manage server-side SSH key profiles without exposing private-key material.
- `GET /api/v1/projects/export`, `POST /api/v1/projects/import`: Export and validate/import credential-free project configuration snapshots (`projects.json`).
- `POST /mcp`: Streamable HTTP JSON-RPC 2.0 MCP endpoint (with optional Bearer authentication via `MCP_AUTH_TOKEN`).

Requests that violate relation integrity — an unregistered repository, a self-dependency, a cycle, an unknown group, or a duplicate group name — SHALL return a `4xx` status naming the offending group or repository. Deleting a group, membership, or edge that does not exist SHALL return `404`. The system SHALL NOT expose `POST /api/v1/rag/query` or `POST /api/v1/rag/stream`; grounded generation over search results is the responsibility of external cloud LLM clients.

#### Scenario: Search endpoint preserved

- **WHEN** a client sends `POST /api/v1/search` with a query and optional `repo_ids`, `groups`, `expand`, and `expand_depth`
- **THEN** the API returns ranked code chunks with resolved repository scope and expansion provenance, unchanged from before this change

#### Scenario: RAG endpoints no longer exist

- **WHEN** a client sends `POST /api/v1/rag/query` or `POST /api/v1/rag/stream`
- **THEN** the API returns a `404 Not Found` response because these endpoints have been removed

### 2.2 Web UI Dashboard

The Web UI SHALL provide the following views, with retrieval-oriented search as the primary query experience:

- **Sidebar Scope Controls**: A persistent scope control cluster in the sidebar — repository checkboxes, a multi-select group checkbox list, and dependency-expansion direction/depth selectors — used by the Hybrid Search view. A live, read-only summary of the resolved scope (named repositories, group membership, and expansion state) updates whenever the selection changes.
- **Hybrid Search**: Ranked vector + lexical (RRF) search results view, and the Web UI's primary query experience. Uses the sidebar scope controls when issuing searches, exposes optional controls for `Rerank` (`Default`/`On`/`Off`), `Diversify (MMR)`, `Token Budget`, and `Results` (`top_k`: `8`, `12`, `20`), displays language/symbol badges, clickable `related_callers` pills, clickable `co_changed_files` chips, snippet copy buttons, and explicit HTTP error banners (including `503` reindexing feedback), and visually marks results that came from expanded repositories.
- **Repo Hub**: Fleet view of all registered codebases, indexed chunks, active branch indicators, "Edit / Switch Branch" modal dialog, Export/Import JSON controls, and one-click sync buttons. Displays each repository's group memberships and declared dependencies, with controls to create/delete groups, manage membership, and add/remove dependency edges.
- **SSH Keys**: Management view for server-side SSH key profiles and repository assignments.
- **Cross-Repo Graph Explorer**: Visual view of cross-repository contracts with contract-type filtering (`HTTP`, `EVENT`, `ENV`, `DB_TABLE`), complete symbol inspection (**Definitions**, **Callers**, **Callees**, **Co-Changed Files**), and a **Cross-Repo Impact Tracer** (`GET /api/v1/graph/impact`, depth `1..4`).
- **Repo Map (PPR)**: Architectural repository map tab (`tab-repomap`, backed by `GET /api/v1/repo-map`) using shared sidebar scope controls, optional query seed, and token budget (`1000`, `2000`, `4000`).
- **Code Drawer**: Flyout slide-over drawer (`#code-drawer`) rendering 1-indexed line numbers, highlighted line ranges scrolled into view, **Copy path** and **Copy selection** actions, and `Escape` dismissal. All dynamic file/symbol links use XSS-safe escaped DOM templates with delegated `data-*` click handlers (no inline `onclick` or `javascript:void(0)`).
- **Live Runtime Status Widget**: Sidebar footer widget polling `GET /api/v1/models/status` to show active provider (`oMLX`, `Ollama`, `Offline`), model, and status (`loaded`, `idle`, `reindexing`), with an inline **Unload** button (`POST /api/v1/models/unload`, handling HTTP `409` busy responses).
- **Accessibility & Responsive Polish**: ARIA `tablist`/`tab`/`tabpanel` attributes, `Escape`/`Enter` keyboard handling, `color-scheme: dark light` with `prefers-color-scheme` theme initialization, and `@media (max-width: 960px)` responsive layout.

The Web UI SHALL NOT provide a RAG Studio view or any interactive chat/streaming answer interface; retrieval-oriented search is the primary query experience.

#### Scenario: Hybrid Search is the primary query view

- **WHEN** a user opens the Web UI to query the indexed codebases
- **THEN** they are presented with the Hybrid Search view using the shared sidebar scope controls, with no RAG Studio or chat interface available

#### Scenario: RAG Studio removed

- **WHEN** a user navigates the Web UI
- **THEN** no RAG Studio tab, streaming chat pane, or inline citation inspector is present
