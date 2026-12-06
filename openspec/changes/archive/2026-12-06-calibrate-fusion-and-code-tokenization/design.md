# Design: Calibrated Fusion Scoring, Code Tokenization, and Symbol Graph Lookup

## Context

See `proposal.md` for motivation and problem diagnosis. Current RRF rank scores sit in `[0.014, 0.030]` (`k = 60`, `dense_weight = 1.0`, `sparse_weight = 0.85`), yet legacy heuristics inject `+0.020` unanchored substring boosts and up to `+0.08` `LIKE '%...%'` graph centrality bonuses. Meanwhile, shallow per-arm candidate fetching (`top_k_int * 3 = 24`), broken pre-lowercased regex splitting in both BM25F and the offline neural subword engine, missing `repo_id`/`file_path` fields, and `GraphStore`/`MultiRepoRAGService` SQLite and lookup gaps compound ranking and symbol-lookup degradation.

## Goals / Non-Goals

**Goals:**
- Calibrate symbol-match and graph-centrality bonuses inside the natural RRF scale (`<= 0.010` symbol, `<= 0.006` centrality) and widen candidate pools (`max(60, top_k_int * 8)`) before path-class demotion.
- Eliminate query-time `LIKE '%...%'` full-table scans on `call_edges` by precomputing exact-match centrality on `symbols` during sync, while retaining an indexed exact-match fallback for edge-only callers.
- Align camelCase/PascalCase/snake_case/digit tokenization between BM25F (`BM25LexicalStore`) and offline embeddings (`AdvancedSubwordNeuralEngine`), and index `repo_id`/`file_path` in both lexical and dense stores.
- Support qualified `ClassName.method` and partial symbol lookup, unscoped callee resolution, and WAL/`busy_timeout=30000` SQLite concurrency across `GraphStore` and `BM25LexicalStore`.
- Preserve 100% compatibility with existing tests, including `TestClassPenaltyDemotion` (`tests/test_hybrid_retriever.py`), `test_advanced_indexing.py`, and `test_symbol_graph.py`.

**Non-Goals:**
- Adding query-time multi-hop graph expansion or changing `SymbolExtractor` AST/regex parsing rules.
- Altering path-classifier rules or class penalty weights (`test=0.65`, `fixture=0.5`, `noise=0.4`, `source=1.0`).
- Modifying `context-fusion-reranking.md` legacy documentation outside the OpenSpec capability specs (`retrieval-quality`, `hybrid-indexing`, `symbol-graph-retrieval`).

## Decisions

### 1. Calibrated Fusion Boosts, Deep Candidate Pool, and `top_k_int` Slicing (`src/retriever/hybrid_retriever.py`)
- **Deep candidate pool**: Set `candidate_limit = max(60, top_k_int * 8)` and pass `limit=candidate_limit` to both `vector_store.search_vector` and `lexical_store.search_bm25` (up from `top_k_int * 3`).
  - *Rationale*: When test/fixture chunks dominate the top 24 raw results of an arm, `top_k_int * 3` prevents relevant source chunks at ranks 25–60 from entering RRF fusion at all. Raising the floor to 60 and scaling `8x` ensures penalized source chunks enter the fusion pool before final truncation.
  - *Alternative considered*: Filtering out test chunks inside `VectorStore`/`LexicalStore` queries. Rejected because `retrieval-quality` mandates soft score demotion rather than hard filtering so strongly relevant test chunks can still surface.
