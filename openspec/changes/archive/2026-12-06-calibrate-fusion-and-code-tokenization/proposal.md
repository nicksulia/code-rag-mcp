# Proposal: Calibrate Fusion Scoring, Code Tokenization, and Symbol Graph Lookup

## Why

Production retrieval and symbol-lookup queries suffer from four compounding defects across indexing, graph lookup, and hybrid fusion:
1. **Uncalibrated RRF boosts overpower retrieval relevance**: Bidirectional raw-substring symbol matching (`+0.020` when `sym in query` or `query in sym`) and uncalibrated `LIKE '%...%'` graph centrality (up to `+0.08`) exceed rank-1 RRF scores (`1/61 ≈ 0.0164`), letting short/common symbols (`id`, `get`, `run`) outrank genuine matches while running slow full-table `LIKE` scans on every candidate chunk.
2. **Shallow candidate pools starve source demotion**: Fetching only `top_k * 3` candidates per arm allows dense clusters of tests or fixtures to fill the pool before path-class penalties execute, and `HybridRetriever.search` slices final results by unvalidated `top_k` instead of `top_k_int`.
3. **Broken camelCase/PascalCase tokenization and missing path signals**: Lowercasing identifiers before subword splitting in `BM25LexicalStore.tokenize_code` and `AdvancedSubwordNeuralEngine._tokenize_with_syntax_weights` prevents splitting `camelCase`/`PascalCase` symbols, while dense vectors and BM25F lack `repo_id` and `file_path` fields needed for file- and service-targeted queries.
4. **Incomplete symbol graph resolution and SQLite contention**: `GraphStore` lacks WAL/busy-timeout configuration, fails on qualified `ClassName.method` or partial symbol definitions, and `MultiRepoRAGService.get_symbol_info` returns empty `callees` whenever `repo_id` is omitted.

## What Changes

- **Calibrate hybrid fusion and widen candidate pool** (`src/retriever/hybrid_retriever.py`):
  - Widen dense and sparse per-arm candidate limits from `top_k_int * 3` to `max(60, top_k_int * 8)` before applying path-class penalties and ranking.
  - Replace the `+0.020` bidirectional substring boost with a token-boundary boost (`+0.010` exact stripped match, `+0.008` whole-word token match for multi-part/long symbols `len >= 6`, snake_case, or internal camelCase) and defensively cap graph centrality at `[0.0, 0.006]`.
  - Slice sorted results using validated `top_k_int` instead of `top_k`.
- **Precompute exact-match centrality and improve symbol/callee lookup** (`src/indexer/graph_store.py`, `src/service.py`):
  - Enable SQLite WAL mode and `busy_timeout=30000`, add `centrality_score REAL DEFAULT 0.0` to `symbols` via idempotent `PRAGMA table_info(symbols)` migration, and add `recompute_centrality()` using exact `target_symbol` / `parent_symbol || '.' || name` matching (`min(0.006, log(1 + total_calls) * 0.0015 * cross_mult)` with `cross_mult = 1.6` for external-repo callers).
  - Query `symbols.centrality_score` first in `get_symbol_centrality()`, falling back to exact-match `call_edges` (`idx_edge_target`) for edge-only callers.
  - Upgrade `get_symbol_definition()` to exact -> `ClassName.method` (`parent_symbol = ? AND name = ?`) -> case-insensitive partial `LIKE` (`LIMIT 25`), make `get_callees()` `repo_id` optional, invoke `recompute_centrality()` in `_sync_repository_impl` on graph changes/deletes, and gather deduplicated callees in `get_symbol_info()` when `repo_id` is omitted.
- **Fix case-preserving code tokenization and index repository/path metadata** (`src/indexer/lexical_store.py`, `src/indexer/embeddings.py`, `src/indexer/vector_store.py`):
  - Split `camelCase`/`PascalCase`/`snake_case`/digit boundaries before lowercasing in both `BM25LexicalStore.tokenize_code` and `AdvancedSubwordNeuralEngine._tokenize_with_syntax_weights`.
  - Add SQLite WAL/busy-timeout and a `path` BM25F field (`FIELD_WEIGHTS["path"] = 3.0`, `FIELD_B_PARAMS["path"] = 0.5`) indexing `repo_id` and `file_path` with idempotent `ALTER TABLE` migration for `len_path` and `tf_path` on `bm25f_v2.db`.
  - Include `repo: {repo_id}` and `file: {file_path}` in `VectorStore._extract_signature_text` and introduce `_extract_body_text` used by `add_chunks` and `reembed_repo`.

## Capabilities

### New Capabilities
- `hybrid-indexing`: Case-preserving camelCase/PascalCase/snake_case code tokenization and repository/file-path indexing across BM25F lexical and dual-vector dense stores.
- `symbol-graph-retrieval`: Precomputed exact-match symbol centrality, tiered qualified/partial symbol definition lookup, and unscoped call-hierarchy callee resolution.

### Modified Capabilities
- `retrieval-quality`: Clarify deep per-arm candidate fetching before path-class demotion, enforce validated `top_k_int` slicing, and calibrate token-boundary symbol and graph-centrality boosts.

## Impact

- **Affected modules**: `src/retriever/hybrid_retriever.py`, `src/indexer/graph_store.py`, `src/indexer/lexical_store.py`, `src/indexer/embeddings.py`, `src/indexer/vector_store.py`, `src/service.py`.
- **Database compatibility**: Existing `graph.db` and `bm25f_v2.db` files migrate idempotently in place via `PRAGMA table_info` checks and `ALTER TABLE`; existing rows default safely (`centrality_score = 0.0`, `len_path = 0`, `tf_path = 0`) until refreshed by repository sync or re-indexing.
- **Test suites**: Preserves `TestClassPenaltyDemotion` (`tests/test_hybrid_retriever.py`), `tests/test_advanced_indexing.py`, and `tests/test_symbol_graph.py`, while expanding unit coverage for calibrated boosts, deep pools, tokenization parity, path indexing, and symbol/callee lookup.
