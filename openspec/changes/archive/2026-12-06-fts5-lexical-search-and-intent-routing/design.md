# Design

## Context

See `proposal.md` for motivation and `specs/hybrid-indexing/spec.md` and `specs/retrieval-quality/spec.md` for behavioral contracts.

Key codebase constraints:
- `BM25LexicalStore` must preserve `bm25f_v2.db` as its database filename, preserve `FIELD_WEIGHTS` and `FIELD_B_PARAMS` module exports (`FIELD_WEIGHTS["path"] == 3.0`, `FIELD_B_PARAMS["path"] == 0.5`), and preserve public method signatures (`__init__`, `tokenize_code`, `add_chunks`, `delete_repo_chunks`, `delete_file_chunks`, `search_bm25`) used by `src/service.py` and existing tests.
- `tests/test_repo_sync.py:snapshot()` runs `SELECT * FROM "<table>"` across all SQLite tables in `bm25f_v2.db`.
- `tests/test_hybrid_retriever.py` uses `"create catalog"` in `TestClassPenaltyDemotion` (asserting `0.65x` test demotion against equal dense/sparse base RRF) and mocks `lexical_store.search_bm25` without a `field_weights` parameter on baseline calls.
- Zero new runtime dependencies; pure Python standard library + SQLite FTS5.

## Goals / Non-Goals

**Goals:**
- Replace custom Python BM25F inverted-index tables in `src/indexer/lexical_store.py` with a standard content-storing SQLite FTS5 virtual table (`chunks_fts`) and mapping table (`fts_chunk_map`), with clean legacy table cleanup in `_init_db()`.
- Support native `bm25(chunks_fts, w0, w1, w2, w3, w4)` scoring, optional runtime `field_weights`, and safe FTS5 `MATCH` query building preserving quoted phrases and sanitizing code punctuation/operators.
- Add `src/retriever/query_intent.py` (`QueryIntent`, `IntentProfile`, `classify_query_intent`) using sub-millisecond regex heuristics.
- Integrate intent-aware dense/sparse weights, `sig_weight`, conditional `field_weights`, and test/fixture penalty overrides into `HybridRetriever.search()`.

**Non-Goals:**
- Re-constructing FTS5 token sequences from legacy `bm25f_index` term-frequency counters (token order is absent in legacy tables; legacy tables are dropped on `_init_db()`).
- Changing `VectorStore` storage layout or introducing LLM/cross-encoder re-ranking.
- Automatically altering `service.py` scope expansion (`suggested_expand` is exposed on `IntentProfile` for downstream callers).

## Decisions

### D1: Standard Content-Storing FTS5 Schema (`chunks_fts`) and `fts_chunk_map`
- **Choice**: Use a standard content-storing FTS5 virtual table paired with a `fts_chunk_map` lookup table inside `bm25f_v2.db` under WAL mode (`PRAGMA journal_mode=WAL;`) and `PRAGMA busy_timeout=30000;` (`timeout=30.0`):
  ```sql
  CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
      symbol_tokens,
      signature_tokens,
      path_tokens,
      docstring_tokens,
      body_tokens,
      repo_id UNINDEXED,
      chunk_id UNINDEXED,
      tokenize = "unicode61 tokenchars '_'"
  );

  CREATE TABLE IF NOT EXISTS fts_chunk_map (
      chunk_id TEXT PRIMARY KEY,
      repo_id TEXT NOT NULL,
      fts_rowid INTEGER NOT NULL
  );
  CREATE INDEX IF NOT EXISTS idx_fts_chunk_map_repo ON fts_chunk_map(repo_id);
  ```
- **SQLite FTS5 Quoting Detail (verified against SQLite 3.53/3.54)**: The `tokenize` option MUST use `tokenize = "unicode61 tokenchars '_'"` (double outer quotes, single inner quotes) or escaped single quotes `'unicode61 tokenchars ''_'''`; using `'unicode61 tokenchars "_"'` raises `sqlite3.OperationalError: parse error in tokenize directive`.
- **Legacy Migration**: During `_init_db()`, idempotently drop legacy tables and indexes if present (`DROP TABLE IF EXISTS bm25f_index; DROP TABLE IF EXISTS chunk_field_lengths;`).
- **Rationale & Alternatives**:
  - Contentless FTS5 (`content=''`) was rejected because `test_repo_sync.py:snapshot()` executes `SELECT * FROM "chunks_fts"`, which fails on contentless FTS5 tables (`cannot read from a contentless fts5 table`), and storing content allows single-query `matched_terms` inspection.
  - External-content FTS5 (`content=chunks_meta`) was rejected because chunk metadata resides in a separate SQLite file (`vectors_v2.db`).