- **Token-boundary symbol boost**: Replace `if sym_lower in q_lower or q_lower in sym_lower: rrf += 0.020` with:
  ```python
  sym_name = chunk.symbol_name
  q_lower = query.lower()
  q_stripped = q_lower.strip()
  sym_lower = sym_name.lower()
  if q_stripped == sym_lower:
      rrf += 0.010
  else:
      q_words = set(re.findall(r"[a-z0-9_]+", q_lower))
      is_distinctive = (
          "_" in sym_lower
          or any(c.isupper() for c in sym_name[1:])
          or len(sym_lower) >= 6
      )
      if sym_lower in q_words and is_distinctive:
          rrf += 0.008
  ```
  - *Rationale*: Prevents short/generic symbols (`id`, `get`, `run`) from hijacking multi-word queries while rewarding exact identifier queries (`+0.010`) and whole-token mentions of compound or distinctive identifiers (`+0.008`). Importantly, `"create catalog"` produces `q_words = {"create", "catalog"}` and `q_stripped = "create catalog"`, which does NOT boost `create_catalog`, `CreateCatalog`, or `ExampleCreateCatalog` — keeping `TestClassPenaltyDemotion` exact-ratio assertions intact.
- **Defensive centrality cap & validated slice**: Clamp `rrf += min(0.006, max(0.0, centrality))` in the fusion loop (guarding against mocked or legacy values), and slice `sorted_chunks` with `[:top_k_int]` instead of `[:top_k]` so string/non-positive/None `top_k` inputs obey the validated limit.

### 2. SQLite Concurrency, Precomputed Exact Centrality, and Tiered Symbol Lookup (`src/indexer/graph_store.py`, `src/service.py`)
- **WAL & Busy Timeout**: Add a `_connect(self)` helper on `GraphStore` using `sqlite3.connect(str(self.db_path), timeout=30.0)` and executing `PRAGMA busy_timeout=30000;`, plus `PRAGMA journal_mode=WAL;` in `_init_db()` (matching `VectorStore`). Note: SQLite `busy_timeout` is per-connection, whereas `journal_mode=WAL` persists on the database file.
- **Idempotent `centrality_score` migration**: In `_init_db()`, declare `centrality_score REAL DEFAULT 0.0` in `CREATE TABLE IF NOT EXISTS symbols (...)` and inspect `PRAGMA table_info(symbols)`; if `centrality_score` is absent, execute `ALTER TABLE symbols ADD COLUMN centrality_score REAL DEFAULT 0.0`.
  - *Important detail*: Update `get_symbol_definition()` queries to select the explicit 9 `Symbol` columns (`symbol_id, repo_id, name, kind, file_path, line_number, signature, docstring, parent_symbol`) rather than `SELECT *`, preventing positional index assumptions from breaking if `centrality_score` is appended via `ALTER TABLE`.
- **Precomputed exact-match `recompute_centrality()`**:
  - Reset or update `centrality_score` for every row in `symbols` by matching `call_edges` where `e.target_symbol = s.name` OR (`s.parent_symbol IS NOT NULL AND s.parent_symbol != '' AND e.target_symbol = s.parent_symbol || '.' || s.name`). Never use `LIKE '%...%'`.
  - Aggregate `total_calls = COUNT(*)` and `distinct_external_repos = COUNT(DISTINCT CASE WHEN e.source_repo != s.repo_id THEN e.source_repo END)`.
  - Compute `cross_mult = 1.6 if distinct_external_repos > 0 else 1.0` and `score = min(0.006, math.log(1.0 + total_calls) * 0.0015 * cross_mult)` (and `0.0` when `total_calls == 0`, clearing stale scores after deletes).
  - *Calibration check*: With 2 external calls, `ln(3) * 0.0015 * 1.6 ≈ 0.00264`; reaches `0.006` cap around 12 external calls (`ln(13) * 0.0024 ≈ 0.00616 -> 0.006`) or 54 internal calls (`ln(55) * 0.0015 ≈ 0.00601 -> 0.006`).
