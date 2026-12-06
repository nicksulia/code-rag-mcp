# Spec Delta

## REMOVED Requirements

### Requirement: Repository and file path indexing in dense and lexical stores
**Reason**: Superseded by FTS5 schema migration in `SQLite FTS5 field-weighted lexical index and phrase search` and the updated path-indexing requirement below.
**Migration**: Legacy `bm25f_index` and `chunk_field_lengths` tables are dropped idempotently during `_init_db()` and re-populated via repository sync.

## ADDED Requirements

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
