# Spec Delta

## ADDED Requirements

### Requirement: Separated chunk metadata and float16 binary vector storage

The dense vector store SHALL persist chunk metadata and source content separately from dual embedding vectors in `vectors_v2.db` under WAL mode with busy-timeout protection, storing chunk attributes and source text in `chunks_meta` and quantized vector representations (`dim`, L2-normalized IEEE 754 `float16` byte sequences `sig_f16`/`body_f16`, and packed 1-bit sign vectors `sig_bits`/`body_bits`) in `chunk_vectors` keyed by `chunk_id` and indexed by `repo_id`.

Vector packing SHALL normalize input vectors to unit length, pack little-endian IEEE 754 `float16` values (`[-65504.0, 65504.0]`), and pack 1-bit sign indicators (`1` for components `>= 0.0`, `0` otherwise) using pure Python standard-library primitives without required external dependencies, reducing vector storage footprint by more than 5x relative to JSON float arrays.

All indexing, deletion, lookup, count, repository/file listing, and repository re-embedding operations (`add_chunks`, `delete_repo_chunks`, `delete_file_chunks`, `reembed_repo`, `get_chunk`, `count_chunks`, `list_indexed_repo_ids`, `list_indexed_files`) SHALL maintain atomic consistency across `chunks_meta` and `chunk_vectors`, and the store SHALL provide batch retrieval of unpacked `float16` body vectors via `get_body_vectors` for downstream reuse.

#### Scenario: Float16 packing preserves cosine accuracy and shrinks storage footprint

- **WHEN** dense dual vectors are L2-normalized, quantized to IEEE 754 `float16` and 1-bit sign blobs, and compared against unquantized float vectors
- **THEN** unpacked cosine similarity remains within `1e-2` of unquantized cosine similarity and the resulting `vectors_v2.db` footprint is more than 5x smaller than JSON float storage

#### Scenario: Metadata and vectors stay atomic across updates and dimension changes

- **WHEN** chunks are added, deleted by file or repository, or re-embedded across an embedding dimension change such as `4` to `8`
- **THEN** `chunks_meta` and `chunk_vectors` remain synchronized, `reembed_repo` updates `dim` and quantized blobs while preserving chunk metadata, and `get_body_vectors` returns unpacked body vectors keyed by `chunk_id`

### Requirement: Two-stage Hamming and exact float16 dense search

The dense vector store SHALL maintain a thread-safe lazy RAM Hamming cache populated only on the first `search_vector` call (never during store construction, preserving lazy embedding-model and index startup) and SHALL validate cache freshness using SQLite `PRAGMA data_version` alongside explicit cache invalidation on write, delete, and re-embed mutations.

`search_vector` SHALL execute two-stage retrieval: Stage 1 filters cached `(chunk_id, repo_id, dim, sig_int, body_int)` entries by optional `repo_ids` and matching query dimension, keeping all filtered entries when `len(filtered) <= max(250, limit * 10)` or selecting the top `max(250, limit * 10)` candidates by weighted signature/body Hamming sign-bit agreement; Stage 2 fetches `sig_f16` and `body_f16` from `chunk_vectors` strictly for shortlisted chunk IDs in bounded `IN` batches (`<= 500`), evaluates exact `float16` dot products via optional accelerator support when available or standard-library math fallback, keeps entries with `composite_sim > 0.05` sorted descending, truncates to `limit`, and hydrates `CodeChunk` rows from `chunks_meta` solely for the final `limit` IDs.

The exported `cosine_similarity` helper SHALL remain supported using standard-library dot-product computation clamped to `[0.0, 1.0]`.

#### Scenario: Store construction triggers no cache population or model probe

- **WHEN** `VectorStore` is instantiated with a configured embedding engine or lazy `dimension_provider`
- **THEN** neither the embedding runtime nor the RAM Hamming cache is populated until `search_vector` or explicit embedding runs

#### Scenario: Two-stage search achieves high recall over large vector pools

- **WHEN** more than 400 chunk vectors are indexed and `search_vector` executes with Stage 1 Hamming shortlisting and Stage 2 exact `float16` rescoring
- **THEN** top semantically matching chunks are retrieved accurately within `limit` without scanning metadata rows for non-winning candidates

#### Scenario: Re-embedding or external writes refresh the Hamming cache

- **WHEN** a repository is re-embedded at a new vector dimension or `chunk_vectors` is modified by another connection after an earlier search populated the RAM cache
- **THEN** the next `search_vector` invalidates or detects the `PRAGMA data_version` change, reloads the Hamming cache cleanly, and scores against the updated vectors without stale dimension errors

### Requirement: Non-destructive vector schema migration

When `_init_db` opens an existing `vectors_v2.db` containing the legacy `chunks_v2` table, the dense vector store SHALL automatically invoke `migrate_from_v2` (default `batch_size=500`) to stream rows in batches from `chunks_v2` into `chunks_meta` and `chunk_vectors`, drop `chunks_v2` only after migrated rows are committed, and run `VACUUM` when more than zero rows were migrated; when `chunks_v2` is absent, migration SHALL be skipped.

#### Scenario: Legacy chunks_v2 database migrates automatically without data loss

- **WHEN** `VectorStore` initializes against a pre-existing `vectors_v2.db` containing `chunks_v2` rows with JSON embeddings
- **THEN** all chunks and quantized dual vectors migrate into `chunks_meta` and `chunk_vectors`, `chunks_v2` is removed, `VACUUM` compacts the database, and subsequent `get_chunk`, `count_chunks`, and `search_vector` calls succeed identically

#### Scenario: Fresh or already-migrated database bypasses migration

- **WHEN** `VectorStore` initializes against a new or already-migrated `vectors_v2.db` lacking `chunks_v2`
- **THEN** `migrate_from_v2` performs no writes or `VACUUM`, leaving `chunks_meta` and `chunk_vectors` immediately operational