- **Fast `get_symbol_centrality()` with edge-only fallback**:
  1. Query `symbols.centrality_score` first (`SELECT MAX(centrality_score)` matching `name = ?` and `repo_id = ?` when `owning_repo` is given, or qualified `parent_symbol = ? AND name = ?` when `.` is present). If a symbol row exists (`row is not None`), return `min(0.006, max(0.0, float(row[0] or 0.0)))`.
  2. If no symbol definition row exists (e.g., edge-only test fixtures or unresolved external targets), fall back to `SELECT source_repo, COUNT(*) FROM call_edges WHERE target_symbol = ? GROUP BY source_repo` (uses `idx_edge_target`), compute `distinct_external = sum(1 for r in rows if r[0] != owning_repo)` when `owning_repo` is set (else `len(rows) > 1`), and apply the identical `min(0.006, math.log(1.0 + total_calls) * 0.0015 * cross_mult)` formula.
- **Tiered `get_symbol_definition()`**:
  1. **Tier 1 (Exact)**: `WHERE name = ?` (plus `AND repo_id = ?` if provided). Return immediately if non-empty.
  2. **Tier 2 (Qualified `ClassName.method`)**: If `'.'` in `name`, split `parent_part, member_part = name.rsplit('.', 1)` and query `WHERE parent_symbol = ? AND name = ?` (plus `AND repo_id = ?` if provided). Return immediately if non-empty.
  3. **Tier 3 (Case-insensitive partial, `LIMIT 25`)**: Escape `%`, `_`, and `\` in `name.lower()` for `LIKE ... ESCAPE '\'` and query `WHERE LOWER(name) LIKE ? ESCAPE '\'` (or matching `LOWER(COALESCE(parent_symbol, '') || '.' || name)`) scoped by `repo_id` when provided, `LIMIT 25`.
- **Optional `repo_id` in `get_callees()` & `MultiRepoRAGService` integration**:
  - Change `GraphStore.get_callees(self, source_symbol: str, repo_id: Optional[str] = None)`: when `repo_id` is `None`, query `WHERE source_symbol = ?` instead of requiring `source_repo = ?`.
  - In `src/service.py` `_sync_repository_impl`: call `self.graph_store.recompute_centrality()` before recording final `repo` stats whenever `all_symbols or all_edges or deleted_files or modified_files` is non-empty (and also call `self.graph_store.recompute_centrality()` in `delete_repository()` after `delete_repo_data(repo_id)` so deleted callers do not leave stale cross-repo centrality).
  - In `src/service.py` `get_symbol_info(symbol_name, repo_id=None)`:
    - When `repo_id` is provided: `callees = self.graph_store.get_callees(symbol_name, repo_id)` (and if empty and `defs` resolved a qualified `ClassName.method` to `d.name`, check `get_callees(d.name, d.repo_id)`).
    - When `repo_id` is omitted (`None`): if `defs` is non-empty, iterate unique `(d.name, d.repo_id)` pairs from `defs`, gather `self.graph_store.get_callees(d.name, d.repo_id)`, and deduplicate callee records (preserving order via key `(d.repo_id, c["target_symbol"], c["target_repo"], c["target_file"], c["edge_type"], c["line_number"])`); if `defs` is empty, fall back to `self.graph_store.get_callees(symbol_name, None)`.

### 3. Case-Preserving Tokenization & Path Indexing (`src/indexer/lexical_store.py`, `src/indexer/embeddings.py`, `src/indexer/vector_store.py`)
- **Unified case-preserving subword regex**:
  Both `BM25LexicalStore.tokenize_code` and `AdvancedSubwordNeuralEngine._tokenize_with_syntax_weights` currently lowercase text *before* splitting subwords, breaking camelCase and PascalCase decomposition. Both will run:
  ```python
  subparts = re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+", word)
  ```
  on the original-cased `word` *before* lowercasing.
  - `BM25LexicalStore.tokenize_code(text)`: `words = re.findall(r"[A-Za-z0-9_]+", text)`; append `w.lower()`, and if `len(subparts) > 1`, extend with `[s.lower() for s in subparts]`.
  - `AdvancedSubwordNeuralEngine._tokenize_with_syntax_weights(text, field_type)`: preserve existing `word.isupper()` / internal uppercase syntax weights on original `word`, append `(word_lower, weight)`, compute `subparts` on `word` before lowercasing, and if `len(subparts) > 1`, emit `(sub.lower(), weight * 1.3)`.
  - *Note*: Acronym+Word splitting (`HTTPServer` -> `['HTTP', 'Server']` -> `['http', 'server']`, `getUserProfile` -> `['get', 'User', 'Profile']`, `OAuth2Client` -> `['O', 'Auth', '2', 'Client']`) is identical in both engines.
