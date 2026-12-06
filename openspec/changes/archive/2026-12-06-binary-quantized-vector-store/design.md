# Design: Binary-Quantized Vector Store (`float16` + 1-bit Hamming)

## Context

See `proposal.md` for motivation and problem diagnosis and `specs/hybrid-indexing/spec.md` for behavioral contracts. Currently `src/indexer/vector_store.py` persists all chunk metadata and dual vectors in a single SQLite table (`chunks_v2` in `vectors_v2.db`) with JSON-encoded float arrays (`sig_embedding_json`, `body_embedding_json`). Every `search_vector()` call executes `SELECT * FROM chunks_v2`, deserializing full chunk text and JSON float arrays for every row in scope before computing a Python generator dot product. Meanwhile, `VectorStore.__init__` accepts a lazy `dimension_provider` and must never invoke `self.embedding_engine.dimension` or load model state during construction (`TestLazyProbing` / `TestServiceLifecycleIntegration`).

## Goals / Non-Goals

**Goals:**
- Reduce `vectors_v2.db` vector storage footprint by >5x via L2-normalized IEEE 754 `float16` blobs plus packed 1-bit sign vectors using zero required external dependencies (pure Python stdlib `struct`, `math`, `heapq`, `sqlite3`, `threading`), with optional `numpy` acceleration when installed.
- Separate chunk metadata (`chunks_meta`) from dense binary vectors (`chunk_vectors`) so vector indexing, Stage 2 rescoring, and future MMR body-vector retrieval never touch source text payloads (`raw_content`, `enriched_content`).
- Accelerate dense search using a thread-safe lazy RAM Hamming cache + two-stage retrieval (Stage 1 coarse Hamming shortlist in RAM -> Stage 2 exact `float16` dot-product rescore -> final `limit` metadata hydration).
- Automatically migrate legacy `chunks_v2` databases non-destructively on initialization without re-embedding.

**Non-Goals:**
- Changing `HybridRetriever.search()` fusion weights, `MultiRepoRAGService` provenance tracking (`IndexProvenanceStore`), or `EmbeddingFactory` / `OllamaEmbeddingEngine` vector generation behavior.
- Adding Maximal Marginal Relevance (MMR) reranking to `HybridRetriever` in this change (only exposing `get_body_vectors()` as the building block).
- Requiring `numpy`, `faiss`, or C-extension dependencies at runtime.

## Decisions

### 1. Math Primitives, Optional `numpy` Hook, and Binary Packing Helpers (`src/indexer/vector_store.py`)

