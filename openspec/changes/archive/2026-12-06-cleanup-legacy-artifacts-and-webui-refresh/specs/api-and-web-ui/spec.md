# Spec Delta: api-and-web-ui

## ADDED Requirements

### Requirement: Hybrid search refinement controls and error reporting

The Hybrid Search view (`tab-search`) SHALL expose compact retrieval parameter controls, rich result metadata, and explicit HTTP error feedback without breaking existing scope controls.

- The search bar SHALL include optional controls for:
  - `Rerank` (`Default` / `On` / `Off` — omitting `rerank` when `Default`, sending `rerank: true` or `rerank: false` when explicitly selected)
  - `Diversify (MMR)` checkbox (`diversify: true` when checked)
  - `Token Budget` optional integer input (`token_budget` sent when positive)
  - `Results` (`top_k`) selector (`8`, `12`, `20`)
- Search requests SHALL inspect `response.ok` and render explicit error banners (including actionable `503` dense-reindexing-in-progress feedback) instead of displaying `"No matching code chunks found"` on server failures.
- Search result cards SHALL render language and symbol badges, clickable `related_callers` pills, clickable `co_changed_files` chips that open the target file in `#code-drawer`, and a one-click snippet copy control with visual confirmation.

#### Scenario: Explicit search options forward cleanly and default preserves baseline payload

- **WHEN** a user enables `Diversify (MMR)`, sets `Rerank` to `On`, enters `token_budget = 2500`, and selects `top_k = 12` versus leaving all controls at defaults
- **THEN** `POST /api/v1/search` receives `{diversify: true, rerank: true, token_budget: 2500, top_k: 12}` in the first case and omits optional `rerank`/`diversify`/`token_budget` in the second case

#### Scenario: HTTP 503 reindexing error displays structured error state instead of empty results

- **WHEN** `POST /api/v1/search` responds with HTTP `503` indicating reindexing is in progress
- **THEN** `#hybrid-results-list` displays a clear error banner showing the server message rather than `"No matching code chunks found"`

### Requirement: Cross-repository impact tracer, complete symbol inspection, and PPR repository map

The Web UI SHALL surface all P2/P3 graph and architectural map endpoints using safe DOM rendering and shared repository/group scope controls.

- Symbol inspection in `tab-graph` SHALL render **Definitions**, **Callers**, **Callees**, and **Co-Changed Files** returned by `GET /api/v1/symbols/<name>` with clickable drawer links.
- `tab-graph` SHALL include a **Cross-Repo Impact Tracer** panel calling `GET /api/v1/graph/impact?symbol_or_endpoint=...&depth=...` (`depth` selector `1..4`), displaying matched seeds and affected repositories/nodes/edges grouped by contract type (`HTTP`, `EVENT`, `ENV`, `DB_TABLE`), and SHALL add contract-type badges/filtering to the Cross-Repo API Contracts table.
- The sidebar navigation SHALL add a **Repo Map (PPR)** tab (`data-tab="tab-repomap"`) backed by `GET /api/v1/repo-map`, passing shared sidebar `repos` and `groups` scope plus optional `query` seed and `token_budget` (`1000`, `2000`, `4000`) to display ranked files and symbol signatures with click-to-open drawer links.

#### Scenario: Symbol inspection displays definitions, callers, callees, and co-changed files

- **WHEN** a user inspects a symbol via `tab-graph` whose API payload includes definitions, callers, callees, and co-changed files
- **THEN** all four sections render with safe escaped text and clickable links into `#code-drawer`

#### Scenario: Impact tracer and PPR Repo Map render graph and architectural summaries

- **WHEN** a user runs an impact query with depth `2` in `tab-graph` or opens `tab-repomap` with active scope checkboxes and optional query seed
- **THEN** the UI fetches `GET /api/v1/graph/impact` or `GET /api/v1/repo-map` respectively and displays grouped impact contracts or ranked PPR file/symbol maps

### Requirement: Enhanced line-highlighted code drawer and XSS-safe DOM rendering

All dynamically rendered links, file paths, repository names, symbol identifiers, and code inspection views SHALL prevent DOM XSS injection while giving `#code-drawer` line-level navigation.

- `web/app.js` SHALL eliminate all inline `onclick="openFileInDrawer(...)"` and `javascript:void(0)` template strings across Cross-Repo Links, Symbol Detail, Impact Tracer, Repo Map, and Hybrid Search results, rendering strings via `escapeHtml()` / `textContent` and binding delegated event handlers reading `data-repo-id`, `data-file-path`, `data-start-line`, and `data-end-line`.
- `#code-drawer` SHALL render fetched source lines with 1-indexed line numbers, visually highlight lines within `startLine..endLine`, scroll the first highlighted line smoothly into view, provide **Copy path** and **Copy selection** actions, and close when pressing `Escape`.

