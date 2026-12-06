# Design

## Context

See `proposal.md` for motivation and scope, and `specs/hybrid-indexing/spec.md` and `specs/repository-sync/spec.md` for behavioral contracts.

Key codebase constraints discovered during exploration:
1. **Lazy startup & offline fallback**: `VectorStore` and `OllamaEmbeddingEngine` must never probe or load models during construction (`tests/test_embedding_lifecycle.py`, `tests/test_vector_store_quantized.py`). `MultiRepoRAGService` defaults to `OllamaEmbeddingEngine`, and offline tests such as `tests/test_e2e_rag.py` rely on `384`-dimensional `AdvancedSubwordNeuralEngine` fallback when no non-fallback dimension has been established.
2. **Minimal & mock engine compatibility**: `StubVectorEngine` (`tests/test_embedding_lifecycle.py`) does not inherit `BaseEmbeddingEngine` and only defines `encode_text`, while `tests/test_advanced_indexing.py` uses an unrestricted `MagicMock()` with only `mock_engine.encode_text.side_effect` configured (accessing `hasattr(mock_engine, "encode_batch")` on an unrestricted `MagicMock` synthesizes a child mock instead of returning `False`).
3. **Sync & SSH test contracts**: `tests/test_repo_sync.py` (`L306-363`) uses a synthetic empty `.git` directory and mocks `run_checked` to return `completed(HEAD)`, verifying exact detection of same-size edits inside 1 second (`invalid_utf8.py`). `tests/test_git_ssh.py` (`L137-143`) unlinks the assigned SSH key and asserts that `local_only=True` sync invokes `run_checked` strictly once (`["rev-parse"]`) without requiring key validation.

## Goals / Non-Goals

**Goals:**
- Format Qwen3 asymmetric `signature` and `body` query instructions only for Qwen3 queries (`"qwen3"` in model name) and encode both in one batched HTTP call backed by a thread-safe 512-entry LRU cache that never caches degraded offline fallback vectors.
- Batch chunk encoding (`batch_size=64`) in `VectorStore.add_chunks` and `VectorStore.reembed_repo`, add bounded retry (`2` retries: `0.25s`, `0.75s`) on transient Ollama timeouts/`5xx` errors, and prevent mixed-dimension index corruption when an established non-fallback dimension exists.
- Accelerate incremental sync via a clean Git diff fast path (`git status --porcelain` strictly empty) and a racy-safe `(mtime, size)` fast path (`(now - st_mtime) > 1.0`) in `os.walk` with zero schema changes.

**Non-Goals:**
- No schema migrations to `vectors_v2.db` or `catalog.db` (`file_hashes` already stores `last_modified` and `size_bytes`, and `repositories` already stores `commit_hash`).
- No query-time instruction prefixing for document chunk embeddings (`signature`/`body` indexing texts stay raw) or for non-Qwen3 models.
- No changes to REST/CLI/MCP request/response shapes or SSH key management semantics.

## Decisions

### 1. Query Instruction Formatting & Dual-Query LRU Cache (`src/indexer/embeddings.py`)

- **`format_query_instruction(model: Optional[str], query: str, field_type: str) -> str`**:
  - When `"qwen3"` is in `(model or "").lower()`:
    - `"signature"` -> `"Instruct: Given a code search query, retrieve matching function signatures, symbol names, file paths, and docstrings\nQuery: " + query`
    - `"body"` -> `"Instruct: Given a code search query, retrieve matching source code implementations and logic\nQuery: " + query`
    - Any other `field_type` -> `"Instruct: Given a code search query, retrieve relevant code chunks\nQuery: " + query`
  - Otherwise returns raw `query` unchanged.
- **`BaseEmbeddingEngine.encode_query_dual(self, query: str) -> Tuple[List[float], List[float]]`**:
  - Default delegates to `(self.encode_text(query, field_type="signature"), self.encode_text(query, field_type="body"))` so `AdvancedSubwordNeuralEngine`, cloud engines, and `BaseEmbeddingEngine` test subclasses preserve exact behavior.
- **Shared LRU Cache & Single Batched Call on `OllamaEmbeddingEngine` and `UnslothEmbeddingEngine`**:
  - Extract a shared thread-safe `_DualQueryLRUCache` (or mixin `_CachedRemoteQueryMixin`) backed by `OrderedDict` (`maxsize=512`) and `threading.Lock()`, keyed by `(self.model, query)`.
  - On cache hit, `move_to_end(key)` and return fresh list copies `(list(sig), list(body))` so callers cannot mutate cached vectors.
  - On cache miss (outside the lock so concurrent searches do not serialize across network I/O), format `q_sig` and `q_body` via `format_query_instruction`, enter a thread-local query fallback context, and issue `self.encode_batch([q_sig, q_body], field_type="query")` as a single HTTP request.
  - Track via thread-local state whether `self._fallback.encode_text` ran during that call; only insert into the cache when both vectors are non-empty and degraded offline fallback was NOT used.
  - In `UnslothEmbeddingEngine.encode_batch`, sort returned `data` entries by `item.get("index")` when present and update `self._dim = len(embs[0])` and `self._dim_resolved = True` so batch-first workflows resolve dimension consistently with `encode_text`.