### D2: Chunk Lifecycle, Batched Deletions, and Safe `MATCH` Query Builder
- **Field Extraction & Replacement**:
  - `tokenize_code()` keeps its existing regex and camelCase/PascalCase/acronym/digit splitting behavior before lowercasing.
  - `add_chunks(chunks)` computes space-joined `tokenize_code()` strings across the 5 indexed columns: `symbol_name`, first 3 lines of `raw_content` (signature), `f"{chunk.repo_id} {chunk.file_path}"` with `/`, `\`, `-`, `.` normalized to spaces (`path`), `docstring`, and `raw_content` (`body`).
  - Before inserting a chunk, `add_chunks` checks `fts_chunk_map` for an existing `fts_rowid` for `chunk.chunk_id`; if found, it deletes the old `chunks_fts` row (`WHERE rowid = ?`) and `fts_chunk_map` row before inserting the new row and storing `cursor.lastrowid` in `fts_chunk_map`.
  - `delete_repo_chunks(repo_id)` and `delete_file_chunks(repo_id, chunk_ids)` resolve `fts_rowid` values via `fts_chunk_map` and batch `IN (...)` deletions in chunks of `_SQL_IN_BATCH = 500` to stay safely below SQLite's bind-variable limit.
- **Weights & `search_bm25` Signature**:
  - Signature: `search_bm25(self, query: str, repo_ids: Optional[List[str]] = None, limit: int = 15, field_weights: Optional[Dict[str, float]] = None) -> List[Tuple[str, float, List[str]]]`
  - `FIELD_WEIGHTS = {"symbol": 4.5, "signature": 2.5, "path": 3.0, "docstring": 2.0, "body": 1.0}` (retaining `FIELD_B_PARAMS` at module scope for backward compatibility with existing imports/tests).
  - Caller `field_weights` overrides merge onto a copy of `FIELD_WEIGHTS` and bind into `bm25(chunks_fts, w_sym, w_sig, w_path, w_doc, w_body)`.
  - Return `(chunk_id, -bm25_score, matched_terms)` ordered by `bm25_score ASC` (`LIMIT ?`). SQLite FTS5 natively clamps IDF to a small positive floor when `n >= N/2` (verified on 1- and 2-document indexes), preserving positive scores and symbol-over-body ordering in `test_bm25f_field_weighting`.
  - `matched_terms` is derived directly from the selected tokenized columns for the returned rows, avoiding secondary SQL queries.
- **Safe `MATCH` Query Builder**:
  - Extract balanced quoted segments (`r'"([^"]*)"'`) sequentially:
    - Unquoted text between quotes is tokenized via `tokenize_code()`, wrapping each token in double quotes (`f'"{tok}"'`).
    - Quoted segments are tokenized via `tokenize_code()` and emitted as a single FTS5 phrase (`'"' + " ".join(phrase_tokens) + '"'`) when non-empty.
  - Deduplicate clauses preserving order and join with `" OR "`. If empty (e.g., `""`, `"::()/-"`, `'""'`), return `[]` without querying SQLite.
  - Double-quoting every unquoted token neutralizes FTS5 syntax operators (`AND`, `OR`, `NOT`, `NEAR`), column filters (`:`), prefix `*`, boost `^`, and code punctuation (`::`, `()`, `/`, `-`, unbalanced `"`).

### D3: Query-Intent Classification (`src/retriever/query_intent.py`)
- **Types**:
  - `QueryIntent(str, Enum)`: `DEFAULT`, `EXACT_IDENTIFIER`, `CONCEPTUAL`, `TEST_LOOKUP`, `INFRA_SCHEMA`.
  - `IntentProfile` frozen dataclass: `(intent, dense_weight_mult, sparse_weight_mult, sig_weight, path_weight, override_test_penalty, override_fixture_penalty, suggested_expand)`.
- **Precedence & Regex Heuristics (`<0.1 ms` pre-compiled regexes)**:
  1. `TEST_LOOKUP`: `\b(tests?|testing|unittest|pytest|specs?|fixtures?|testdata|mocks?|mocking|stubs?|snapshots?|benchmarks?|conftest)\b`, `\btest_[A-Za-z0-9_]+\b`, `\b[A-Za-z0-9_]+_test\b`, `\b[A-Z][A-Za-z0-9]*Tests?\b`, or `\.(test|spec)\.[jt]sx?\b`.
     - Profile: `dense_weight_mult=1.0`, `sparse_weight_mult=1.15`, `sig_weight=0.6`, `path_weight=4.0`, `override_test_penalty=1.0`, `override_fixture_penalty=1.0`, `suggested_expand=None`.
  2. `INFRA_SCHEMA`: `\b(dockerfile|docker|compose|kubernetes|k8s|helm|terraform|yaml|yml|toml|json|sql|schema|schemas|migration|migrations|alembic|protobuf|proto|openapi|swagger|graphql|ci|workflow|workflows|github|actions|nginx|env|config|configs|makefile|pyproject|package\.json|requirements\.txt)\b` or `\.(sql|proto|ya?ml|toml|tf|hcl|graphql|json|sh|env)\b`.
     - Profile: `dense_weight_mult=0.85`, `sparse_weight_mult=1.25`, `sig_weight=0.4`, `path_weight=4.5`, `override_test_penalty=None`, `override_fixture_penalty=None`, `suggested_expand=None`.
  3. `EXACT_IDENTIFIER`: camelCase/PascalCase (`[a-z][A-Z]` or `[A-Z]{2,}[a-z]`), snake_case/dunder (`[A-Za-z0-9]_[A-Za-z0-9_]*` or `_[A-Za-z0-9]+`), scope/member syntax (`::`, `->`, `[A-Za-z_]\w*\.[A-Za-z_]\w*`), or file paths (`[A-Za-z0-9_-]+/[A-Za-z0-9_./-]+`).
     - Profile: `dense_weight_mult=0.75`, `sparse_weight_mult=1.4`, `sig_weight=0.75`, `path_weight=4.0 if ("/" in query or "." in query) else 3.0`, `override_test_penalty=None`, `override_fixture_penalty=None`, `suggested_expand="both"`.
  4. `CONCEPTUAL`: leading question/explanation words (`^(?:how|why|what|where|when|which|explain|describe|overview|understand)\b`), conceptual keywords (`\b(?:how\s+to|how\s+does|how\s+do|architecture|workflow|design\s+pattern|mechanism|pipeline|lifecycle|overview|works?|implemented)\b`), trailing `?`, or `>= 4` plain whitespace-separated words.
     - Profile: `dense_weight_mult=1.3`, `sparse_weight_mult=0.75`, `sig_weight=0.45`, `path_weight=3.0`, `override_test_penalty=None`, `override_fixture_penalty=None`, `suggested_expand="upstream"`.
  5. `DEFAULT`: fallback for plain 1–3 word queries (specifically keeping `"create catalog"`, `"get user id"`, `"something unrelated"`, `"service handler"`, `"  GETUSERPROFILE  "` as `DEFAULT`).
     - Profile: `dense_weight_mult=1.0`, `sparse_weight_mult=1.0`, `sig_weight=0.6`, `path_weight=3.0`, `override_test_penalty=None`, `override_fixture_penalty=None`, `suggested_expand=None`.

