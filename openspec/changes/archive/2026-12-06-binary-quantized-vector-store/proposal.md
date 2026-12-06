# Proposal: Binary-Quantized Vector Store (`float16` + 1-bit Hamming)

## Why

The dense vector store (`src/indexer/vector_store.py`, `vectors_v2.db`) currently stores `sig_embedding_json` and `body_embedding_json` as verbose JSON text arrays inside a monolithic `chunks_v2` table alongside full source text (`raw_content`, `enriched_content`). Every `search_vector()` query issues `SELECT * FROM chunks_v2`, deserializing full chunk text and parsing thousands of JSON floats per chunk on every search while executing pure-Python generator dot products—causing high disk bloat, unnecessary I/O, and linear search latency as repository chunk counts grow.

## What Changes

- **Separate chunk metadata from binary vector storage** (`src/indexer/vector_store.py`):
  - Replace the monolithic `chunks_v2` table with a normalized two-table SQLite schema in `vectors_v2.db` using WAL mode and `busy_timeout=30000`: `chunks_meta` for chunk attributes/source text and `chunk_vectors` for `dim`, L2-normalized IEEE 754 `float16` dense blobs (`sig_f16`, `body_f16`), and packed 1-bit sign blobs (`sig_bits`, `body_bits`).
  - Perform atomic cross-table writes, deletes, lookups, counts, file/repo listings, and `reembed_repo()` updates across `chunks_meta` and `chunk_vectors`, and expose `get_body_vectors(chunk_ids)` for future Maximal Marginal Relevance (MMR) reuse.
- **Two-stage Hamming + exact `float16` dense retrieval**:
  - Add pure-stdlib binary packing helpers (`_l2_normalize`, `pack_f16`, `unpack_f16`, `pack_sign_bits`, `bits_to_int`), update exported `cosine_similarity(v1, v2)` to use `math.sumprod` with `[0.0, 1.0]` clamping, and add an optional `numpy` accelerator hook (`_np`) with zero required external dependencies.
  - Add a thread-safe lazy RAM Hamming cache (`_cache_lock`, `_hamming_entries`, `_cache_data_version`) populated on the first `search_vector()` call (never in `__init__`, preserving lazy startup), validated via `PRAGMA data_version` and explicitly invalidated on index mutations.
  - Execute Stage 1 coarse Hamming filtering in RAM (`max(250, limit * 10)` shortlist via XOR + `.bit_count()`), Stage 2 exact `float16` dot-product rescoring on fetched `chunk_vectors` rows (`composite_sim > 0.05`), and final `chunks_meta` hydration strictly for the top `limit` matches.
- **Non-destructive automatic legacy migration**:
  - Implement `migrate_from_v2(batch_size=500)`, invoked in `_init_db()` only when legacy `chunks_v2` exists, to stream rows in batches from `chunks_v2` into `chunks_meta` + `chunk_vectors`, drop `chunks_v2`, and `VACUUM` when rows were migrated.

## Capabilities

### New Capabilities

### Modified Capabilities
- `hybrid-indexing`: Add separated `chunks_meta` and `float16`/1-bit `chunk_vectors` storage, two-stage Hamming shortlist and exact `float16` dense search with a lazy RAM cache, and non-destructive streaming migration from legacy `chunks_v2`.

## Impact

- **Affected modules**: `src/indexer/vector_store.py` (schema, helpers, cache, search, migration, CRUD, `get_body_vectors`), `src/service.py` (`MultiRepoRAGService.shutdown()` closes `vector_store` if present), and new test suite `tests/test_vector_store_quantized.py`.
- **Caller & API compatibility**: Public signatures and return types of `VectorStore` (`add_chunks`, `delete_repo_chunks`, `delete_file_chunks`, `search_vector`, `get_chunk`, `count_chunks`, `list_indexed_repo_ids`, `list_indexed_files`, `reembed_repo`) and `cosine_similarity` remain unchanged for `src/retriever/hybrid_retriever.py`, `src/service.py`, and existing test suites (`tests/test_advanced_indexing.py`, `tests/test_embedding_lifecycle.py`, `tests/test_repo_sync.py`, `tests/test_http_credential_boundary.py`).
- **Dependencies**: Zero required external dependencies (pure Python standard library; optional `numpy` dot-product acceleration when available).
- **Storage & migration**: Existing `vectors_v2.db` files containing `chunks_v2` migrate non-destructively in place on initialization and achieve a >5x vector storage footprint reduction relative to JSON float arrays without re-embedding.