#### Scenario: Malicious repo or file strings never inject executable HTML or onclick handlers

- **WHEN** repository metadata, cross-repo links, symbols, or search hits contain quotes, `<`, `>`, or script payloads in file paths or symbol names
- **THEN** no inline `onclick` HTML attributes or unescaped tags are emitted in the DOM and clicking a file link opens `#code-drawer` via delegated `data-*` attributes

#### Scenario: Code drawer highlights requested line range and closes on Escape

- **WHEN** a user clicks a search result spanning `L15-L28` and later presses `Escape`
- **THEN** `#code-drawer` displays 1-indexed line numbers with lines `15..28` highlighted and scrolled into view, and pressing `Escape` hides the drawer

### Requirement: Live runtime status indicator and model unload controls

The sidebar footer SHALL replace the static `"MCP Server Ready"` pill with a live runtime status widget displaying active provider/model telemetry and manual model release controls.

- The widget SHALL fetch `GET /api/v1/models/status` on initialization and after search, sync, and unload operations, displaying active `provider` (`oMLX`, `Ollama`, `Offline`), active model name, and status indicator (`loaded`, `idle`, or `reindexing`).
- The widget SHALL provide an inline **Unload** button issuing `POST /api/v1/models/unload`, refreshing status on success and displaying a non-destructive busy notice when the server responds HTTP `409` (`busy: true`).

#### Scenario: Sidebar widget reflects live runtime state and handles unload vs 409 busy cleanly

- **WHEN** `GET /api/v1/models/status` reports `provider="omlx"` with `is_loaded=true` and the user clicks **Unload**
- **THEN** `POST /api/v1/models/unload` is called, refreshing the indicator on HTTP `200` or displaying a busy notice on HTTP `409`

### Requirement: Accessible responsive Web UI polish and up-to-date README documentation

The Web UI SHALL preserve all existing repository/SSH test hooks while improving keyboard accessibility, theming, CSS maintainability, and responsive layout, and `README.md` SHALL accurately reflect the current system capabilities and defaults.

- Navigation tabs and panes SHALL declare `role="tablist"`, `role="tab"`, `aria-selected`, `aria-controls`, and `role="tabpanel"`; `Escape` SHALL dismiss open modals and `#code-drawer`; `Enter` SHALL submit search/graph/repo-map inputs; `:root` / `[data-theme]` SHALL declare `color-scheme` and initialize from `prefers-color-scheme` when `localStorage.theme` is unset; inline presentation styles in `web/index.html` and `web/app.js` SHALL move to CSS classes; and `@media (max-width: 960px)` SHALL adapt sidebar/workspace layout without clipping under `overflow: hidden`.
- All DOM hooks required by `tests/test_web_repo_sync.mjs` (`#repos-grid .repo-card`, `.btn-index-local`, `.repo-operation-status`, `.repo-error-text`, `#repo-operation-*`, `#modal-add-repo` `.hidden`, `#ssh-key-form`, `.ssh-key-guidance`, `.ssh-key-help`, `[data-tab="tab-repos"]`, `[data-tab="tab-ssh-keys"]`) SHALL remain intact.
- `README.md` SHALL document default port `8001` (`RAG_PORT`), dual `omlx` + `ollama` + `offline` CPU runtimes, interactive pre-startup selector (`--auto-start-runtime`, `--non-interactive`), optional Stage-3 reranking (`RERANKER_ENABLED`, `RERANKER_PROVIDER=omlx|ollama|onnx`), CLI-to-daemon HTTP proxying (replacing the obsolete claim that CLI commands fail while `serve` is running), all 12 MCP tools and `search_codebases` parameters (`token_budget`, `session_id`, `diversify`, `rerank`), `cleanup [--dry-run]`, and `scripts/benchmark_from_git.py`.

#### Scenario: Existing browser regression suite passes alongside responsive and keyboard improvements

- **WHEN** `tests/test_web_repo_sync.mjs` runs against the refreshed `web/` assets and a user navigates tabs via keyboard or views the UI at `< 960px` width
- **THEN** all existing browser sync/SSH assertions pass, `aria-selected` updates on tab switches, and workspace panes scroll cleanly at narrow widths