### D4: Adaptive Weighting in `HybridRetriever.search()`
- Call `profile = classify_query_intent(query)` at the start of `HybridRetriever.search()`.
- Compute:
  - `eff_dense = self.dense_weight * profile.dense_weight_mult`
  - `eff_sparse = self.sparse_weight * profile.sparse_weight_mult`
  - `eff_test_penalty = profile.override_test_penalty if profile.override_test_penalty is not None else self.test_penalty`
  - `eff_fixture_penalty = profile.override_fixture_penalty if profile.override_fixture_penalty is not None else self.fixture_penalty`
- Pass `sig_weight=profile.sig_weight` to `self.vector_store.search_vector(...)`.
- Only pass `field_weights={"path": profile.path_weight}` to `self.lexical_store.search_bm25(...)` when `profile.path_weight != 3.0`; otherwise call `search_bm25(query, repo_ids=repo_ids, limit=candidate_limit)` without `field_weights` so existing mock stubs expecting `(query, repo_ids=..., limit=...)` remain compatible.
- Export `QueryIntent`, `IntentProfile`, and `classify_query_intent` from `src/retriever/__init__.py` as well as `src/retriever/query_intent.py`.

## Risks / Trade-offs

- **Legacy `bm25f_v2.db` rows are cleared on schema drop** → `_init_db()` drops `bm25f_index` and `chunk_field_lengths` cleanly without errors; operators upgrading existing data directories run repository sync/re-index to populate `chunks_fts`.
- **Existing test expectations written against static BM25F tables and static RRF weights** →
  - `tests/test_advanced_indexing.py::test_bm25f_path_field_and_legacy_db_migration` currently inspects `PRAGMA table_info(chunk_field_lengths)` / `bm25f_index` for `len_path`/`tf_path` and searches a synthetic `'legacy_1'` row; it must be updated to verify legacy table removal and FTS5 schema creation.
  - `tests/test_hybrid_retriever.py::test_exact_vs_token_boundary_and_short_symbol_suppression` currently compares `"how to authenticate users"` (`CONCEPTUAL`), `"how does create_catalog work"`, and `"where is CreateCatalog defined"` (`EXACT_IDENTIFIER`) against a single `r_none` baseline computed from `"get user id"` (`DEFAULT`). Updating that test to compute per-query baselines for `c_other` isolates symbol boost checks from intent weight multipliers, and updating `_mock_retriever` to accept `field_weights=None` allows testing `TEST_LOOKUP` / `INFRA_SCHEMA` queries cleanly.
- **Ambiguous mixed queries (e.g., `"how does create_catalog work"`)** → Evaluating `TEST_LOOKUP -> INFRA_SCHEMA -> EXACT_IDENTIFIER -> CONCEPTUAL -> DEFAULT` ensures explicit symbol names (`EXACT_IDENTIFIER`) and explicit test lookups (`TEST_LOOKUP`) take priority over generic question words (`how`, `where`).

## Migration Plan

1. Initialize `BM25LexicalStore` against existing `bm25f_v2.db`; `_init_db()` drops legacy `bm25f_index` and `chunk_field_lengths` and creates `chunks_fts` + `fts_chunk_map` in WAL mode.
2. Re-sync repositories via `MultiRepoRAGService.sync_repository(..., force=True)` on existing deployments to populate FTS5 rows.
3. Rollback (if needed) reverts to prior `lexical_store.py` and `hybrid_retriever.py` and forces a repository re-sync.
