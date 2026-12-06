# retrieval-quality Specification

## Purpose

Keeps hybrid search results focused on source code and documentation by classifying indexed chunks by file path and soft-demoting non-source chunks (tests, fixtures, mocks, snapshots) during RRF fusion, so general queries surface implementations above test artifacts.

## Requirements

### Requirement: Path-based chunk classification

The system SHALL classify every retrieved chunk into exactly one class — `source`, `test`, `fixture`, or `noise` — derived solely from the chunk's file path. Classification SHALL match on whole path segments and filename boundaries, never on unanchored substrings. Path separators SHALL be normalized to `/` before matching, so repositories indexed on Windows (where `file_path` contains `\`) classify identically to POSIX. The rule set SHALL cover the test conventions of every language the indexer supports, including at minimum: Python (`test_*.py`, `*_test.py`, `conftest.py`, `tests/`), Go (`*_test.go`, `testdata/`), JavaScript/TypeScript (`*.test.*`, `*.spec.*`, `__tests__/`), Java (`src/test/`, `*Test.java`, `*Tests.java`, `*IT.java`), C/C++ (`test_*.c`, `test_*.cpp`, `*_test.cc`, `*_test.cpp`, `*_unittest.cc`, `test/`, `tests/`), Rust (`tests/`, `benches/`), C# (`*Tests.cs`, `*.Tests/` projects), Ruby (`spec/`, `*_spec.rb`), PHP (`*Test.php`), Solidity (`*.t.sol`), and Bash (`test_*.sh`, `*.bats`). The rule set MAY additionally include forward-looking conventions for languages the indexer does not yet parse (e.g. Kotlin `*Test.kt`, Gherkin `*.feature`); such rules are inert until those languages are indexed. Mock files (`mock_*`, `*_mock.*`, `**/mocks/`, `**/__mocks__/`), snapshots (`*.snap`, `__snapshots__/`), and Storybook stories (`*.stories.*`) SHALL classify as `noise`; fixture and test-data directories (`fixtures/`, `testdata/`) SHALL classify as `fixture`.

#### Scenario: Test file is classified as test

- **WHEN** a chunk with file path `tests/test_catalog.py` is retrieved
- **THEN** the chunk is classified as `test`

#### Scenario: Source paths containing "test" substrings are not misclassified

- **WHEN** chunks with file paths `src/context/manager.py` or `docs/latest/guide.md` are retrieved
- **THEN** both chunks are classified as `source`

#### Scenario: Mock file is classified as noise

- **WHEN** a chunk with file path `internal/store/mocks/mock_user_store.go` is retrieved
- **THEN** the chunk is classified as `noise`

#### Scenario: Most specific rule wins

- **WHEN** a chunk with file path `tests/mocks/test_helpers.py` is retrieved
- **THEN** the chunk is classified as `noise`, not `test`

#### Scenario: C++ test file is classified as test

- **WHEN** a chunk with file path `src/parser_test.cpp` is retrieved
- **THEN** the chunk is classified as `test`

#### Scenario: Windows-style path separators classify identically

- **WHEN** a chunk with file path `tests\mocks\test_helpers.py` is retrieved
- **THEN** the chunk is classified as `noise`

### Requirement: Tiered demotion during hybrid fusion

During Reciprocal Rank Fusion, the system SHALL fetch a deep per-arm candidate pool before applying class penalties and final ranking, and SHALL multiply each chunk's fused score by a class penalty before final ranking. The penalties SHALL satisfy `noise < fixture < test < source` with `source` equal to 1.0, and SHALL be configurable without code changes to the ranking pipeline structure. Demotion SHALL be a soft score adjustment, never a hard filter: non-source chunks remain eligible for results. When query-intent classification identifies an explicit test-lookup query, the system SHALL override effective test and fixture penalties to 1.0 so relevant test and fixture chunks compete without demotion.

#### Scenario: Source outranks an equally matched test