- **BM25F `path` field & WAL/migration (`src/indexer/lexical_store.py`)**:
  - Add `_connect()` with `timeout=30.0` + `PRAGMA busy_timeout=30000;` and set `PRAGMA journal_mode=WAL;` in `_init_db()`.
  - Extend `FIELD_WEIGHTS["path"] = 3.0` and `FIELD_B_PARAMS["path"] = 0.5`.
  - Update `chunk_field_lengths` (`len_path INTEGER DEFAULT 0`) and `bm25f_index` (`tf_path INTEGER DEFAULT 0`), migrating existing `bm25f_v2.db` via `PRAGMA table_info(...)` + `ALTER TABLE ... ADD COLUMN ... DEFAULT 0`.
  - In `add_chunks()`: build `path_text = f"{chunk.repo_id} {chunk.file_path}".replace("/", " ").replace("\\", " ").replace("-", " ").replace(".", " ")`, tokenize with `self.tokenize_code(path_text)`, include `path_tokens` in length/TF aggregation and `INSERT OR REPLACE` statements.
  - In `search_bm25()`: select `AVG(len_path)` (falling back with `max(1.0, row[5] or 4.0)` so pre-migration `0` values never trigger zero division), select `tf_path` and `len_path`, and include `tfe_path` in `total_tfe`.
- **Dual-vector path context (`src/indexer/vector_store.py`)**:
  - Prepend `f"repo: {chunk.repo_id}"` and `f"file: {chunk.file_path}"` in `_extract_signature_text(chunk)` (alongside `symbol:`, `scope:`, `kind:`, `doc:`, `imports:`, `first_lines`).
  - Add `_extract_body_text(self, chunk: CodeChunk) -> str` returning `f"repo: {chunk.repo_id} | file: {chunk.file_path}\n{chunk.raw_content}"` and call it in both `add_chunks()` and `reembed_repo()`.

## Risks / Trade-offs

- **Existing indexes do not retroactively gain `path` tokens or `repo/file` vector prefixes until re-synced/re-embedded** → Mitigation: Schema migrations default `len_path = 0`, `tf_path = 0`, and `centrality_score = 0.0` idempotently without breaking queries (`avg_lens["path"] >= 1.0`), and `reembed_repo` automatically picks up `_extract_body_text` and updated `_extract_signature_text`. Operators can run force sync or re-indexing to refresh existing repos.
- **`TestClassPenaltyDemotion` relies on `"create catalog"` NOT triggering symbol boost on `create_catalog` or `CreateCatalog`** → Mitigation: Token-boundary matching explicitly checks `q_stripped == sym_lower` or `sym_lower in q_words`, leaving multi-word queries (`"create catalog"`) unboosted so RRF + class penalty ratios remain exact.
- **Qualified `ClassName.method` lookup vs `call_edges.source_symbol`** → Mitigation: `SymbolExtractor` records `source_symbol` as the unqualified function/method name (`verify_token`), so resolving `defs` first in `get_symbol_info()` and passing `(d.name, d.repo_id)` to `get_callees()` seamlessly resolves callees even when the caller queries `AuthService.verify_token`.
- **SQLite `INSERT OR REPLACE` on `symbols` resets `centrality_score` to `0.0`** → Mitigation: `_sync_repository_impl` calls `recompute_centrality()` at the end of sync whenever symbols/edges change or files are modified/deleted, keeping persisted scores current.
