# Proposal

## Why

`BM25LexicalStore` currently implements BM25F in Python using per-token and per-chunk SQLite queries over `bm25f_index` and `chunk_field_lengths`, resulting in large index storage overhead, N+1 query latency, and no support for quoted phrase queries or per-query field weighting. Meanwhile, `HybridRetriever` applies static dense/sparse fusion weights, a fixed signature weight (`0.6`), and unconditional test/fixture demotion regardless of whether a user is searching for an exact identifier, a conceptual explanation, an infrastructure config/schema, or test code.

## What Changes

- Replace the custom `bm25f_index` and `chunk_field_lengths` tables in `src/indexer/lexical_store.py` (retaining `bm25f_v2.db` and existing public method signatures) with a standard content-storing SQLite FTS5 virtual table `chunks_fts` (`unicode61` tokenizer preserving `_` via `tokenchars`) and lookup table `fts_chunk_map`, dropping legacy `bm25f_index` and `chunk_field_lengths` during `_init_db()` migration.
- Support native `bm25(chunks_fts, w0, w1, w2, w3, w4)` field-weighted ranking (default weights `symbol=4.5`, `signature=2.5`, `path=3.0`, `docstring=2.0`, `body=1.0`) with optional per-query `field_weights` overrides and safe FTS5 `MATCH` query parsing that preserves quoted `"..."` phrases and sanitizes code punctuation (`::`, `()`, `/`, `-`) and FTS5 operators.
- Add `src/retriever/query_intent.py` defining `QueryIntent` (`DEFAULT`, `EXACT_IDENTIFIER`, `CONCEPTUAL`, `TEST_LOOKUP`, `INFRA_SCHEMA`), `IntentProfile`, and a fast (`<0.1 ms`) regex-based `classify_query_intent(query)` router.
- Update `HybridRetriever.search()` in `src/retriever/hybrid_retriever.py` to compute intent-adjusted `eff_dense`, `eff_sparse`, `eff_test_penalty`, and `eff_fixture_penalty`, pass `sig_weight=profile.sig_weight` to `vector_store.search_vector`, and conditionally pass `field_weights={"path": profile.path_weight}` to `lexical_store.search_bm25` only when `profile.path_weight != 3.0`.
- Update existing legacy-table and fusion tests (`tests/test_advanced_indexing.py`, `tests/test_hybrid_retriever.py`) and add comprehensive unit tests covering FTS5 indexing/deletion/migration, phrase and special-character queries, query-intent routing, and adaptive hybrid fusion.

## Capabilities

### New Capabilities

### Modified Capabilities
- `hybrid-indexing`: Add SQLite FTS5 field-weighted lexical indexing, quoted-phrase `MATCH` query construction, runtime `field_weights` overrides, and clean migration dropping legacy `bm25f_index` and `chunk_field_lengths` tables (superseding `Repository and file path indexing in dense and lexical stores` with `Repository and file path indexing across FTS5 and dense stores`).
- `retrieval-quality`: Add query-intent classification and adaptive dense/sparse/signature/path weighting in `HybridRetriever`, and modify tiered demotion so explicit `TEST_LOOKUP` queries remove test and fixture demotion (`1.0`).

## Impact

- `src/indexer/lexical_store.py`: `BM25LexicalStore` schema, indexing, deletion, migration, and `search_bm25()` implementation (`bm25f_v2.db` schema transition drops legacy `bm25f_index` and `chunk_field_lengths` on init).
- `src/retriever/query_intent.py` and `src/retriever/__init__.py`: New intent classification module and exports.
- `src/retriever/hybrid_retriever.py`: Adaptive weights and conditional `field_weights` / penalty overrides in `HybridRetriever.search()`.
- `tests/test_advanced_indexing.py`, `tests/test_hybrid_retriever.py`, `tests/test_repo_sync.py`, and new unit tests covering FTS5 lexical search and intent routing.
