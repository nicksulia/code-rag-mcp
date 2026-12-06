# Spec Delta: hybrid-indexing

## ADDED Requirements

### Requirement: Asymmetric Qwen3 query instructions with single batched query call and LRU cache

Embedding engines SHALL support dual-vector query encoding that formats asymmetric Qwen3 query instructions when the configured model identifier contains `"qwen3"` (case-insensitive) and preserves raw query text for non-Qwen3 models and for document chunk indexing (`signature` and `body` chunk inputs SHALL NOT receive query instructions).

For Qwen3 models, query formatting SHALL prepend distinct `Instruct: ... \nQuery: ...` prompts for `"signature"` retrieval (targeting function signatures, symbol names, file paths, and docstrings) versus `"body"` retrieval (targeting implementation logic and source code).

Remote embedding engines (`OllamaEmbeddingEngine` and `UnslothEmbeddingEngine`) SHALL execute dual query encoding as a single batched embedding request (`[q_sig, q_body]`) backed by a thread-safe 512-entry LRU cache keyed by `(model, query)` that SHALL NOT cache degraded offline fallback vectors when the runtime is unreachable. Vector search SHALL invoke dual-query encoding when supported by the active engine and fall back cleanly to separate `signature` and `body` single-text calls for engines without it.

#### Scenario: Qwen3 query applies asymmetric signature and body instructions in one batched call

- **WHEN** vector search executes against a Qwen3 embedding engine (`"qwen3"` in model name) for a natural-language or code query
- **THEN** the engine issues a single batched embedding request containing the signature-instructed query and body-instructed query while non-Qwen3 engines send the raw query text and chunk indexing never prepends query instructions

#### Scenario: LRU cache hits avoid duplicate remote calls and evict oldest entries past 512

- **WHEN** identical `(model, query)` searches execute repeatedly or more than 512 distinct `(model, query)` pairs are queried concurrently or sequentially
- **THEN** repeated queries return cached dual vectors without issuing remote HTTP requests and the cache retains at most 512 entries in least-recently-used order

#### Scenario: Degraded offline query fallback is never cached and minimal engines remain compatible

- **WHEN** the remote embedding runtime is unreachable during query encoding or the vector store uses an engine without dual-query support
- **THEN** offline fallback vectors are returned without polluting the query LRU cache so subsequent queries recover once the runtime is available, and minimal or mock engines fall back cleanly to dual `encode_text` calls

### Requirement: Batched chunk embedding with mixed-dimension corruption guard

Dense chunk insertion and repository re-embedding SHALL encode chunk `signature` and `body` texts in configurable batches (default `batch_size=64`) using batch embedding when supported by the active engine, falling back to per-text encoding for minimal or mock engines without batch support, and SHALL validate that all returned signature and body vectors in an operation are non-empty and share a uniform vector dimension before committing rows to `chunks_meta` and `chunk_vectors`.

`OllamaEmbeddingEngine` embedding requests SHALL retry transient HTTP timeouts and `5xx` errors up to `2` times with backoff (`0.25s`, `0.75s`). When an active non-fallback index dimension is already established (including resolved non-fallback engine dimension, matching provider provenance dimension, or strict indexing mode), failing after retries exhaust SHALL raise `RuntimeError` rather than inserting degraded 384-dimensional offline fallback vectors; when no non-fallback dimension is established, offline subword fallback SHALL remain active so offline workflows continue cleanly.

#### Scenario: Batch chunk indexing and re-embedding validate uniform non-empty dimensions before commit

- **WHEN** chunks are added or a repository is re-embedded across multiple batches of size `64`
- **THEN** signature and body texts are encoded in batches, empty or mismatched-dimension vectors raise `RuntimeError` before database commit, and valid batches commit atomically across `chunks_meta` and `chunk_vectors`

#### Scenario: Transient Ollama timeouts or 5xx errors recover via bounded retry

- **WHEN** an Ollama embedding call encounters one or two transient HTTP timeouts or `5xx` responses before succeeding
- **THEN** the engine retries up to `2` times with `0.25s` and `0.75s` backoff delays and returns the resulting runtime vectors without falling back prematurely

#### Scenario: Established non-fallback index rejects offline fallback while unestablished runtime retains fallback

- **WHEN** Ollama embedding requests fail after retries exhaust while indexing into an established non-fallback dimension versus when no non-fallback dimension has been established
- **THEN** indexing into the established non-fallback dimension raises `RuntimeError` without corrupting `chunk_vectors`, whereas unestablished offline indexing retains 384-dimensional offline subword fallback
