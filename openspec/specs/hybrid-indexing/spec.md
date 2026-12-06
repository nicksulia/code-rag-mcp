# hybrid-indexing Specification

## Purpose

Provides case-preserving code tokenization and repository/file-path-aware indexing across both lexical BM25F and dual-vector dense stores so camelCase, PascalCase, snake_case, and path-targeted code queries retrieve matching implementations accurately.

## Requirements

### Requirement: Case-preserving camelCase and snake_case code tokenization

Lexical code tokenization and offline subword neural embedding tokenization SHALL split identifiers across camelCase, PascalCase, acronym-to-word, digit, and snake_case boundaries prior to lowercasing, emitting the lowercased whole identifier token and lowercased sub-tokens whenever an identifier decomposes into multiple sub-tokens.

#### Scenario: CamelCase and PascalCase identifiers match snake_case and space-separated queries

- **WHEN** a chunk containing `getUserProfile` or `CreateCatalog` is indexed and queried with `user profile` or `create catalog`
- **THEN** code tokenization emits the sub-tokens `get`, `user`, `profile` and `create`, `catalog` so both lexical and offline dense queries match

#### Scenario: Acronym and digit boundaries split cleanly

- **WHEN** an identifier such as `HTTPServer` or `OAuth2Client` is tokenized
- **THEN** tokenization preserves acronym boundaries before lowercasing, yielding sub-tokens `http`/`server` and `o`/`auth`/`2`/`client` alongside the whole lowercased identifier

#### Scenario: Offline subword embeddings produce aligned sub-token representations

- **WHEN** the offline subword embedding engine encodes a camelCase signature and an equivalent space-separated natural-language query
- **THEN** cosine similarity between the camelCase signature vector and the related space-separated query exceeds similarity to an unrelated query

### Requirement: Repository and file path indexing across FTS5 and dense stores

Both FTS5 lexical indexing and dual-vector dense indexing SHALL index each chunk's repository identifier (`repo_id`) and file path (`file_path`). The lexical store SHALL index `path_tokens` in `chunks_fts` with default weight `3.0` (retaining `FIELD_WEIGHTS["path"] == 3.0` and `FIELD_B_PARAMS["path"] == 0.5`) populated from `repo_id` and `file_path` (with path separators normalized to spaces) and drop legacy `bm25f_index` and `chunk_field_lengths` tables idempotently during initialization, while the dense store SHALL embed `repo` and `file` metadata into both signature and body vector text during chunk insertion and repository re-embedding.

#### Scenario: Lexical search prioritizes chunks matching repository and path terms

- **WHEN** a query includes directory, filename, or repository slug tokens present in a chunk's `repo_id` or `file_path`
- **THEN** the lexical BM25 score reflects matches in `path_tokens` (default weight `3.0`) and returns matching terms from that path

#### Scenario: Dense signature and body vectors encode repository and file path context

- **WHEN** chunks are added or re-embedded in the dense vector store
- **THEN** both the signature input text and body input text include the chunk's `repo_id` and `file_path`

### Requirement: SQLite FTS5 field-weighted lexical index and phrase search

`BM25LexicalStore` SHALL persist lexical tokens in `bm25f_v2.db` using a standard content-storing SQLite FTS5 virtual table `chunks_fts` (`symbol_tokens`, `signature_tokens`, `path_tokens`, `docstring_tokens`, `body_tokens`, `repo_id UNINDEXED`, `chunk_id UNINDEXED`) configured with `tokenize = "unicode61 tokenchars '_'"` so snake_case identifiers remain intact alongside case-preserving subword tokens, together with a mapping table `fts_chunk_map (chunk_id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, fts_rowid INTEGER NOT NULL)` indexed by `idx_fts_chunk_map_repo`.

During `_init_db()`, the store SHALL enable WAL mode (`PRAGMA journal_mode=WAL;`) and busy-timeout protection (`PRAGMA busy_timeout=30000;`), and SHALL idempotently drop legacy `bm25f_index` and `chunk_field_lengths` tables if present when initializing the FTS5 schema.

`add_chunks`, `delete_repo_chunks`, and `delete_file_chunks` SHALL keep `chunks_fts` and `fts_chunk_map` synchronized: re-inserting an existing `chunk_id` SHALL delete its prior FTS5 row via `fts_chunk_map` before inserting updated space-joined `tokenize_code` tokens across all five fields (`symbol_name`, first 3 lines of `raw_content`, normalized `repo_id` + `file_path`, `docstring`, and `raw_content`), and batch deletions SHALL chunk `IN` clauses safely within SQLite variable limits.