- **WHEN** a source chunk and a test chunk receive equal dense and sparse ranks for a query
- **THEN** the source chunk ranks above the test chunk in the final results

#### Scenario: A highly relevant test can still surface

- **WHEN** a test chunk strongly outranks all source chunks in both retrieval arms for a query
- **THEN** the test chunk MAY appear in the final results

#### Scenario: Penalty applies to the whole fused score

- **WHEN** a test chunk receives symbol-match and graph-centrality boosts
- **THEN** the class penalty multiplies the score after those boosts, dampening them as well

#### Scenario: Explicit test-lookup query removes test and fixture demotion

- **WHEN** a query classifies as an explicit test-lookup intent (such as `tests for create catalog` or `auth fixture`)
- **THEN** effective test and fixture penalties are overridden to `1.0` so equally ranked test and fixture chunks are not demoted relative to source chunks

### Requirement: Example symbols are treated as source

The system SHALL treat a chunk as `source` when its path classifies as `test` but its symbol name begins with `Example`, because example functions are usage documentation.

#### Scenario: Go example function is not demoted

- **WHEN** a chunk from `catalog_test.go` has symbol name `ExampleCreateCatalog`
- **THEN** the chunk is ranked with the `source` penalty of 1.0

### Requirement: Example directories are never demoted

The system SHALL classify paths under `examples/` directories as `source`, since they contain documentation rather than test artifacts.

#### Scenario: Example directory file ranks as source

- **WHEN** a chunk with file path `examples/basic_usage.py` is retrieved
- **THEN** the chunk is classified as `source`

### Requirement: Query-time derivation with no reindexing

Classification and demotion SHALL be computed at query time from data already present on indexed chunks, so the behavior applies to repositories indexed before this change without reindexing, schema migration, or re-embedding.

#### Scenario: Existing index reflects demotion immediately

- **WHEN** a search runs against a repository indexed before this change shipped
- **THEN** test, fixture, and noise chunks from that repository are demoted in the results

### Requirement: Inline test constructs rank as source

Because classification is path-based, test code embedded inside source files — including Rust `#[cfg(test)]` modules and Python doctests — SHALL classify as `source` and remain undemoted. This is a recorded limitation, not a filtering guarantee.

#### Scenario: Rust inline test module is not demoted

- **WHEN** a chunk from `src/parser.rs` contains only a `#[cfg(test)]` test module
- **THEN** the chunk is classified as `source`

### Requirement: Calibrated graph centrality and token-boundary symbol boost

During Reciprocal Rank Fusion, the system SHALL compute symbol-name boosts using exact or token-boundary matching rather than unanchored bidirectional substring checks: exact stripped case-insensitive equality between query and symbol name SHALL add `0.010`, and whole-word token matches within a multi-word query SHALL add `0.008` only when the symbol name is compound (contains `_` or internal uppercase characters) or has at least 6 characters. Graph centrality added during fusion SHALL be clamped to `[0.0, 0.006]` so boosts act as tie-breakers calibrated against RRF base scores rather than overpowering rank order, and final result slicing SHALL use the validated positive integer `top_k` value.

#### Scenario: Short generic symbol does not receive false boost in multi-word query

- **WHEN** a multi-word query contains common words such as `get` or `id` alongside domain terms
- **THEN** a chunk whose symbol name is `get` or `id` receives no symbol-name boost

#### Scenario: Compound or long symbol receives token-boundary boost

- **WHEN** a multi-word query contains the whole token `create_catalog`, `CreateCatalog`, or `authenticate`
- **THEN** a chunk with that matching `symbol_name` receives the `+0.008` token-boundary boost, while queries such as `create catalog` (split into separate words) do not falsely boost `create_catalog` or `CreateCatalog`

#### Scenario: Exact single-symbol query receives full calibrated symbol boost

- **WHEN** the stripped query matches a chunk's `symbol_name` case-insensitively in full
- **THEN** that chunk receives the `+0.010` exact symbol boost

#### Scenario: Graph centrality boost is capped within RRF tie-breaker range