- **Exported `cosine_similarity(v1, v2)`**:
  Retain `cosine_similarity(v1, v2)` as a module-level export in `src/indexer/vector_store.py` using `math.sumprod` clamped to `[0.0, 1.0]`:
  ```python
  def cosine_similarity(v1: Sequence[float], v2: Sequence[float]) -> float:
      if not v1 or not v2 or len(v1) != len(v2):
          return 0.0
      return max(0.0, min(1.0, math.sumprod(v1, v2)))
  ```
  *Rationale*: Preserves exact compatibility with `tests/test_advanced_indexing.py` and external callers while upgrading the inner loop from a Python zip-generator to C-accelerated `math.sumprod` (available in the project's Python 3.14 runtime).

- **Optional accelerator hook**:
  ```python
  try:
      import numpy as _np
  except ImportError:
      _np = None
  ```
  *Rationale*: Keeps zero required external dependencies (`.venv` runs without `numpy`), while automatically accelerating Stage 2 dot products via `_np.dot(q_arr, _np.frombuffer(blob, dtype="<f2").astype(_np.float32))` when `numpy` is present.

- **Pure-stdlib packing and normalization helpers**:
  - `_l2_normalize(vec: Sequence[float]) -> Tuple[float, ...]`: Computes `norm = math.sqrt(math.sumprod(vec, vec))`; returns `(0.0,) * len(vec)` when `not vec` or `norm <= 0.0`, otherwise `tuple(v / norm for v in vec)`. Normalizing both stored vectors (inside `pack_f16`) and query vectors (inside `search_vector`) guarantees dot product equals true cosine similarity even for embedding engines or test doubles that emit unnormalized vectors (e.g., `StubVectorEngine` in `tests/test_embedding_lifecycle.py`).
  - `pack_f16(vec: Sequence[float]) -> bytes`: L2-normalizes via `_l2_normalize(vec)`, clamps each component to `[-65504.0, 65504.0]` (preventing IEEE 754 `float16` overflow), and packs little-endian binary16 floats via `struct.pack(f"<{len(normed)}e", *normed)`. Returns `b""` for an empty sequence.
  - `unpack_f16(blob: bytes) -> Tuple[float, ...]`: Unpacks `struct.unpack(f"<{len(blob) // 2}e", blob)` (returning `()` for empty bytes).
  - `pack_sign_bits(vec: Sequence[float]) -> bytes`: Packs `dim = len(vec)` sign bits into `bytearray((dim + 7) // 8)` in little-endian bit order: bit `i` is set (`buf[i >> 3] |= 1 << (i & 7)`) whenever `vec[i] >= 0.0`, else `0`. Unused tail bits stay `0`.
  - `bits_to_int(blob: bytes) -> int`: Converts packed sign bytes via `int.from_bytes(blob, "little")` so bit `i` of the returned Python `int` matches dimension `i` and `(q_int ^ doc_int).bit_count()` counts exact sign-bit mismatches across dimensions `0 .. dim - 1` (tail padding bits XOR to `0`).
  - *Alternative considered*: Quantizing to `int8` instead of IEEE 754 `float16`. Rejected because `float16` preserves sub-`1e-2` cosine fidelity (`~3e-4` typical error on unit vectors) with zero calibration/scale metadata per vector and native `struct` `'e'` / NumPy `'<f2'` support.

### 2. Two-Table SQLite Schema & Concurrency (`vectors_v2.db`)

- **Connection helper `_connect()`**:
  All database accesses use `sqlite3.connect(str(self.db_path), timeout=30.0)` with `PRAGMA busy_timeout=30000;` (matching `BM25LexicalStore` and `GraphStore`), and `_init_db()` configures `PRAGMA journal_mode=WAL;`.

- **Normalized schema**:
  - `chunks_meta`:
    ```sql
    CREATE TABLE IF NOT EXISTS chunks_meta (
        chunk_id TEXT PRIMARY KEY,
        repo_id TEXT NOT NULL,
        file_path TEXT NOT NULL,
        language TEXT NOT NULL,
        start_line INTEGER NOT NULL,
        end_line INTEGER NOT NULL,
        raw_content TEXT NOT NULL,
        enriched_content TEXT NOT NULL,
        symbol_name TEXT,
        chunk_type TEXT NOT NULL,
        parent_symbol TEXT,
        imports_json TEXT,
        docstring TEXT
    )
    ```
    Indexes:
    - `CREATE INDEX IF NOT EXISTS idx_chunks_meta_repo ON chunks_meta(repo_id)`
    - `CREATE INDEX IF NOT EXISTS idx_chunks_meta_file ON chunks_meta(repo_id, file_path)`
    - `CREATE INDEX IF NOT EXISTS idx_chunks_meta_symbol ON chunks_meta(symbol_name)`
  - `chunk_vectors`:
    ```sql
    CREATE TABLE IF NOT EXISTS chunk_vectors (
        chunk_id TEXT PRIMARY KEY,
        repo_id TEXT NOT NULL,
        dim INTEGER NOT NULL,
        sig_f16 BLOB NOT NULL,
        body_f16 BLOB NOT NULL,
        sig_bits BLOB NOT NULL,
        body_bits BLOB NOT NULL
    )
    ```
    Index:
    - `CREATE INDEX IF NOT EXISTS idx_chunk_vectors_repo ON chunk_vectors(repo_id)`

- **Storage footprint calculation**:
  For `dim = 384`, JSON dual vectors (`[0.123456, ...]`) consume roughly `~7,500–9,000` bytes per chunk; `chunk_vectors` stores `2 * 384 * 2 = 1,536` bytes for `sig_f16` + `body_f16` and `2 * 48 = 96` bytes for `sig_bits` + `body_bits` (`1,632` bytes total — ~5x–6x smaller, and >5x smaller on `dim = 1024` embeddings such as `qwen3-embedding:0.6b`).

### 3. Non-Destructive Automatic Schema Migration (`migrate_from_v2`)

- **Trigger in `_init_db()`**:
  After ensuring `chunks_meta` and `chunk_vectors` (and their indexes) exist, `_init_db()` checks:
  ```sql
  SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_v2'
  ```
  `self.migrate_from_v2()` is called **only** when `chunks_v2` exists.
- **Streaming batch migration `migrate_from_v2(self, batch_size: int = 500) -> int`**:
  1. Re-check `chunks_v2` existence; return `0` immediately if absent.
  2. Stream rows in batches of `batch_size` (`rowid > last_rowid ORDER BY rowid LIMIT ?`) from `chunks_v2` selecting explicit legacy columns (`rowid, chunk_id, repo_id, file_path, language, start_line, end_line, raw_content, enriched_content, symbol_name, chunk_type, parent_symbol, imports_json, docstring, sig_embedding_json, body_embedding_json`).
  3. For each row, decode `sig_vec = json.loads(sig_json)` and `body_vec = json.loads(body_json)` (handling empty arrays safely), compute `dim = len(sig_vec)`, pack `pack_f16` and `pack_sign_bits`, and batch-upsert into `chunks_meta` and `chunk_vectors` via `INSERT OR REPLACE`.
  4. Commit all migrated rows BEFORE dropping `chunks_v2`, then execute `DROP TABLE chunks_v2` and commit (ensuring interrupted migrations before drop leave `chunks_v2` intact and re-runnable without data loss).
  5. If `migrated_rows > 0`, execute `VACUUM` (outside any open transaction after `conn.commit()`) to reclaim legacy JSON text pages, and invalidate the Hamming cache.
  - *Alternative considered*: Loading all `chunks_v2` rows via `fetchall()` at once. Rejected because large legacy databases would spike memory during startup; keyset streaming on `rowid` bounds memory to `batch_size` rows at O(N) total scan cost.

### 4. Thread-Safe Lazy RAM Hamming Cache & Invalidation

- **Attributes initialized in `__init__`** (without opening `_cache_conn` or querying `chunk_vectors`):
  - `self._cache_lock = threading.RLock()`
  - `self._hamming_entries: Optional[List[Tuple[str, str, int, int, int]]] = None` — entries store `(chunk_id, repo_id, dim, sig_int, body_int)`
  - `self._cache_data_version: Optional[int] = None`
  - `self._cache_conn: Optional[sqlite3.Connection] = None`
  - *Important constraint*: `__init__` MUST NOT load `chunk_vectors` or touch `self.embedding_engine.dimension`, preserving zero-network/zero-model-load construction invariants (`test_service_construction_makes_no_model_request`).

- **Persistent cache reader & `PRAGMA data_version` semantics**:
  In SQLite, `PRAGMA data_version` is tracked per connection and only increments when *other* connections commit changes—a newly opened connection always begins at its baseline `data_version`. Therefore, `_get_hamming_entries()` lazily opens `self._cache_conn` on the first `search_vector()` call (with `timeout=30.0`, `check_same_thread=False`, `isolation_level=None`, and `PRAGMA busy_timeout=30000;`) under `self._cache_lock`:
  1. Query `dv = self._cache_conn.execute("PRAGMA data_version").fetchone()[0]`.
  2. If `self._hamming_entries is None or self._cache_data_version != dv`:
     Fetch `SELECT chunk_id, repo_id, dim, sig_bits, body_bits FROM chunk_vectors`, build a **new immutable list** of `(chunk_id, repo_id, dim, bits_to_int(sig_bits), bits_to_int(body_bits))`, and atomically swap `self._hamming_entries` and `self._cache_data_version = dv`.
  3. Return the snapshot list reference so Stage 1 scans outside `_cache_lock` never race with concurrent invalidation or reloads.
- **Explicit invalidation & lifecycle cleanup**:
  - `add_chunks`, `delete_repo_chunks`, `delete_file_chunks`, and `reembed_repo` (including on exception via `try ... finally` after committed batches) acquire `self._cache_lock` and reset `self._hamming_entries = None` and `self._cache_data_version = None` after committing SQLite changes.
  - Provide `close(self)` (closing `self._cache_conn` under `_cache_lock`) and `__del__(self)` cleanup, and call `vector_store.close()` in `MultiRepoRAGService.shutdown()` when present so Python 3.14 GC never emits `ResourceWarning: unclosed database` on ephemeral test stores or service instances.

### 5. Two-Stage `search_vector()` Pipeline

Signature preserved: `search_vector(self, query: str, repo_ids: Optional[List[str]] = None, limit: int = 15, sig_weight: float = 0.6) -> List[Tuple[CodeChunk, float]]`.

1. Guard `if limit <= 0: return []`.
2. Encode `query_sig_vec = self.embedding_engine.encode_text(query, field_type="signature")` and `query_body_vec = self.embedding_engine.encode_text(query, field_type="body")`. Guard `if not query_sig_vec or not query_body_vec or len(query_sig_vec) != len(query_body_vec): return []`.
3. **Stage 1 — Coarse Hamming shortlist in RAM**:
   - Precompute `dim = len(query_sig_vec)`, `q_sig_int = bits_to_int(pack_sign_bits(query_sig_vec))`, `q_body_int = bits_to_int(pack_sign_bits(query_body_vec))`, and `repo_filter = set(repo_ids) if repo_ids else None`.
   - Obtain `entries = self._get_hamming_entries()`.
   - Filter entries matching `(repo_filter is None or rid in repo_filter) and entry_dim == dim`. If empty, return `[]`.
   - Let `candidate_pool = max(250, limit * 10)`.
   - If `len(filtered) <= candidate_pool`: keep all `chunk_id`s (`shortlist_ids = [e[0] for e in filtered]`) with zero Hamming pruning.
   - Else: score each filtered entry by weighted sign-bit agreement:
     ```python
     body_weight = 1.0 - sig_weight
     # agreement in [0.0, 1.0]
     score = 1.0 - (
         sig_weight * (q_sig_int ^ sig_int).bit_count()
         + body_weight * (q_body_int ^ body_int).bit_count()
     ) / dim
     ```
     and select top `candidate_pool` IDs via `heapq.nlargest(candidate_pool, ...)`.
4. **Stage 2 — Exact `float16` rescoring & top-`limit` metadata hydration**:
   - Normalize `q_sig_norm = _l2_normalize(query_sig_vec)` and `q_body_norm = _l2_normalize(query_body_vec)` (preconverting `_np.asarray(..., dtype=_np.float32)` once when `_np is not None`).
   - Fetch `(chunk_id, sig_f16, body_f16)` from `chunk_vectors` ONLY for `shortlist_ids`, chunked into `IN (...)` batches of `<= 500` IDs to stay well below SQLite's bind-parameter ceiling.
   - Compute exact clamped cosine similarity per arm:
     - With `_np`: `dot = float(_np.dot(q_arr, _np.frombuffer(blob, dtype="<f2").astype(_np.float32)))`
     - Pure stdlib: `dot = math.sumprod(q_norm, unpack_f16(blob))`
     - Clamp each arm individually: `sim_sig = max(0.0, min(1.0, dot_sig))`, `sim_body = max(0.0, min(1.0, dot_body))`.
   - Compute `composite_sim = (sig_weight * sim_sig) + ((1.0 - sig_weight) * sim_body)`.
   - Filter `composite_sim > 0.05`, sort descending by `composite_sim`, and slice `top_scored = scored[:limit]`. If empty, return `[]`.
   - Fetch explicit 13 metadata columns from `chunks_meta` ONLY for `[cid for cid, _ in top_scored]` (also chunked `<= 500`), hydrate `CodeChunk` instances, and emit `[(chunk_by_id[cid], score) for cid, score in top_scored if cid in chunk_by_id]`.

### 6. Atomic Cross-Table Operations & `get_body_vectors()`

- **Atomic writes/deletes**:
  - `add_chunks(chunks)`: Encode vectors up front, then execute `INSERT OR REPLACE INTO chunks_meta (...)` and `INSERT OR REPLACE INTO chunk_vectors (...)` within a single SQLite transaction before `conn.commit()`, then invalidate cache.
  - `delete_repo_chunks(repo_id)`: Single transaction deleting from `chunk_vectors` and `chunks_meta` where `repo_id = ?`, then `conn.commit()`, then invalidate cache.
  - `delete_file_chunks(repo_id, file_path)`: Single transaction reading `SELECT chunk_id FROM chunks_meta WHERE repo_id = ? AND file_path = ?`, deleting matching IDs from `chunk_vectors` (`WHERE chunk_id IN (SELECT chunk_id FROM chunks_meta WHERE repo_id = ? AND file_path = ?)` or chunked `<= 500` IDs) and deleting from `chunks_meta`, then `conn.commit()`, then invalidate cache.
  - `reembed_repo(repo_id, progress_callback=None, batch_size=64)`: Read `chunk_id` list from `chunks_meta WHERE repo_id = ?`; process batches (`<= batch_size`, with `IN` sub-batches `<= 500`), hydrate `CodeChunk` from `chunks_meta`, re-encode using `_extract_signature_text` and `_extract_body_text`, `INSERT OR REPLACE INTO chunk_vectors (...)` (handling both vector updates and dimension changes such as `4 -> 8`), commit each batch, invalidate cache (also guarded by `finally:` so partial progress invalidates cache), and invoke `progress_callback` identically to existing behavior.
- **Metadata & vector helpers**:
  - `get_chunk(chunk_id)`: Queries `chunks_meta` with explicit 13 columns (never touching `chunk_vectors`).
  - `count_chunks(repo_id=None)`: Queries `COUNT(*)` on `chunks_meta`.
  - `list_indexed_repo_ids()`: Queries `SELECT DISTINCT repo_id FROM chunk_vectors` (matching its docstring `"Repositories that currently have dense vectors stored"` and using `idx_chunk_vectors_repo`).
  - `list_indexed_files()`: Queries `SELECT DISTINCT repo_id, file_path FROM chunks_meta`.
  - `get_body_vectors(self, chunk_ids: List[str]) -> Dict[str, Tuple[float, ...]]`: Deduplicates `chunk_ids`, queries `SELECT chunk_id, body_f16 FROM chunk_vectors WHERE chunk_id IN (...)` in `<= 500` batches, and returns `{chunk_id: unpack_f16(blob)}` for future MMR diversity reranking.

## Risks / Trade-offs

- **1-bit sign quantization recall on near-orthogonal or non-centered distributions** → Mitigation: Stage 1 oversamples `max(250, limit * 10)` candidates (at least 250 vectors, and 10x `limit` for large requests) before exact `float16` dot-product rescoring, avoiding Hamming pruning entirely when `filtered <= 250`.
- **SQLite `PRAGMA data_version` requires a persistent connection to detect external commits** → Mitigation: Hold a lazy persistent `_cache_conn` guarded by `self._cache_lock` with `check_same_thread=False`, `isolation_level=None`, and deterministic cleanup in `close()` / `__del__()`.
- **Migration interrupted mid-run on large legacy `chunks_v2` DB** → Mitigation: Stream batches with `INSERT OR REPLACE` and `DROP TABLE chunks_v2` only after all batches commit, so an aborted run leaves `chunks_v2` intact and resumes cleanly on next startup.
- **Python standard-library version requirement (`math.sumprod`, `int.bit_count`)** → Mitigation: Project `.venv` runs Python 3.14.4 (`math.sumprod` added in 3.12, `int.bit_count` in 3.10); tests and tooling invoke `.venv/bin/python` rather than macOS system Python 3.9.

## Migration Plan

1. On `VectorStore._init_db()`, create `chunks_meta`, `chunk_vectors`, and their indexes idempotently.
2. Detect legacy `chunks_v2` via `sqlite_master`; if present, execute `self.migrate_from_v2(batch_size=500)` automatically before serving queries, then drop `chunks_v2` and run `VACUUM` if any rows migrated.
3. No manual CLI step or re-embedding is required for existing `vectors_v2.db` deployments; rollback is unnecessary because migration preserves identical chunk metadata and float16-accurate dual vectors.