`search_bm25(query, repo_ids=None, limit=15, field_weights=None)` SHALL default field weights to `symbol=4.5`, `signature=2.5`, `path=3.0`, `docstring=2.0`, `body=1.0`, merge any caller-provided `field_weights` overrides, build a safe FTS5 `MATCH` expression that preserves balanced quoted `"..."` phrases, sanitizes punctuation (`::`, `()`, `/`, `-`, unbalanced quotes, and operators), wraps unquoted subword tokens in double quotes joined with `OR`, ranks matches using `bm25(chunks_fts, w0, w1, w2, w3, w4) ASC`, and returns `(chunk_id, -bm25_score, matched_terms)` truncated to `limit`.

#### Scenario: Symbol and path matches outrank body-only matches under FTS5 field weights

- **WHEN** one chunk contains a query term in `symbol_name` or normalized `repo_id`/`file_path` and another chunk contains that term only in its body comment
- **THEN** `search_bm25` scores both matches positively and ranks the symbol and path matches ahead of the body-only match using native FTS5 `bm25()` field weighting

#### Scenario: Quoted phrase queries require consecutive token ordering

- **WHEN** a caller queries `"error handling"` against chunks containing consecutive `"error handling"` versus non-adjacent `"error"` and `"handling"` tokens
- **THEN** `search_bm25` preserves the quoted phrase in the FTS5 `MATCH` expression so the consecutive phrase match is retrieved without syntax errors

#### Scenario: Code punctuation and FTS5 operators sanitize safely

- **WHEN** `search_bm25` receives queries containing `::`, `()`, `/`, `-`, unbalanced quotes, empty punctuation, or FTS5 reserved keywords (`AND`, `OR`, `NOT`, `NEAR`)
- **THEN** the `MATCH` builder either extracts quoted safe sub-tokens without raising `sqlite3.OperationalError` or returns an empty list when no indexable tokens remain

#### Scenario: Chunk replacement and scoped deletions keep FTS5 and mapping table consistent

- **WHEN** existing chunks are re-added via `add_chunks` or removed via `delete_file_chunks` or `delete_repo_chunks` (including batches exceeding 500 chunk IDs)
- **THEN** prior `chunks_fts` rows and `fts_chunk_map` entries are deleted cleanly without orphaned FTS5 rows or SQLite parameter-limit errors

#### Scenario: Runtime field_weights override shifts ranking priority

- **WHEN** `search_bm25` is invoked with `field_weights={"path": 4.5}`
- **THEN** `bm25()` uses the overridden `path` weight (`4.5`) rather than the default (`3.0`) when ordering matching chunks

#### Scenario: Legacy BM25F tables are dropped cleanly on initialization

- **WHEN** `BM25LexicalStore` opens an existing `bm25f_v2.db` containing `bm25f_index` and `chunk_field_lengths`
- **THEN** `_init_db()` drops both legacy tables idempotently, creates `chunks_fts` and `fts_chunk_map` in WAL mode, and supports subsequent indexing and search cleanly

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

### Requirement: Asymmetric Qwen3 query instructions with single batched query call and LRU cache

Embedding engines SHALL support dual-vector query encoding that formats asymmetric Qwen3 query instructions when the configured model identifier contains `"qwen3"` (case-insensitive) and preserves raw query text for non-Qwen3 models and for document chunk indexing (`signature` and `body` chunk inputs SHALL NOT receive query instructions).

For Qwen3 models, query formatting SHALL prepend distinct `Instruct: ... \nQuery: ...` prompts for `"signature"` retrieval (targeting function signatures, symbol names, file paths, and docstrings) versus `"body"` retrieval (targeting implementation logic and source code).

Remote embedding engines (`OllamaEmbeddingEngine`, `OMLXEmbeddingEngine`, and `UnslothEmbeddingEngine`) SHALL execute dual query encoding as a single batched embedding request (`[q_sig, q_body]`) backed by a thread-safe 512-entry LRU cache keyed by `(model, query)` that SHALL NOT cache degraded offline fallback vectors when the runtime is unreachable. Vector search SHALL invoke dual-query encoding when supported by the active engine and fall back cleanly to separate `signature` and `body` single-text calls for engines without it.

#### Scenario: Qwen3 query applies asymmetric signature and body instructions in one batched call

- **WHEN** vector search executes against a Qwen3 embedding engine (`"qwen3"` in model name, such as Ollama `qwen3-embedding:0.6b` or oMLX `Qwen3-Embedding-0.6B`) for a natural-language or code query
- **THEN** the engine issues a single batched embedding request containing the signature-instructed query and body-instructed query while non-Qwen3 engines send the raw query text and chunk indexing never prepends query instructions

#### Scenario: LRU cache hits avoid duplicate remote calls and evict oldest entries past 512