- **WHEN** a chunk's symbol reports centrality above `0.006` (including mocked or legacy values)
- **THEN** the fusion loop clamps the applied centrality boost to `[0.0, 0.006]`

#### Scenario: Final results honor validated top_k limit

- **WHEN** search is invoked with a valid integer, string integer, or non-positive `top_k`
- **THEN** final results are truncated using the normalized positive integer limit rather than the raw caller argument

### Requirement: Deep candidate pool before class demotion

Each retrieval arm (dense vector similarity and sparse BM25F lexical search) SHALL fetch a candidate pool of at least `max(60, top_k * 8)` chunks prior to Reciprocal Rank Fusion and path-class demotion so non-source saturation in top raw ranks does not prevent relevant source chunks from entering the penalized ranking pool.

#### Scenario: Relevant source chunk beyond rank 24 surfaces above demoted tests

- **WHEN** top raw arm results up to rank 25 are dominated by test chunks and a relevant source chunk appears deeper within the `max(60, top_k * 8)` pool
- **THEN** the source chunk is included in RRF fusion and can outrank demoted test chunks in the top-`k` results

#### Scenario: Requested top_k scales candidate pool proportionally

- **WHEN** search is requested with `top_k = 12`
- **THEN** each retrieval arm is queried with a candidate limit of `96` (`max(60, 12 * 8)`)

### Requirement: Query-intent classification and adaptive fusion weighting

The retriever SHALL classify every non-empty search query in under `0.1 ms` using deterministic regex heuristics into one of five `QueryIntent` categories — `TEST_LOOKUP`, `INFRA_SCHEMA`, `EXACT_IDENTIFIER`, `CONCEPTUAL`, or `DEFAULT` (evaluated in that precedence order) — returning an `IntentProfile` containing `intent`, `dense_weight_mult`, `sparse_weight_mult`, `sig_weight`, `path_weight`, `override_test_penalty`, `override_fixture_penalty`, and `suggested_expand`.

`HybridRetriever.search()` SHALL compute `eff_dense = dense_weight * profile.dense_weight_mult`, `eff_sparse = sparse_weight * profile.sparse_weight_mult`, `eff_test_penalty`, and `eff_fixture_penalty` for RRF scoring, pass `sig_weight=profile.sig_weight` to `vector_store.search_vector`, and pass `field_weights={"path": profile.path_weight}` to `lexical_store.search_bm25` only when `profile.path_weight != 3.0`. Plain short code queries such as `create catalog` SHALL classify as `DEFAULT` with `dense_weight_mult=1.0`, `sparse_weight_mult=1.0`, `sig_weight=0.6`, `path_weight=3.0`, and no penalty overrides.

#### Scenario: Exact identifier query boosts sparse lexical weight and signature vector weighting

- **WHEN** a query contains a camelCase, PascalCase, snake_case, scoped (`::`), or dotted member identifier such as `getUserProfile` or `authenticate_user`
- **THEN** `classify_query_intent` returns `EXACT_IDENTIFIER` with `sparse_weight_mult > 1.0`, `dense_weight_mult < 1.0`, and `sig_weight > 0.6`

#### Scenario: Conceptual query boosts dense semantic weight and body/docstring weighting

- **WHEN** a query expresses a conceptual or architectural question (such as `how does authentication work` or `explain the retry architecture`)
- **THEN** `classify_query_intent` returns `CONCEPTUAL` with `dense_weight_mult > 1.0`, `sparse_weight_mult < 1.0`, and `sig_weight < 0.6`

#### Scenario: Infrastructure or schema query boosts lexical path weighting

- **WHEN** a query targets configuration, infrastructure, migration, or schema files (such as `kubernetes deployment yaml` or `sql schema migration`)
- **THEN** `classify_query_intent` returns `INFRA_SCHEMA` with `path_weight > 3.0` and `HybridRetriever.search()` passes `field_weights={"path": profile.path_weight}` to `search_bm25`

#### Scenario: Default query preserves baseline retrieval parameters