- *Alternative considered*: Putting the LRU cache on `BaseEmbeddingEngine` or caching unconditionally. Rejected because test engines (`FixedMapEmbeddingEngine`) mutate vector mappings between calls and caching offline 384-dim vectors would poison retrieval after Ollama recovers.

### 2. Transient Retries, Strict Mixed-Dimension Guard, and Batched Store Operations (`src/indexer/embeddings.py`, `src/indexer/vector_store.py`)

- **Transient HTTP Retries in `OllamaEmbeddingEngine`**:
  - Retry up to `2` times with `time.sleep` delays `(0.25, 0.75)` on transient errors: `TimeoutError`, `socket.timeout`, `http.client.HTTPException`, `ConnectionResetError`, `urllib.error.HTTPError` with `code >= 500 or code in (408, 429)`, and `urllib.error.URLError` wrapping a timeout.
  - Fail fast without sleeping on `ConnectionRefusedError` / `PermissionError` (offline daemon or sandboxed loopback) or HTTP `404` on `/api/embed` (triggers immediate `/api/embeddings` compatibility fallback).
  - When `/api/embed` batch retries exhaust for a non-404 error, do NOT fall back to `N` individual `encode_text` HTTP requests (which would amplify retries by batch size); either raise `RuntimeError` (strict mode) or delegate straight to `[self._fallback.encode_text(t, field_type) for t in texts]`.
- **Mixed-Dimension Corruption Guard (`strict: bool = False`)**:
  - `OllamaEmbeddingEngine.encode_text` and `encode_batch` accept `strict: bool = False`. Outside query-context (`encode_query_dual`), `enforce_strict = strict or (self._dim_resolved and self._dim != self._fallback.dimension)`. When `enforce_strict` is true and runtime calls fail after retries, raise `RuntimeError` instead of returning 384-dim offline fallback vectors; when `_dim_resolved` is false and `strict=False`, retain offline fallback so `test_embedding_lifecycle.py`, `test_e2e_rag.py`, and `test_repo_sync.py` stay intact.
  - `UnslothEmbeddingEngine.encode_text` / `encode_batch` similarly accept `strict: bool = False`, raising `RuntimeError` on failure when `strict=True`.
- **Engine Capability Detection & Batched `VectorStore` Operations**:
  - Use `_has_real_method(engine, name)` (`callable(getattr(type(engine), name, None)) or name in getattr(engine, "__dict__", {})`) so `StubVectorEngine` and unconfigured `MagicMock()` (`tests/test_advanced_indexing.py`) continue routing cleanly through `encode_text`. Use `inspect.signature` before forwarding `strict=True` so custom `BaseEmbeddingEngine` subclasses without `strict` never raise `TypeError`.
  - `VectorStore.search_vector`: calls `encode_query_dual(query)` when `_has_real_method(engine, "encode_query_dual")`, else calls `encode_text` twice.
  - `VectorStore.add_chunks(self, chunks: List[CodeChunk], batch_size: int = 64)`:
    - Determines an established non-fallback expectation from `self._dimension_provider()` (if present) and existing `chunk_vectors` dimensions scoped to the `repo_id`s being updated (never blocking cross-repo model switches before `ensure_dense_index_current` runs), plus `engine._dim_resolved`.
    - Encodes `sig_texts` and `body_texts` per `batch_size` slice using `encode_batch` (passing `strict=True` when supported and an established non-fallback dimension exists or once batch 0 resolves a non-fallback dimension), validates uniform non-empty vector dimensions across all chunks before opening the SQLite write transaction, and commits `chunks_meta` + `chunk_vectors` atomically before invalidating the Hamming cache.
  - `VectorStore.reembed_repo(self, repo_id: str, progress_callback=None, batch_size: int = 64)`:
    - Encodes each batch via `encode_batch` (passing `strict=True` when supported and a non-fallback dimension is established via `_dim_resolved`, `_dimension_provider`, or an earlier batch in the same `reembed_repo` pass), validates uniform non-empty dimensions across the batch and across batches of the pass, and commits before invalidating cache.
- *Alternative considered*: Checking `SELECT DISTINCT dim FROM chunk_vectors` globally across all repos in `add_chunks`. Rejected because `add_repository(..., auto_sync=True)` after changing `OLLAMA_EMBEDDING_MODEL` can legitimately index a new repo at a new dimension before `ensure_dense_index_current` re-embeds older repos.

### 3. Clean Git Diff & Racy-Safe `(mtime, size)` Incremental Scanning (`src/ingestion/repo_manager.py`, `src/service.py`)

