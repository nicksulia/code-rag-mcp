# Tasks

## 1. Orphaned Legacy v1 Database Cleanup

- [x] 1.1 Implement pure helper `find_legacy_v1_artifacts(data_dir)` and `MultiRepoRAGService.cleanup_legacy_artifacts(dry_run: bool = False)` in `src/service.py` to detect and safely remove orphaned `vectors.db` (+ `-wal`/`-shm`) when `vectors_v2.db` exists and `lexical.db` (+ `-wal`/`-shm`) when `bm25f_v2.db` exists inside `data_dir` (rejecting out-of-root symlinks and preserving active v2/catalog/graph/lock/repo files), and invoke automatic cleanup once near the end of `MultiRepoRAGService.__init__`.
- [x] 1.2 Add CLI subcommand `cleanup [--dry-run]` in `src/cli/main.py` printing discovered/removed legacy files and reclaimed byte totals.
- [x] 1.3 Add unit tests verifying safe v1 cleanup (with and without valid v2 anchors, corrupted/empty/wrong-schema v2 anchor pre-check rejection, sidecars, dry-run mode, symlink boundary protection, and CLI `cleanup [--dry-run]`).

## 2. Dead Legacy `ast_chunker.py` Removal

- [x] 2.1 Delete `src/parser/ast_chunker.py` and `tests/test_ast_chunker.py`, and remove `self.ast_chunker = self.chunker` in `src/service.py` while keeping `ASTChunker = LangChainCodeChunker` exported in `src/parser/langchain_chunker.py` and `src/parser/__init__.py`.
- [x] 2.2 Verify `tests/test_langchain_chunker.py` (including `test_legacy_ast_chunker_alias`), `tests/test_structural_chunker_and_extractors.py`, and all imports from `src.parser` pass cleanly with no remaining references to `src.parser.ast_chunker`.

## 3. Frontend Refinement Pre-Flight & Web UI Implementation

- [x] 3.1 **Mandatory Pre-Flight (`modern-web-guidance`)**: Execute `modern-web-guidance` search/retrieve queries (tabs, slide-over drawer, responsive data tables, `color-scheme` dark/light mode, DOM XSS sanitization, keyboard accessibility) before editing any files under `web/`.
- [x] 3.2 **HTML Structure & Accessibility (`web/index.html`)**: Add `role="tablist"`, `role="tab"`, `aria-selected`, `aria-controls`, and `role="tabpanel"` across navigation tabs and panes; add **Repo Map (PPR)** tab (`data-tab="tab-repomap"`); add Hybrid Search options bar (`#search-rerank`, `#search-diversify`, `#search-token-budget`, `#search-top-k`); add **Cross-Repo Impact Tracer** panel and contract-type filter inside `tab-graph`; add copy buttons inside `#code-drawer`; replace the static sidebar footer pill with `#runtime-status-widget` + **Unload** button; preserve all selectors required by `tests/test_web_repo_sync.mjs`.
- [x] 3.3 **CSS & Responsive Design (`web/style.css`)**: Add `color-scheme: dark light`, convert inline styles in `web/index.html` and `web/app.js` into CSS classes, style search controls, badges, callers/co-change chips, impact/repomap cards, line-numbered highlighted `#code-drawer` rows, error/busy banners, and runtime status widget, and add `@media (max-width: 960px)` responsive rules while keeping `.repo-operation-status` and `.repo-error-text` rules intact.
- [x] 3.4 **Safe DOM Refactor & Feature Wiring (`web/app.js`)**: Replace all inline `onclick="openFileInDrawer(...)"` / `javascript:void(0)` interpolations with escaped DOM templates and delegated `data-repo-id`/`data-file-path`/`data-start-line`/`data-end-line` click handlers; wire search options + HTTP `res.ok`/`503` error reporting + snippet copy + callers/co-change chips; wire `callees` + `co_changed_files` in `handleSymbolSearch()`; implement Cross-Repo Impact Tracer (`GET /api/v1/graph/impact`), contract filtering, PPR Repo Map (`GET /api/v1/repo-map`), line-numbered auto-scrolled `#code-drawer` with path/selection copy, live `GET /api/v1/models/status` + `POST /api/v1/models/unload` (`409` handling), `prefers-color-scheme` theme initialization, and `Escape`/`Enter` keyboard handlers.

## 4. `README.md` Refresh

- [x] 4.1 Update `README.md` for default port `8001` (`RAG_PORT`), dual `omlx` + `ollama` + `offline` CPU runtimes, interactive pre-startup selector (`--auto-start-runtime`, `--non-interactive`), Stage-3 reranking (`RERANKER_ENABLED`, `RERANKER_PROVIDER=omlx|ollama|onnx`), CLI-to-daemon HTTP proxying, all 12 MCP tools and `search_codebases` parameters (`token_budget`, `session_id`, `diversify`, `rerank`), `cleanup [--dry-run]`, and `scripts/benchmark_from_git.py`.

## 5. Verification

- [x] 5.1 Run full Python unit test suite (`python3 -m unittest discover -s tests -p "test_*.py"`) and confirm 0 failures and 0 errors.
- [x] 5.2 Run browser UI tests (`node tests/test_web_repo_sync.mjs`) and verify responsive layout, search options, symbol callees/co-changes, impact tracer, PPR repo map, line-highlighted drawer, and runtime status/unload flows cleanly (reporting environment status if Chrome/Node is unavailable).
