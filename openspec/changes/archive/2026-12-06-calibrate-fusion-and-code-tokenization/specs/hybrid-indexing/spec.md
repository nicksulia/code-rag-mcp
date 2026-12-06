# Spec Delta

## Purpose

Provides case-preserving code tokenization and repository/file-path-aware indexing across both lexical BM25F and dual-vector dense stores so camelCase, PascalCase, snake_case, and path-targeted code queries retrieve matching implementations accurately.

## ADDED Requirements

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

### Requirement: Repository and file path indexing in dense and lexical stores

Both BM25F lexical indexing and dual-vector dense indexing SHALL index each chunk's repository identifier (`repo_id`) and file path (`file_path`). The lexical store SHALL add a `path` field with weight `3.0` and length-normalization parameter `0.5` populated from `repo_id` and `file_path` (with path separators normalized to spaces) and migrate existing SQLite schemas idempotently, while the dense store SHALL embed `repo` and `file` metadata into both signature and body vector text during chunk insertion and repository re-embedding.

#### Scenario: Lexical search prioritizes chunks matching repository and path terms

- **WHEN** a query includes directory, filename, or repository slug tokens present in a chunk's `repo_id` or `file_path`
- **THEN** the lexical BM25F score reflects matches in the `path` field (weight `3.0`) and returns matching terms from that path

#### Scenario: Dense signature and body vectors encode repository and file path context

- **WHEN** chunks are added or re-embedded in the dense vector store
- **THEN** both the signature input text and body input text include the chunk's `repo_id` and `file_path`

#### Scenario: Existing lexical database migrates idempotently without data loss

- **WHEN** the lexical store initializes against a pre-existing `bm25f_v2.db` lacking `len_path` and `tf_path` columns
- **THEN** missing columns are added via idempotent schema migration with default `0` values and queries execute safely without division-by-zero errors
