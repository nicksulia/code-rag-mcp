# Proposal

## Why

Dense semantic retrieval currently embeds search queries without Qwen3 asymmetric query instructions and sends two sequential HTTP embedding requests per query with no cache, while chunk indexing embeds chunks one-by-one without transient-error retries or protection against mixing 384-dimensional offline fallback vectors into an established higher-dimensional index. At the same time, incremental repository synchronization walks the entire file tree and reads and SHA-256 hashes every file on every sync, even when a Git checkout is clean and diffable or when unchanged files already match their stored `(mtime, size)` metadata outside the filesystem racy window.

## What Changes

- Add Qwen3 asymmetric query instruction formatting (`format_query_instruction`) and `encode_query_dual(query)` across embedding engines, overriding it on `OllamaEmbeddingEngine` and `UnslothEmbeddingEngine` with a thread-safe 512-entry `OrderedDict` LRU cache keyed by `(model, query)` and a single batched `encode_batch` HTTP call that never caches degraded offline fallback vectors.
- Add bounded retry with backoff (`2` retries at `0.25s` and `0.75s`) for transient HTTP timeouts and `5xx` errors in `OllamaEmbeddingEngine`, alongside a `strict` / active-dimension guard so indexing into an established non-fallback dimension raises `RuntimeError` rather than silently inserting 384-dim offline fallback vectors, while preserving offline fallback when no non-fallback index dimension is established.
- Update `VectorStore.search_vector` to call `encode_query_dual` (falling back to two `encode_text` calls for custom/minimal engines without it), and update `VectorStore.add_chunks(..., batch_size=64)` and `VectorStore.reembed_repo(..., batch_size=64)` to batch signature and body encoding and validate uniform non-empty vector dimensions before SQLite commit.
- Update `RepoManager.scan_repository_files` and `MultiRepoRAGService._sync_repository_impl` to pass `previous_commit` before overwriting `repo.commit_hash`, adding a clean Git diff fast path (`git status --porcelain` strictly empty and `git diff --name-status` on valid hex commits with fallback to `os.walk` on any failure or dirty tree) and a racy-safe `(mtime, size)` SHA-256 skip guard (`(now - st_mtime) > 1.0`) inside `os.walk`.

## Capabilities

### New Capabilities

_(None — all changes extend existing tracked capabilities.)_

### Modified Capabilities

- `hybrid-indexing`: Add asymmetric Qwen3 query instructions with single batched query encoding and LRU caching, plus batched chunk indexing with transient retry and mixed-dimension corruption prevention.
- `repository-sync`: Add fast incremental repository scanning via clean Git diffing and racy-safe `(mtime, size)` reuse while preserving all 11 existing synchronization, credential-safety, and failure-preservation requirements.

## Impact

- **Application Code**: `src/indexer/embeddings.py`, `src/indexer/vector_store.py`, `src/ingestion/repo_manager.py`, and `src/service.py`.
- **Storage & Schemas**: Reuses existing `file_hashes` (`last_modified`, `size_bytes`), `repositories.commit_hash`, and `vectors_v2.db` (`chunks_meta`, `chunk_vectors`) tables with zero schema migrations.
- **Compatibility**: Preserves lazy model loading on startup, offline subword fallback when no non-fallback dimension is established, `StubVectorEngine` / `MagicMock` duck-typed test engines, and all existing REST/CLI/MCP sync contracts.
