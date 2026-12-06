# Spec Delta: retrieval-quality

## ADDED Requirements

### Requirement: Optional Stage-3 local cross-encoder reranking

The retrieval pipeline SHALL support an optional, opt-in Stage-3 local cross-encoder reranking pass over fused hybrid search candidates before final result truncation.

- Reranking SHALL be disabled by default and SHALL activate only when explicitly requested per query (`rerank=true`) or when enabled via environment configuration (`RERANKER_ENABLED` set to a truthy value such as `1`, `true`, `yes`, or `on`) unless overridden per query with `rerank=false`.
- The local cross-encoder reranker SHALL default to the Ollama model configured by `OLLAMA_RERANKER_MODEL` (defaulting to `dengcao/Qwen3-Reranker-0.6B:Q8_0`) against `OLLAMA_HOST`, SHALL bound candidate evaluation to at most `30` fused candidates, and SHALL enforce a strict `15`-second timeout budget.
- When reranking succeeds, path-based chunk-class penalties (`source`, `test`, `fixture`, `noise`, including `Example*` and `TEST_LOOKUP` overrides) and expanded-repository `hop_decay` penalties SHALL still apply multiplicatively to the reranked scores before final ordering and `top_k` truncation.
- On any reranker timeout, connection failure, HTTP error, or malformed response, the system SHALL gracefully fall back to the Stage-2 RRF candidate ordering without raising an error or double-applying demotion penalties.

#### Scenario: Reranking is disabled by default without contacting Ollama

- **WHEN** search is executed with `rerank` omitted and `RERANKER_ENABLED` unset or falsy
- **THEN** the Stage-3 reranker is not invoked, no reranker HTTP request is issued, and baseline RRF ranking order and scores are preserved

#### Scenario: Explicit rerank=true reorders candidates while preserving class demotion and hop decay

- **WHEN** search is executed with `rerank=true` over a candidate pool containing source, test, and expanded-repository chunks and the cross-encoder assigns higher relevance to a lower-ranked RRF source chunk
- **THEN** the reranker evaluates at most `30` candidates, reorders candidates by cross-encoder score, applies chunk-class penalties and `hop_decay` multiplicatively after reranking, and returns the top-`k` results in post-penalty order

#### Scenario: Reranker failure falls back cleanly to RRF order

- **WHEN** search is executed with `rerank=true` (or `RERANKER_ENABLED=true`) and the Ollama reranker endpoint times out, refuses connections, or returns an error
- **THEN** search completes without raising an error and returns the exact Stage-2 RRF result order and post-penalty scores

#### Scenario: Explicit rerank=false overrides RERANKER_ENABLED

- **WHEN** `RERANKER_ENABLED=true` is set in the environment and a caller invokes search with `rerank=false`
- **THEN** Stage-3 reranking is skipped for that query and baseline RRF results are returned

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
