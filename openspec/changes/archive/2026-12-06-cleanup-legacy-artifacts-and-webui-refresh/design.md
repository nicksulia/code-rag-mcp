# Design

## Context

This change retires legacy v1 disk/code artifacts and brings the Web UI (`web/`) and `README.md` into alignment with the P0–P3 backend and Proposal 1 (`omlx-ollama-cpu-runtimes-and-startup`) defaults. See [proposal.md](./proposal.md) and the delta specs under `specs/` for the normative requirements.

Key constraints discovered in the existing codebase:
1. **`tests/test_web_repo_sync.mjs` DOM Contract**: Automated Chrome browser tests rely on exact selectors and behaviors:
   - `#repos-grid .repo-card`, `.btn-index-local`, `.repo-operation-status` fixed height, `.repo-error-text` (`display: block`, `white-space: pre-wrap`), `#repo-operation-summary`, `#repo-operation-results`, `#repo-operation-refresh`, `#btn-sync-all`, `#btn-import-projects`, `.btn-edit-repo`, `.btn-sync-repo`
   - `#modal-add-repo` visibility via `.hidden` class toggling, `#input-repo-id`, `#btn-submit-repo`, `[name="source_type"]`
   - `[data-tab="tab-repos"]`, `[data-tab="tab-ssh-keys"]`, `#ssh-key-form`, `#ssh-key-path`, `#btn-register-ssh-key`, `.ssh-key-guidance`, `.ssh-key-help`, `.ssh-key-card h3`
2. **Legacy `ASTChunker` Import Compatibility**: `src/service.py` sets `self.ast_chunker = self.chunker`, while `src/parser/langchain_chunker.py` and `src/parser/__init__.py` already export `ASTChunker = LangChainCodeChunker` and `tests/test_langchain_chunker.py::test_legacy_ast_chunker_alias` tests that alias. Only `tests/test_ast_chunker.py` imports `src.parser.ast_chunker`.
3. **Existing REST API Contracts (`src/server/api.py`)**: All P2/P3 REST endpoints needed by the Web UI already exist (`POST /api/v1/search` with `rerank`/`diversify`/`token_budget`/`top_k`, `GET /api/v1/symbols/<name>` returning `definitions`/`callers`/`callees`/`co_changed_files`, `GET /api/v1/graph/cross-repo`, `GET /api/v1/graph/impact`, `GET /api/v1/repo-map`, `GET /api/v1/models/status`, `POST /api/v1/models/unload`). No backend API route additions are required for the Web UI refresh.
4. **Modern Web Guidance Requirement**: Implementation touching `web/` MUST run `modern-web-guidance` searches/retrievals first (covering tabs, drawer/dialog, responsive tables, dark mode/`color-scheme`, HTML sanitization, and accessibility) before modifying HTML/CSS/JS, while keeping zero npm/bundler/framework dependencies.

## Goals / Non-Goals

**Goals:**
- Safely reclaim orphaned `vectors.db` / `lexical.db` v1 files (e.g., 10.7 MB in `data/`) once v2 databases exist, both automatically on startup and explicitly via `cleanup [--dry-run]`.
- Delete dead `src/parser/ast_chunker.py` and `tests/test_ast_chunker.py` without breaking `from src.parser import ASTChunker`.
- Modernize `web/index.html`, `web/style.css`, and `web/app.js` to expose `rerank`/`diversify`/`token_budget`, Impact Tracer, PPR RepoMap, `callees`/`co_changed_files`, line-highlighted Code Drawer, live runtime/unload status, XSS-safe delegated DOM events, ARIA accessibility, and responsive layout—without regressing `tests/test_web_repo_sync.mjs`.
- Refresh `README.md` so port `8001`, dual `omlx`/`ollama`/`offline` runtimes, CLI proxying, 12 MCP tools, `cleanup`, and `scripts/benchmark_from_git.py` are accurately documented.

**Non-Goals:**
- Introducing Node build pipelines, CSS preprocessors, or third-party JS libraries to `web/`.
- Removing `ASTChunker` compatibility alias from `src/parser/langchain_chunker.py` or `src/parser/__init__.py`.
- Altering backend REST response shapes or breaking `tests/test_web_repo_sync.mjs` selectors.

## Decisions

### 1. Safe Legacy v1 Artifact Cleanup (`src/service.py`, `src/cli/main.py`)

- **`find_legacy_v1_artifacts(data_dir)`**:
  - Resolves `data_root = Path(data_dir).resolve()`.
  - Checks pairs independently:
    - `(vectors_v2.db, ["vectors.db", "vectors.db-wal", "vectors.db-shm"])`
    - `(bm25f_v2.db, ["lexical.db", "lexical.db-wal", "lexical.db-shm"])`
  - Includes a candidate ONLY when the v2 anchor file exists as a regular file inside `data_root`, the v1 candidate exists (without following symlinks outside `data_root`: `not p.is_symlink()` or `p.resolve().is_relative_to(data_root)`), and `p.is_file()`.