- **WHEN** identical `(model, query)` searches execute repeatedly or more than 512 distinct `(model, query)` pairs are queried concurrently or sequentially
- **THEN** repeated queries return cached dual vectors without issuing remote HTTP requests and the cache retains at most 512 entries in least-recently-used order

#### Scenario: Degraded offline query fallback is never cached and minimal engines remain compatible

- **WHEN** the remote embedding runtime is unreachable during query encoding or the vector store uses an engine without dual-query support
- **THEN** offline fallback vectors are returned without polluting the query LRU cache so subsequent queries recover once the runtime is available, and minimal or mock engines fall back cleanly to dual `encode_text` calls

### Requirement: Batched chunk embedding with mixed-dimension corruption guard

Dense chunk insertion and repository re-embedding SHALL encode chunk `signature` and `body` texts in configurable batches (default `batch_size=64`) using batch embedding when supported by the active engine, falling back to per-text encoding for minimal or mock engines without batch support, and SHALL validate that all returned signature and body vectors in an operation are non-empty and share a uniform vector dimension before committing rows to `chunks_meta` and `chunk_vectors`.

`OllamaEmbeddingEngine` and `OMLXEmbeddingEngine` embedding requests SHALL retry transient HTTP timeouts and `5xx` errors (plus `408`/`429`) up to `2` times with backoff (`0.25s`, `0.75s`). When an active non-fallback index dimension is already established (including resolved non-fallback engine dimension, matching provider provenance dimension, or strict indexing mode), failing after retries exhaust SHALL raise `RuntimeError` rather than inserting degraded 384-dimensional offline fallback vectors; when no non-fallback dimension is established, offline subword fallback SHALL remain active so offline workflows continue cleanly.

#### Scenario: Batch chunk indexing and re-embedding validate uniform non-empty dimensions before commit

- **WHEN** chunks are added or a repository is re-embedded across multiple batches of size `64`
- **THEN** signature and body texts are encoded in batches, empty or mismatched-dimension vectors raise `RuntimeError` before database commit, and valid batches commit atomically across `chunks_meta` and `chunk_vectors`

#### Scenario: Transient Ollama timeouts or 5xx errors recover via bounded retry

- **WHEN** an Ollama embedding call encounters one or two transient HTTP timeouts or `5xx` responses before succeeding
- **THEN** the engine retries up to `2` times with `0.25s` and `0.75s` backoff delays and returns the resulting runtime vectors without falling back prematurely

#### Scenario: Transient oMLX timeouts or 5xx errors recover via bounded retry

- **WHEN** an oMLX embedding call encounters one or two transient HTTP timeouts or `5xx` responses before succeeding
- **THEN** the engine retries up to `2` times with `0.25s` and `0.75s` backoff delays and returns the resulting runtime vectors without falling back prematurely

#### Scenario: Established non-fallback index rejects offline fallback while unestablished runtime retains fallback

- **WHEN** Ollama or oMLX embedding requests fail after retries exhaust while indexing into an established non-fallback dimension versus when no non-fallback dimension has been established
- **THEN** indexing into the established non-fallback dimension raises `RuntimeError` without corrupting `chunk_vectors`, whereas unestablished offline indexing retains 384-dimensional offline subword fallback

### Requirement: Dual local runtime support across oMLX, Ollama, and explicit offline CPU mode

The system SHALL support `omlx`, `ollama`, and explicit CPU-only `offline` (alias for `subword`) as first-class embedding providers without forcing Ollama defaults onto non-Ollama runtimes.

- `OMLXEmbeddingEngine` SHALL connect over pure Python standard library HTTP (`urllib.request`) to `{base_url}/embeddings` and `{base_url}/models`, normalizing `OMLX_HOST` or `OMLX_BASE_URL` (defaulting to `http://127.0.0.1:8000/v1` and appending `/v1` when a bare origin is supplied), resolving `OMLX_EMBEDDING_MODEL` (defaulting to `Qwen3-Embedding-0.6B`), and sending `Authorization: Bearer <OMLX_API_KEY>` only when an API key is non-empty.
- `OMLXEmbeddingEngine` SHALL sort `/v1/embeddings` response items by `index`, keep construction and `ensure_model_ready()`/`is_model_available()` strictly lazy (querying `/models` without loading model weights or probing embedding dimension), and report runtime-managed memory semantics on `unload_model()` compatible with `EmbeddingLifecycle`.
- `EmbeddingFactory.create()` SHALL instantiate `OMLXEmbeddingEngine` for `provider="omlx"` and `AdvancedSubwordNeuralEngine` for `provider="offline"` (matching `"subword"`), while `MultiRepoRAGService.__init__` SHALL resolve provider-specific hosts, API keys, and default model names (`ollama` -> `OLLAMA_*`, `omlx` -> `OMLX_*`, `offline`/`subword` -> local CPU engine) and preserve `(provider, model)` provenance tracking in `IndexProvenanceStore`.

