# Proposal: Legacy Artifact Cleanup, Dead Code Removal, Web UI Refinement, and README Refresh

## Why

Following P0–P3 retrieval, graph, and MCP upgrades (and alongside dual `omlx`/`ollama` runtime support on port `8001`), the repository carries accumulated legacy artifacts, outdated documentation, and an outdated Web UI:
1. **Orphaned legacy v1 databases remain on disk**: `data/lexical.db` (7.9 MB) and `data/vectors.db` (2.8 MB) are no longer read after migration to `bm25f_v2.db` and `vectors_v2.db`, yet nothing removes or reports them.
2. **Dead legacy chunker module**: `src/parser/ast_chunker.py` is dead code superseded by `LangChainCodeChunker` in `src/parser/langchain_chunker.py` (which retains `ASTChunker = LangChainCodeChunker`), leaving `self.ast_chunker` in `src/service.py` and `tests/test_ast_chunker.py` as maintenance baggage.
3. **Web UI lags P2/P3 backend capabilities and has DOM safety/UX gaps**: `web/index.html`, `web/style.css`, and `web/app.js` lack search controls for `rerank`, `diversify`, `token_budget`, and `top_k`; silently hide `POST /api/v1/search` errors; drop `callees` and `co_changed_files` in symbol/search views; lack views for `GET /api/v1/graph/impact` and `GET /api/v1/repo-map`; render raw `onclick="openFileInDrawer(...)"` strings without escaping; lack line-range highlighting in `#code-drawer`; show a static `"MCP Server Ready"` pill instead of live `GET /api/v1/models/status` + unload controls; and clip on narrow viewports.
4. **`README.md` is stale**: Still documents port `8000`, claims CLI commands fail while `serve` runs, lists only 10 MCP tools, omits oMLX / `offline` / Stage-3 reranking / `cleanup` / `scripts/benchmark_from_git.py`, and omits new `search_codebases` parameters.

## What Changes

- **Orphaned Legacy v1 Database Cleanup** (`src/service.py`, `src/cli/main.py`):
  - Add pure `find_legacy_v1_artifacts(data_dir)` and `MultiRepoRAGService.cleanup_legacy_artifacts(dry_run: bool = False)` targeting ONLY `vectors.db` (plus `-wal`/`-shm` sidecars) when `vectors_v2.db` exists and `lexical.db` (plus `-wal`/`-shm` sidecars) when `bm25f_v2.db` exists inside `data_dir` (rejecting symlinks escaping `data_dir`, never touching active v2/catalog/graph/lock/repo files).
  - Automatically invoke safe legacy cleanup during `MultiRepoRAGService.__init__` after v2 stores initialize without failing startup on missing or locked files, and add `python3 main.py cleanup [--dry-run]`.
- **Dead `src/parser/ast_chunker.py` Removal** (`src/parser/ast_chunker.py`, `tests/test_ast_chunker.py`, `src/service.py`, `openspec/specs/code-chunking/spec.md`):
  - Remove `src/parser/ast_chunker.py`, `tests/test_ast_chunker.py`, and `self.ast_chunker` on `MultiRepoRAGService`, while keeping `ASTChunker = LangChainCodeChunker` exported from `src/parser/langchain_chunker.py` and `src/parser/__init__.py`.
- **Frontend Refinement Feature Planning & Implementation** (`web/index.html`, `web/style.css`, `web/app.js`):
  - Execute `modern-web-guidance` searches/retrievals prior to implementation to apply modern Baseline web patterns with zero third-party JS/CSS frameworks while preserving all selectors/DOM behaviors asserted by `tests/test_web_repo_sync.mjs`.
  - Refactor `web/app.js` to eliminate unescaped HTML interpolations and inline `onclick="openFileInDrawer(...)"` / `javascript:void(0)` handlers in favor of `escapeHtml()` / `textContent` and delegated click handlers.
  - Add Hybrid Search controls (`rerank`, `diversify`, `token_budget`, `top_k`), explicit `res.ok` / `503` error reporting, `related_callers` + clickable `co_changed_files` chips, and snippet copy buttons.
  - Upgrade `#code-drawer` with 1-indexed line numbers, `startLine..endLine` highlighting, auto-scroll into view, path/selection copy buttons, and `Escape` dismissal.
  - Upgrade `tab-graph` to render `callees` + `co_changed_files`, add contract-type filtering/badges to Cross-Repo API Contracts, add **Cross-Repo Impact Tracer** (`GET /api/v1/graph/impact`), and add a new **Repo Map (PPR)** tab (`GET /api/v1/repo-map`).
  - Replace the static sidebar footer pill with a live runtime/model status widget (`GET /api/v1/models/status`) and inline **Unload** action (`POST /api/v1/models/unload` with `409` busy handling), plus ARIA `tablist`/`tab`/`tabpanel` accessibility, `color-scheme: dark light` + `prefers-color-scheme`, clean CSS classes, and responsive breakpoints (`@media (max-width: 960px)`).
- **`README.md` Refresh** (`README.md`):
  - Update Quick Start, MCP config, CLI proxying, oMLX + Ollama + Offline + Stage-3 reranking configuration, default port `8001` (`RAG_PORT`), all 12 MCP tools and `search_codebases` parameters, `cleanup`, and `scripts/benchmark_from_git.py`.

## Capabilities

### New Capabilities

_(None — all requirements extend existing tracked capabilities.)_

### Modified Capabilities

- `code-chunking`: Amend `Cohesive structural chunk sizing` to remove preservation of dead module `src/parser/ast_chunker.py` while keeping `ASTChunker` alias compatibility.
- `hybrid-indexing`: Add safe automatic and CLI cleanup of orphaned legacy v1 SQLite databases (`vectors.db`, `lexical.db` and sidecars) when v2 equivalents exist.
- `api-and-web-ui`: Add Hybrid Search refinement controls and error reporting, Cross-Repo Impact Tracer + complete symbol inspection + PPR Repo Map, enhanced line-highlighted Code Drawer and XSS-safe DOM rendering, live runtime status + unload widget, accessible responsive UI polish, and refreshed `README.md`.

## Impact

- **Removed files**: `src/parser/ast_chunker.py`, `tests/test_ast_chunker.py`.
- **Modified modules & UI**: `src/service.py`, `src/cli/main.py`, `web/index.html`, `web/style.css`, `web/app.js`, `README.md`.
- **Tests**: Preserves all `tests/test_web_repo_sync.mjs` assertions and `tests/test_langchain_chunker.py::test_legacy_ast_chunker_alias`, adding unit coverage for legacy DB cleanup + `cleanup` CLI and extending browser/API UI verification.
