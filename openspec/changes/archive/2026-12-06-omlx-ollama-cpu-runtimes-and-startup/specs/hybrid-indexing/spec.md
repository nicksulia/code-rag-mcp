# Spec Delta: hybrid-indexing

## MODIFIED Requirements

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

## ADDED Requirements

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