- **`MultiRepoRAGService.cleanup_legacy_artifacts(dry_run: bool = False)`**:
  - Computes sizes up front, deletes candidates only when `dry_run=False` inside a per-file `try/except OSError` guard (logging warning if locked/unremovable, never crashing), and returns `{"dry_run": dry_run, "candidates": [...], "removed": [...], "reclaimed_bytes": total}`.
  - Called once near the end of `MultiRepoRAGService.__init__` after `VectorStore` and `BM25LexicalStore` initialize (and after `IndexProvenanceStore`), logging an info line only when `reclaimed_bytes > 0`.
- **CLI `cleanup` Subcommand (`src/cli/main.py`)**:
  - Adds `cleanup` subcommand with `--dry-run` flag. Note: `cleanup` respects `InstanceLock` (or `--allow-multi-instance`) via normal `MultiRepoRAGService` construction, printing candidate/removed files and human-readable reclaimed size (`MB`/`KB`/`bytes`).

### 2. Dead `src/parser/ast_chunker.py` Removal

- Delete `src/parser/ast_chunker.py` and `tests/test_ast_chunker.py`.
- Remove `self.ast_chunker = self.chunker` in `src/service.py`.
- Keep `ASTChunker = LangChainCodeChunker` in `src/parser/langchain_chunker.py` and `src/parser/__init__.py` so `tests/test_langchain_chunker.py::test_legacy_ast_chunker_alias` continues passing.
- Update `openspec/specs/code-chunking/spec.md` (`Cohesive structural chunk sizing`) upon archival.

### 3. Frontend Refinement Feature Architecture (`web/index.html`, `web/style.css`, `web/app.js`)

- **Pre-Flight Guidance Check**:
  - Run `npx -y modern-web-guidance@latest search` / `retrieve` for tabs, slide-over drawer/dialog, responsive data table, dark/light `color-scheme`, HTML escaping/XSS safety, and keyboard accessibility before modifying `web/`.
- **XSS-Safe Delegated Drawer Opening**:
  - Replace all `onclick="openFileInDrawer('...', '...', 1, 2)"` and `href="javascript:void(0)"` anchors with `<button type="button" class="btn-link js-open-drawer" data-repo-id="${escapeHtml(...)}" data-file-path="${escapeHtml(...)}" data-start-line="..." data-end-line="...">`.
  - Attach a single delegated click listener on `document` (or `.main-content` / `#hybrid-results-list` / `#tab-graph` / `#tab-repomap`) reading `btn.dataset` and calling `openFileInDrawer(...)`. All dynamic values (`repo_id`, `file_path`, `symbol_name`, `docstring`, `co_changed_files`, `related_callers`, error strings) pass through `escapeHtml()` or `.textContent`.
- **Hybrid Search Bar & Result Cards (`tab-search`)**:
  - Add `.search-options-bar` beneath `.search-bar-hero` containing `#search-rerank` (`""`, `"true"`, `"false"`), `#search-diversify` (checkbox), `#search-token-budget` (optional positive int), and `#search-top-k` (`8`, `12`, `20`, default `12`).
  - Check `if (!res.ok)` on `POST /api/v1/search` and render `.alert-error` / `.alert-busy` banners using `data.error || HTTP status` (so `503 ReindexInProgressError` shows actionable retry guidance).
  - On each `.search-result-item`: show language + `chunk_type` + `symbol_name` badges, expansion provenance pill, clickable `related_callers` buttons, clickable `co_changed_files` chips (showing cross-repo/co-change target file and opening it in `#code-drawer`), and a **Copy** button writing `c.raw_content` to `navigator.clipboard`.
- **Line-Highlighted Code Drawer (`#code-drawer`)**:
  - Split fetched `data.content` by `\n` and build line rows (`<span class="code-line-num">N</span><span class="code-line-text">...</span>`) using DOM nodes (`textContent`), tagging lines where `startLine <= lineNo <= endLine` with `.is-highlighted`.
  - After rendering, scroll the first `.is-highlighted` row into view (`scrollIntoView({ block: 'center', behavior: 'smooth' })`).
  - Add header buttons `#btn-copy-drawer-path` and `#btn-copy-drawer-selection` (copying highlighted lines or full file if single-line).