- **WHEN** a query is a plain multi-word or generic phrase such as `create catalog`
- **THEN** `classify_query_intent` returns `DEFAULT` (`sig_weight=0.6`, `path_weight=3.0`, `1.0` weight multipliers) and `HybridRetriever.search()` omits `field_weights` when calling `search_bm25`

#### Scenario: Test-lookup query clears test and fixture demotion and elevates test path weighting

- **WHEN** a query explicitly targets tests, specs, mocks, or fixtures (such as `pytest fixture for catalog`)
- **THEN** `classify_query_intent` returns `TEST_LOOKUP` with `override_test_penalty=1.0`, `override_fixture_penalty=1.0`, and `path_weight > 3.0`

### Requirement: Optional Stage-3 local cross-encoder reranking

The retrieval pipeline SHALL support an optional, opt-in Stage-3 local cross-encoder reranking pass over fused hybrid search candidates before final result truncation, selectable across Ollama, oMLX, and optional CPU-only ONNX backends.

- Reranking SHALL be disabled by default and SHALL activate only when explicitly requested per query (`rerank=true`) or when enabled via environment configuration (`RERANKER_ENABLED` set to a truthy value such as `1`, `true`, `yes`, or `on`) unless overridden per query with `rerank=false`.
- `create_reranker(provider=None, embedding_provider=None, ...)` SHALL select the reranker implementation using explicit `provider` -> `RERANKER_PROVIDER` environment variable -> `"omlx"` when `embedding_provider == "omlx"` -> `"ollama"` fallback, preserving `OllamaCrossEncoderReranker` as the default when unconfigured.
- Every reranker backend SHALL bound candidate evaluation to at most `30` fused candidates, enforce a strict `15`-second timeout budget, preserve multiplicative `ChunkClass` path penalties (`source`, `test`, `fixture`, `noise`, including `Example*` and `TEST_LOOKUP` overrides) and expanded-repository `hop_decay` penalties after reranking, and gracefully fall back to Stage-2 RRF ordering without raising an error or double-applying demotion penalties on any missing optional dependency, timeout, connection failure, HTTP error, or malformed response:
  - **Ollama** (`OllamaCrossEncoderReranker`): defaults to `OLLAMA_RERANKER_MODEL` (`dengcao/Qwen3-Reranker-0.6B:Q8_0`) against `OLLAMA_HOST`.
  - **oMLX** (`OMLXCrossEncoderReranker`): issues a single batched `POST {base_url}/rerank` call (`{"model", "query", "documents", "top_n"}`, optional `Authorization: Bearer <OMLX_API_KEY>`) defaulting to `OMLX_RERANKER_MODEL` (`Qwen3-Reranker-0.6B`) against `OMLX_HOST`/`OMLX_BASE_URL` (default `http://127.0.0.1:8000/v1`), parses `results` (or `data`) `{index, relevance_score}` entries cleanly into `[0.0, 1.0]` scores, and ignores or rejects invalid indices.
  - **Optional CPU ONNX** (`OnnxCpuCrossEncoderReranker`, `RERANKER_PROVIDER` in `{"onnx", "cpu", "flashrank"}`): loads `flashrank` (or `onnxruntime`) strictly lazily inside rerank execution (never at module import or default startup), uses `ONNX_RERANKER_MODEL` (default `ms-marco-MiniLM-L-12-v2`) and optional `ONNX_CACHE_DIR`, and logs a warning before falling back to Stage-2 RRF order if the optional package is absent or scoring fails.

#### Scenario: Reranking is disabled by default without contacting Ollama

- **WHEN** search is executed with `rerank` omitted and `RERANKER_ENABLED` unset or falsy
- **THEN** the Stage-3 reranker is not invoked, no reranker HTTP request or lazy ONNX import occurs, and baseline RRF ranking order and scores are preserved

#### Scenario: Explicit rerank=true reorders candidates while preserving class demotion and hop decay