#### Scenario: oMLX provider uses normalized /v1 endpoints and optional Bearer authentication without Ollama leakage

- **WHEN** `MultiRepoRAGService` or `EmbeddingFactory.create(provider="omlx")` is initialized with `OMLX_HOST=http://127.0.0.1:8000` (without `/v1`), `OMLX_API_KEY="secret"`, and no explicit model override
- **THEN** requests target `http://127.0.0.1:8000/v1/embeddings` and `/v1/models` with `Authorization: Bearer secret`, default model resolves to `Qwen3-Embedding-0.6B` rather than `qwen3-embedding:0.6b`, and construction triggers no model weight loading or dimension probe

#### Scenario: Explicit offline provider operates purely on CPU with zero remote HTTP calls

- **WHEN** `MultiRepoRAGService` is configured with `embedding_provider="offline"` (or `EMBEDDING_PROVIDER=offline`)
- **THEN** the service uses the zero-dependency 384-dimensional `AdvancedSubwordNeuralEngine`, records `provider="offline"` in index provenance, and performs indexing and search with no HTTP requests to Ollama or oMLX

#### Scenario: Switching between Ollama and oMLX preserves distinct provenance tracking

- **WHEN** a repository indexed with `provider="ollama"` is reopened with `provider="omlx"`
- **THEN** `get_stale_repo_ids()` identifies the provider/model change via `IndexProvenanceStore` and safely triggers dense re-embedding on the next check without re-parsing files

### Requirement: Orphaned legacy v1 database cleanup

The system SHALL safely detect and reclaim orphaned v1 index database files inside `data_dir` without risking active v2 indexes, repository checkouts, metadata, or files outside `data_dir`.

- `find_legacy_v1_artifacts(data_dir)` SHALL identify ONLY:
  - `vectors.db` (and `vectors.db-wal`, `vectors.db-shm` sidecars) when `vectors_v2.db` exists inside `data_dir` and passes a read-only SQLite pre-check (non-empty file, `PRAGMA quick_check(1)` returns `ok`, and required tables `chunks_meta` and `chunk_vectors` exist)
  - `lexical.db` (and `lexical.db-wal`, `lexical.db-shm` sidecars) when `bm25f_v2.db` exists inside `data_dir` and passes a read-only SQLite pre-check (non-empty file, `PRAGMA quick_check(1)` returns `ok`, and required tables `chunks_fts` and `fts_chunk_map` exist)
- If a v2 anchor database is missing, empty, corrupted, unreadable, or missing its required v2 tables, its corresponding legacy v1 artifacts SHALL NOT be selected or removed.
- Symlinks pointing outside `data_dir` and active files (`catalog.db`, `graph.db`, `vectors_v2.db`, `bm25f_v2.db`, `index_meta.json`, `.rag-instance.lock`, `repos/`) SHALL NEVER be selected or removed.
- `MultiRepoRAGService.cleanup_legacy_artifacts(dry_run: bool = False)` SHALL return a structured summary (`dry_run`, `candidates` or `removed` entries with `{path, size_bytes}`, and `reclaimed_bytes`), and automatic startup cleanup during `MultiRepoRAGService.__init__` (after v2 stores initialize) SHALL reclaim orphaned v1 artifacts without failing initialization if a file is missing or locked.
- The CLI SHALL provide `cleanup [--dry-run]` to inspect or remove orphaned v1 artifacts and report reclaimed bytes cleanly.

#### Scenario: Orphaned v1 files are reclaimed only when corresponding v2 databases exist

- **WHEN** `data_dir` contains `vectors_v2.db`, `bm25f_v2.db`, `vectors.db`, `lexical.db`, and sidecar `-wal`/`-shm` files, versus when `vectors_v2.db` is absent
- **THEN** `cleanup_legacy_artifacts()` removes `vectors.db` (and its sidecars) and `lexical.db` (and its sidecars) ONLY when their respective v2 database exists, leaving `catalog.db`, `graph.db`, `vectors_v2.db`, `bm25f_v2.db`, `index_meta.json`, `.rag-instance.lock`, and `repos/` intact

#### Scenario: Dry-run cleanup reports candidates and bytes without deleting files

- **WHEN** a user invokes `python3 main.py cleanup --dry-run` or `service.cleanup_legacy_artifacts(dry_run=True)`
- **THEN** the response reports matching orphaned v1 artifacts and total reclaimable bytes while leaving all files untouched on disk