- **Graph Tab (`tab-graph`) + New Repo Map Tab (`tab-repomap`)**:
  - `handleSymbolSearch()` renders **Definitions**, **Callers**, **Callees** (new!), and **Co-Changed Files** (new!) with safe links into `#code-drawer`.
  - Add a **Cross-Repo Impact Tracer** card (`#impact-target-input`, `#impact-depth-select` 1..4, `#btn-trace-impact`, `#impact-detail-view`) calling `GET /api/v1/graph/impact`. Group returned edges/nodes cleanly by contract type (`http_api`, `async_event`, `env_config`, `db_table`, `call`) with drawer links.
  - Add a client-side contract-type filter (`All`, `HTTP`, `Event`, `Env`, `DB`) above `#cross-repo-api-table-wrapper` when `contract_type` metadata is present.
  - Add `tab-repomap` (`[data-tab="tab-repomap"]`) reading the shared sidebar scope (`buildScopeRequestPayload()`), optional query seed (`#repomap-query-input`), and `#repomap-budget-select` (`1000`, `2000`, `4000`), calling `GET /api/v1/repo-map` and rendering ranked repo/file/symbol summaries with drawer links.
- **Live Runtime Status Widget (Sidebar Footer)**:
  - Poll/load `GET /api/v1/models/status` into `#runtime-status-widget`: provider label (`oMLX` / `Ollama` / `Offline`), model name, dot state (`online` loaded, `idle`, `busy` reindexing), and `#btn-unload-model` calling `POST /api/v1/models/unload` (refreshing on `200`, showing inline busy note on `409`).
- **Accessibility, Theme & Responsive CSS**:
  - Set `color-scheme: dark light` in `:root` / `[data-theme]`, respect `window.matchMedia('(prefers-color-scheme: light)')` only when `localStorage.getItem('theme')` is null.
  - Add `role="tablist"`, `role="tab"`, `aria-selected`, `aria-controls`, `role="tabpanel"` and update `aria-selected` when switching tabs.
  - Handle global `keydown` `Escape` to close `#code-drawer` and visible `.modal-overlay` dialogs; handle `Enter` inside graph/impact/repomap inputs.
  - Replace inline `style="..."` blocks in `web/index.html` and `web/app.js` with utility classes in `web/style.css`, and add `@media (max-width: 960px)` layout rules switching `.workspace-layout` to a scrollable stacked grid/column layout instead of clipping under `body { overflow: hidden }`.

### 4. `README.md` Refresh

- Update Quick Start & MCP example URLs to `http://127.0.0.1:8001/mcp` and `RAG_PORT`.
- Add sections covering:
  - Runtimes: **oMLX** (Apple Silicon Metal + `/v1/embeddings` + batched `/v1/rerank`), **Ollama**, **Offline CPU** (`offline`/`subword`), optional CPU **ONNX** reranker (`RERANKER_PROVIDER=onnx`), and pre-startup selector (`--auto-start-runtime`, `--non-interactive`).
  - CLI-to-daemon loopback HTTP proxying (`search`, `list`, `sync`, `unload`) removing the obsolete claim that CLI commands fail while `serve` runs.
  - Complete MCP tool table (12 tools including `trace_cross_repo_impact` and `get_repo_map`, plus `token_budget`, `session_id`, `diversify`, `rerank` on `search_codebases`).
  - Maintenance & Benchmarking (`python3 main.py cleanup [--dry-run]` and `scripts/benchmark_from_git.py`).

## Risks / Trade-offs

- **[Risk] Refactoring `web/index.html` / `web/app.js` breaks `tests/test_web_repo_sync.mjs` assertions** → **Mitigation**: Keep every repo/SSH/modal ID, class name, error-display CSS rule, and control-locking state intact, and verify via `node tests/test_web_repo_sync.mjs` (plus DOM/JS regression checks).
- **[Risk] Automatic deletion of `vectors.db` / `lexical.db` on startup removes data needed by an external tool** → **Mitigation**: Only delete when the exact corresponding v2 store (`vectors_v2.db` or `bm25f_v2.db`) is present as a regular file in the same `data_dir`, never following symlinks out of `data_dir`.
- **[Risk] `modern-web-guidance` npx lookup needs network/Node at apply time** → **Mitigation**: Explicitly schedule it as the first task of Frontend Refinement; if Node/npx is unavailable on a restricted machine, fall back gracefully while adhering to Baseline web standards and documenting it cleanly.

## Migration Plan

- First time `MultiRepoRAGService` starts against an existing `data/` directory containing `vectors_v2.db` + `bm25f_v2.db`, orphaned `vectors.db` and `lexical.db` (if present) are safely removed and logged.
- Users wanting to preview first can run `python3 main.py cleanup --dry-run` before upgrading or before starting `serve`.
- Existing callers importing `from src.parser import ASTChunker` continue working seamlessly via `LangChainCodeChunker` without code changes.