- **WHEN** search is executed with `rerank=true` over a candidate pool containing source, test, and expanded-repository chunks and the cross-encoder assigns higher relevance to a lower-ranked RRF source chunk
- **THEN** the reranker evaluates at most `30` candidates, reorders candidates by cross-encoder score, applies chunk-class penalties and `hop_decay` multiplicatively after reranking, and returns the top-`k` results in post-penalty order

#### Scenario: Reranker failure falls back cleanly to RRF order

- **WHEN** search is executed with `rerank=true` (or `RERANKER_ENABLED=true`) and the active Ollama, oMLX, or CPU ONNX reranker endpoint times out, refuses connections, or returns an error
- **THEN** search completes without raising an error and returns the exact Stage-2 RRF result order and post-penalty scores

#### Scenario: Explicit rerank=false overrides RERANKER_ENABLED

- **WHEN** `RERANKER_ENABLED=true` is set in the environment and a caller invokes search with `rerank=false`
- **THEN** Stage-3 reranking is skipped for that query and baseline RRF results are returned

#### Scenario: oMLX reranker evaluates up to 30 candidates in one batched /v1/rerank call

- **WHEN** search runs with `rerank=true` and `RERANKER_PROVIDER=omlx` (or `embedding_provider=omlx`) over a candidate pool containing source, test, and expanded-repository chunks
- **THEN** `OMLXCrossEncoderReranker` sends a single batched `POST {base_url}/rerank` request for at most `30` candidates, applies chunk-class penalties and `hop_decay` multiplicatively after scoring, and returns top-`k` results in post-penalty order

#### Scenario: Optional CPU ONNX reranker works lazily when available and degrades cleanly when uninstalled

- **WHEN** `RERANKER_PROVIDER=onnx` and `rerank=true` are used with `flashrank` available versus when `flashrank` is not installed
- **THEN** an available runtime scores pairs on CPU within candidate and timeout bounds while a missing runtime emits a warning and returns the exact Stage-2 RRF result order and post-penalty scores without raising an `ImportError`

### Requirement: Git-evolutionary co-change coupling and recency tie-breaking

During repository synchronization of Git checkouts, the system SHALL mine local read-only Git commit history to persist intra-repository co-change edges, per-file commit activity/recency, and cross-repository ticket-based co-change coupling without invoking remote Git transports, modifying checked Git/SSH sync sequences, or failing synchronization when Git history is absent or unusable.

- Commit history mining SHALL inspect up to `500` commits using strictly local read-only Git execution (with `GIT_ALLOW_PROTOCOL=""`, `GIT_TERMINAL_PROMPT="0"`, and `GIT_NO_LAZY_FETCH="1"`), SHALL skip bulk commits touching more than `25` files, and SHALL extract unordered file pairs, per-file commit counts and latest commit timestamps, and issue ticket identifiers matching `\b[A-Z]{2,10}-\d+\b`.
- Synchronizing a repository SHALL persist its mined co-change edges and file activity and SHALL recompute cross-repository ticket coupling across repositories sharing extracted ticket identifiers; deleting a repository SHALL remove all persisted co-change, file-activity, ticket, and cross-repository coupling rows associated with that repository.
- When persisted `file_activity` exists for a retrieved file, hybrid fusion SHALL add a subtle bounded recency tie-breaker of at most `0.0005` (decayed by file age) prior to class penalty and hop decay; when no `file_activity` exists for a file, the recency tie-breaker SHALL be `0.0` so non-Git repositories and fixtures without commit history produce unchanged scores.
- Serialized search results SHALL omit `co_changed_files` when empty and SHALL include up to `5` ranked co-changed file entries when persisted intra-repo or cross-repo co-change data exists for the chunk's file; symbol inspection results SHALL include `co_changed_files` derived from the resolved symbol definitions' files.

#### Scenario: Git sync mines co-changes and skips bulk commits