- **Capture `previous_commit` in `MultiRepoRAGService._sync_repository_impl`**:
  - Capture `previous_commit = repo.commit_hash` before overwriting `repo.commit_hash = commit`, and call `self.repo_manager.scan_repository_files(repo, force=force, previous_commit=previous_commit)`. Because `save_repo(repo)` with `INDEXING` runs before `repo.commit_hash = commit` and final `save_repo(repo)` runs after `commit_file_hashes`, SQLite `repositories.commit_hash` always matches the committed `file_hashes` snapshot.
- **Clean Git Diff Fast Path in `RepoManager.scan_repository_files`**:
  - Load `previous_meta: Dict[str, Tuple[str, Optional[float], Optional[int]]]` (`sha256`, `last_modified`, `size_bytes`) from `file_hashes`.
  - Preconditions: `not force`, `repo.source_type == RepoSourceType.GIT`, `(root_path / ".git").exists()`, `previous_commit` and `repo.commit_hash` both match `^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$`, and `bool(previous_meta)`.
  - Execute local read-only Git commands (`status --porcelain` and `-c core.quotePath=false diff --name-status -z <prev> <curr>`) via `subprocess.run(..., cwd=str(root_path), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15, encoding="utf-8", errors="replace")` with `GIT_TERMINAL_PROMPT="0"`, `GIT_ALLOW_PROTOCOL=""`, `GIT_NO_LAZY_FETCH="1"`.
  - *Why `subprocess.run` instead of `self._git` or `run_checked`*: `self._git` binds and revalidates SSH key files (breaking `local_only=True` when an assigned key is missing), and `tests/test_git_ssh.py` (`L140`) asserts `run_checked` is called strictly once (`["rev-parse"]`) during `local_only=True` sync. Using `subprocess.run` directly honors SSH-key isolation, passes `test_git_ssh.py` and `test_repo_sync.py` (where synthetic `.git` dirs fail `git status` and fall back to `os.walk`), and accelerates real Git repositories.
  - Proceed ONLY when `status.returncode == 0` and `status.stdout == ""` (strict equality, ensuring mocked non-empty stdout like `HEAD` or dirty working trees always fall back to `os.walk`).
  - When `previous_commit == repo.commit_hash`: verify `previous_meta` paths against missing/non-file entries, `is_path_ignored`, and registered `protected_files.paths`/`identities` (using `resolve()` and `file_identity` without opening/reading unchanged files on disk) and return `([], {}, deleted_files)`.
  - When `previous_commit != repo.commit_hash`: parse `-z` NUL-delimited records (`A`, `M`, `T`, `D`, `R*`, `C*`; also handle tab-delimited fallback if needed). If `.gitignore` changed in the diff or any unexpected status appears, fall back to `os.walk`. Apply `is_path_ignored`, `protected_files.contains`, regular-file checks, and `MAX_FILE_SIZE_BYTES`, hashing only changed/added eligible files (and deleting previously tracked entries that became missing, ignored, protected, or oversized).
- **Racy-Safe `(mtime, size)` Fast Path in `os.walk`**:
  - Capture `now = time.time()` at the start of the `os.walk` pass.
  - After ignore, `protected_files.contains`, and `MAX_FILE_SIZE_BYTES` checks, if `not force` and `rel_path in previous_meta`, check `prev_mtime is not None`, `prev_size is not None`, `stat.st_size == prev_size`, `abs(stat.st_mtime - prev_mtime) < 1e-6`, and `(now - stat.st_mtime) > 1.0`. Only when all hold, reuse `sha256 = prev_sha` without opening or hashing the file.

## Risks / Trade-offs

- **Stale `.gitignore` rules on clean Git diff** → If `.gitignore` itself appears anywhere in `git diff --name-status`, immediately abort the diff fast path and fall back to `os.walk` so newly ignored or un-ignored untouched files are classified accurately.
- **Unquoted/non-ASCII paths in `git diff`** → Using `git -c core.quotePath=false diff --name-status -z` emits raw UTF-8 NUL-delimited paths, eliminating escaping bugs for spaces and Unicode filenames.
- **Mocked `git` or coarse filesystem timestamps** → Requiring `status.stdout == ""` guarantees any mocked `completed(HEAD)` output or dirty checkout falls back to `os.walk`, while `(now - stat.st_mtime) > 1.0` ensures same-size edits within the 1-second racy window (`tests/test_repo_sync.py:344`) are always re-hashed.
- **Query failure during transient runtime outage** → Because `encode_query_dual` keeps `strict=False` inside query context and refuses to cache fallback vectors, temporary Ollama outages degrade search cleanly to lexical BM25F rather than failing search requests or poisoning the query cache, whereas indexing (`add_chunks` / `reembed_repo`) fails loudly with `RuntimeError` whenever a non-fallback index dimension is established.