- **WHEN** a Git repository containing multiple small feature commits touching `src/auth.py` and `src/session.py` together plus one bulk formatting commit touching `26` files is synchronized
- **THEN** persisted co-change edges link `src/auth.py` and `src/session.py` with their co-change count and coupling strength while files touched only in the `26`-file bulk commit do not form co-change edges

#### Scenario: Cross-repository ticket coupling links files across separately synced repositories

- **WHEN** repository `api-svc` has a commit referencing `ENG-42` touching `src/orders.py` and repository `web-ui` has a commit referencing `ENG-42` touching `src/OrderForm.tsx` and both repositories are synchronized
- **THEN** cross-repository co-change coupling links `(api-svc, src/orders.py)` and `(web-ui, src/OrderForm.tsx)` under shared ticket `ENG-42` and surfaces in `co_changed_files` lookups for either file

#### Scenario: Non-git or mock-git repositories synchronize without error and keep zero recency bonus

- **WHEN** a plain local directory without `.git` or a repository whose `.git` directory has no readable commit history is synchronized and searched
- **THEN** synchronization succeeds without error, no co-change rows are written, the recency tie-breaker contributes `0.0`, and `SearchResult.to_dict()` omits `co_changed_files`

#### Scenario: Subtle recency tie-breaker breaks equal-rank ties within 0.0005 cap

- **WHEN** two equally ranked source chunks have persisted `file_activity` with one modified recently and the other modified much earlier
- **THEN** the recently modified file receives a strictly positive tie-breaker boost bounded to `<= 0.0005` and ranks above the stale file without overriding stronger rank or symbol-match differences

#### Scenario: Repository deletion cleans up persisted co-change and activity data

- **WHEN** a previously synchronized Git repository is deleted
- **THEN** all `co_change_edges`, `file_activity`, ticket records, and `cross_repo_co_change` rows referencing that repository are removed

### Requirement: Automated retrieval benchmark harness from git history

The system SHALL provide a pure-stdlib automated evaluation harness (`scripts/benchmark_from_git.py`) that constructs self-play retrieval queries from historical Git commits and reports standardized ranking and latency metrics with optional pass/fail threshold gates.

- Query sampling SHALL deterministically sample up to `max_samples` commits using a configurable random `seed` across provided Git repository roots, excluding merge commits, WIP/fixup/trivial messages, and sweep commits touching more than `15` files.
- Evaluation SHALL compute `mrr@1`, `mrr@5`, `mrr@8`, `recall@1`, `recall@5`, `recall@8`, `ndcg@8`, latency percentiles (`p50`, `p95`, `p99` in milliseconds), and per-repository breakdowns, outputting structured JSON (and writing to `--output` when specified).
- The CLI SHALL accept `--data-dir`, `--samples`, `--top-k`, `--output`, `--min-mrr`, `--min-recall`, and `--max-p95-ms`, and SHALL exit with a non-zero status code whenever any configured quality or latency gate fails.

#### Scenario: Commit sampler filters merges, WIP commits, and wide sweeps deterministically

- **WHEN** commit query sampling runs with a fixed seed over a Git repository containing merge commits, WIP/trivial commits, a 16-file sweep commit, and valid feature commits
- **THEN** only the valid descriptive commits touching `1` to `15` files are returned, and repeated invocations with the same seed return identical sample ordering

#### Scenario: Metric helpers and benchmark runner emit complete JSON summary

- **WHEN** the benchmark runner evaluates sampled commit queries against a RAG service instance
- **THEN** it returns a JSON-serializable summary containing `mrr@1`, `mrr@5`, `mrr@8`, `recall@1`, `recall@5`, `recall@8`, `ndcg@8`, `latency_ms` (`p50`, `p95`, `p99`), and `per_repo` breakdowns

#### Scenario: CLI exits non-zero when threshold gates fail

- **WHEN** the benchmark CLI runs with `--min-mrr`, `--min-recall`, or `--max-p95-ms` and the measured benchmark results violate any configured threshold
- **THEN** the CLI outputs the JSON report recording the failed gate(s) and terminates with a non-zero exit code
