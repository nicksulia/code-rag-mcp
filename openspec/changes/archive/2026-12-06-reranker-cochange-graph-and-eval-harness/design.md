# Design

## Context

See `proposal.md` for motivation and scope, and the delta specs under `specs/` for normative behavioral contracts.

Current architecture constraints that shape this design:
- **Zero extra runtime dependencies**: The server and CLI run on pure Python stdlib for SQLite (`graph.db`), HTTP (`urllib.request`, `http.server`), and Git subprocess execution.
- **Strict Git/SSH sync safety**: `tests/test_git_ssh.py` and `tests/test_repo_sync.py` patch `src.ingestion.repo_manager.run_checked` and assert exact checked-command sequences (e.g., `["rev-parse"]` for `local_only`, `["fetch", "checkout", "pull", "rev-parse"]` for full sync) plus snapshot preservation on pre-index failures. Local read-only Git inspections therefore use `_run_local_git_readonly` (`subprocess.run` with `GIT_ALLOW_PROTOCOL=""`, `GIT_TERMINAL_PROMPT="0"`, `GIT_NO_LAZY_FETCH="1"`, `timeout=15`), never `_run_git` / `run_checked`.
- **Backward-compatible retriever/test-double signatures**: Existing concurrency tests (`tests/test_mcp_http_transport.py::TestMCPHttpConcurrency`, `tests/test_embedding_lifecycle.py::TestConcurrentSearchResidency`) replace `service.retriever.search` with `def stub_search(query, repo_ids=None, expanded_repos=None, top_k=8)`. Likewise, `tests/test_hybrid_retriever.py::_mock_retriever` injects a `MagicMock()` as `graph_store` and asserts exact RRF/class-demotion scores to 6 decimal places.
- **Selective embedding residency & lean MCP payloads**: Symbol-inspection tools (`get_symbol_definition`, `get_call_hierarchy`) never enter `embedding_session()`, and `SearchResult.to_dict()` keeps payloads minimal (omitting `enriched_content` by default and compacting JSON wire output).

## Goals / Non-Goals

**Goals:**
- Provide a clean, pluggable Stage-3 cross-encoder reranking interface (`BaseReranker`) with an Ollama implementation (`OllamaCrossEncoderReranker`) that is off by default, latency-bounded (`<= 15s`, `<= 30` candidates), preserves post-rerank `ChunkClass` and `hop_decay` semantics, and falls back transparently to Stage-2 RRF order on any failure.
- Mine Git co-change coupling, file commit recency, and cross-repo ticket coupling during sync using strictly local read-only Git commands, persisting into `graph.db` and enriching search results (only when non-empty) and symbol info without altering behavior on non-Git repos or existing test suites.
- Provide a deterministic, self-contained evaluation CLI and library (`scripts/benchmark_from_git.py`) measuring `mrr@1/5/8`, `recall@1/5/8`, `ndcg@8`, `latency_ms` (`p50`/`p95`/`p99`), and per-repo breakdowns with CI threshold gates.

**Non-Goals:**
- Enabling cross-encoder reranking by default or adding PyTorch / HuggingFace / `sentence-transformers` runtime dependencies.
- Running co-change mining across remote Git servers or failing repository sync when a local directory is not a Git repository or lacks readable history.
- Mutating `embedding_lifecycle` residency to manage reranker model unloading (the reranker is optional, independent, and passes standard Ollama request options).
- Modifying existing P1/P2 baseline scoring when `rerank` is disabled and `file_activity` is absent.

## Decisions

### 1. Stage-3 Cross-Encoder Reranker (`src/retriever/reranker.py`)

**Architecture & Interface:**
- Export `BaseReranker(ABC)`, `OllamaCrossEncoderReranker`, `DEFAULT_OLLAMA_RERANKER_MODEL = "dengcao/Qwen3-Reranker-0.6B:Q8_0"`, `DEFAULT_RERANKER_MAX_CANDIDATES = 30`, `DEFAULT_RERANKER_TIMEOUT = 15.0`, and `is_reranker_enabled_from_env()` from `src/retriever/reranker.py` (re-exported in `src/retriever/__init__.py`).
- `BaseReranker.rerank(self, query: str, candidates: Sequence[Tuple[CodeChunk, float]], top_k: int) -> List[Tuple[CodeChunk, float]]` accepts `(CodeChunk, score)` pairs and returns up to `top_k` pairs ordered by descending relevance score.
- `OllamaCrossEncoderReranker`:
  - Configuration: `model` (`model` arg -> `OLLAMA_RERANKER_MODEL` -> `"dengcao/Qwen3-Reranker-0.6B:Q8_0"`), `host` (`host` arg -> `OLLAMA_HOST` -> `"http://localhost:11434"`), `timeout: float = 15.0`, `max_candidates: int = 30`.
  - Candidate cap: evaluates at most `self.max_candidates` (default `30`) leading candidates per query.
  - Prompting & scoring via `POST {host}/api/generate` using stdlib `urllib.request`:
    - Formats a Qwen3-Reranker binary relevance prompt combining `query` with a bounded document view (`repo_id`, `file_path`, `symbol_name`, and `raw_content[:1500]`) requesting a single `"yes"` / `"no"` relevance judgment (`stream: false`, `options: {"temperature": 0, "num_predict": 4}`, `logprobs: true`, `top_logprobs: 5`).
    - Score parsing priority:
      1. If Ollama returns token `logprobs` / `top_logprobs` containing `"yes"` and/or `"no"` tokens (case-insensitive stripped), compute calibrated softmax probability `p_yes = exp(lp_yes) / (exp(lp_yes) + exp(lp_no))` in `[0.0, 1.0]` (using a floor logprob like `-20.0` if only one of the two appears in `top_logprobs`).
      2. Else if `"response"` parses as a float in `[0.0, 1.0]`, clamp and use it directly.
      3. Else map `"yes"` prefix to `0.90` and `"no"` prefix to `0.10`, adding a tiny deterministic rank-preserving tie-breaker (`(pool_len - idx) * 1e-5`) so tied judgments preserve RRF ordering.
  - Bounded total deadline & clean fallback: tracks `deadline = time.monotonic() + self.timeout` across the candidate loop, passing `timeout=max(0.1, deadline - time.monotonic())` to `urllib.request.urlopen`. If the deadline expires or any exception (`URLError`, `HTTPError`, `TimeoutError`, `OSError`, `ValueError`, `KeyError`) occurs, logs a warning/debug message and returns `list(candidates)[:top_k]` unchanged so the caller falls back cleanly to Stage-2 RRF order without partial/mixed scores.

**Pipeline Integration (`HybridRetriever`, `MultiRepoRAGService`, MCP, REST):**
- `HybridRetriever.__init__` accepts optional `reranker: Optional[BaseReranker] = None` and `reranker_enabled: Optional[bool] = None`. Constructing `HybridRetriever` never instantiates or contacts Ollama when reranking is unused; if reranking is triggered and `self.reranker is None`, a default `OllamaCrossEncoderReranker()` is lazily created.
- `HybridRetriever.search(..., rerank: Optional[bool] = None)` resolves `use_rerank`:
  - `bool(rerank)` if `rerank is not None`,
  - else `bool(self.reranker_enabled)` if `self.reranker_enabled is not None`,
  - else `is_reranker_enabled_from_env()` (truthy only for `{"1", "true", "yes", "on"}`).
- **Avoiding double-penalization on fallback while preserving post-rerank demotion**:
  1. Stage 2 computes `base_scores[cid]` (RRF + exact/token-boundary symbol boost + clamped centrality + optional recency tie-breaker) and `post_mult[cid] = class_penalty * hop_mult`.
  2. `prelim_scores[cid] = base_scores[cid] * post_mult[cid]`.
  3. If `use_rerank` is `False`, final ranking simply sorts `prelim_scores` descending and slices `[:top_k_int]` — byte-for-byte identical to baseline behavior.
  4. If `use_rerank` is `True`:
     - Select top `cap = min(len(prelim_scores), getattr(reranker, "max_candidates", 30))` chunk IDs ordered by `prelim_scores` descending (so demoted tests cannot crowd source chunks out of the rerank window).
     - Pass `rerank_input = [(chunk_map[cid], base_scores[cid]) for cid in selected_ids]` to `reranker.rerank(query, rerank_input, top_k=len(rerank_input))` inside a defensive `try/except Exception` guard (falling back to `rerank_input` on any unexpected reranker exception; note: passing unpenalized `base_scores` ensures that if the reranker falls back and returns `rerank_input` unchanged, multiplying by `post_mult[cid]` afterward yields the exact `prelim_scores[cid]`!).
     - Multiply every returned `(chunk, raw_score)` by `post_mult[chunk.chunk_id]` (applying `ChunkClass` penalty including `Example*` and `TEST_LOOKUP` overrides, plus `hop_decay ** max(1, hops)`), sort descending, and if `top_k_int > len(reranked)` append remaining unselected candidates ordered by `prelim_scores` (so session/diversify pools > 30 still have backfill depth), then slice `[:top_k_int]`.
- **Signature compatibility across `MultiRepoRAGService`, MCP, and REST**:
  - `MultiRepoRAGService.search(..., rerank: Optional[bool] = None)` builds `retriever_kwargs` and inserts `"rerank": bool(rerank)` ONLY when `rerank is not None`. Default calls pass only `(query, repo_ids, expanded_repos, top_k)`, keeping `stub_search` / `fake_search` test doubles working without changes.
  - `MCPServer` adds optional `"rerank": {"type": "boolean", ...}` to `search_codebases` in `TOOLS_SPEC` and forwards `"rerank": bool(args["rerank"])` only when `"rerank" in args and args["rerank"] is not None`.
  - `POST /api/v1/search` in `src/server/api.py` forwards `"rerank": bool(body["rerank"])` only when `body.get("rerank") is not None`.

*Alternative considered*: Applying `ChunkClass` demotion before reranking only. Rejected because cross-encoder scores overwrite Stage-2 RRF scores, which would erase test/fixture/noise demotion and expanded-repo hop decay unless re-applied post-reranking.

### 2. Git-Evolutionary Co-Change Graph & Recency Tie-Breaking

**SQLite Schema (`src/indexer/graph_store.py`):**
All tables are created idempotently with `CREATE TABLE IF NOT EXISTS` inside `GraphStore._init_db()` using existing WAL mode and `busy_timeout=30000`:
- `co_change_edges(repo_id TEXT NOT NULL, file_a TEXT NOT NULL, file_b TEXT NOT NULL, co_change_count INTEGER NOT NULL, coupling_strength REAL NOT NULL, last_co_changed_at INTEGER NOT NULL, PRIMARY KEY (repo_id, file_a, file_b))` with indexes on `(repo_id, file_a)` and `(repo_id, file_b)`. Canonical invariant: `file_a < file_b`.
- `file_activity(repo_id TEXT NOT NULL, file_path TEXT NOT NULL, commit_count INTEGER NOT NULL, last_commit_ts INTEGER NOT NULL, PRIMARY KEY (repo_id, file_path))`.
- `commit_tickets(repo_id TEXT NOT NULL, ticket_id TEXT NOT NULL, file_path TEXT NOT NULL, commit_ts INTEGER NOT NULL, PRIMARY KEY (repo_id, ticket_id, file_path))` with indexes on `(ticket_id)` and `(repo_id)` so cross-repo coupling can be recomputed incrementally when repositories sync at different times.
- `cross_repo_co_change(repo_a TEXT NOT NULL, file_a TEXT NOT NULL, repo_b TEXT NOT NULL, file_b TEXT NOT NULL, shared_ticket_count INTEGER NOT NULL, coupling_strength REAL NOT NULL, last_co_changed_at INTEGER NOT NULL, ticket_ids TEXT NOT NULL, PRIMARY KEY (repo_a, file_a, repo_b, file_b))` with indexes on `(repo_a, file_a)` and `(repo_b, file_b)`. Canonical invariant: `(repo_a, file_a) < (repo_b, file_b)` and `repo_a != repo_b`.

**`GraphStore` Operations:**
- `update_co_changes(repo_id, co_change_edges, file_activity, commit_tickets=None)`: in a single transaction, clears prior rows for `repo_id` from `co_change_edges`, `file_activity`, and `commit_tickets`, then bulk-inserts the freshly mined records.
- `recompute_cross_repo_ticket_coupling() -> int`: groups `commit_tickets` by `ticket_id`, skips tickets that touch only 1 repository or exceed a per-repo sweep cap (`25` files per repo for a single ticket), forms cross-repo file pairs `(repo_a, file_a) <-> (repo_b, file_b)` with `repo_a < repo_b`, aggregates `shared_ticket_count`, sorted unique `ticket_ids` (JSON list), `last_co_changed_at`, and Jaccard `coupling_strength = shared / (tickets_a + tickets_b - shared)`, and atomically replaces `cross_repo_co_change`.
- `get_co_changed_files(repo_id, file_path, limit=5) -> List[Dict[str, Any]]`: merges intra-repo edges from `co_change_edges` and cross-repo edges from `cross_repo_co_change`, returning entries shaped as `{"repo_id", "file_path", "co_change_count", "coupling_strength", "last_co_changed_at", "cross_repo"}` (plus `"shared_tickets"` when `cross_repo` is `True`), sorted by `(-co_change_count, -coupling_strength, -last_co_changed_at, repo_id, file_path)[:limit]`.
- `get_file_recency(repo_id, file_path) -> Optional[Dict[str, Any]]`: returns `None` when no `file_activity` row exists; otherwise returns `{"commit_count": int, "last_commit_ts": int, "recency_score": float}` where `recency_score = round(math.exp(-max(0.0, (now - last_commit_ts) / 86400.0) / 90.0), 6)` in `(0.0, 1.0]`.
- `has_file_activity(repo_id) -> bool`: O(1) existence check.
- `delete_repo_data(repo_id)` cleans `co_change_edges`, `file_activity`, `commit_tickets`, and `cross_repo_co_change` (`WHERE repo_a = ? OR repo_b = ?`) alongside `symbols` and `call_edges`; `delete_file_data(repo_id, file_path)` likewise cleans stale per-file entries.

**Git Mining (`RepoManager.mine_git_co_changes`) & Sync Wiring:**
- `RepoManager.mine_git_co_changes(self, repo: Repository, max_commits: int = 500, max_files_per_commit: int = 25) -> Dict[str, List[Dict[str, Any]]]`:
  - Returns empty structure immediately if `root_path` does not exist or `(root_path / ".git").exists()` is `False`.
  - Runs `_run_local_git_readonly(root_path, ["-c", "core.quotePath=false", "log", f"-n{max_commits}", "--format=@@@%H|%ct|%s", "--name-only"])` inside `try/except (OSError, subprocess.SubprocessError)`. Never calls `_run_git` or `run_checked`; returns empty structure on non-zero exit code (such as mock `.git` dirs or empty repos without commits).
  - Parses `@@@<hash>|<ts>|<subject>` blocks, normalizes file paths to POSIX `/`, filters ignored paths via `self.is_path_ignored`, deduplicates per commit, and **skips commits with `len(files) == 0` or `len(files) > max_files_per_commit` (default `25`)**.
  - Extracts ticket IDs from `<subject>` via `re.compile(r"\b[A-Z]{2,10}-\d+\b")`.
  - Computes per-file `commit_count` & `last_commit_ts`, unordered intra-repo pair counts with Jaccard `coupling_strength = co_count / max(1, cnt_a + cnt_b - co_count)`, and per-file ticket records.
- `_sync_repository_impl` in `src/service.py` invokes `mine_git_co_changes` AFTER `commit_file_hashes` (guarded in `try/except Exception` so mining never fails sync) whenever files changed, `force=True`, `previous_commit != repo.commit_hash`, or `not self.graph_store.has_file_activity(repo_id)`. Only writes to `graph_store` and calls `recompute_cross_repo_ticket_coupling()` when mined data is non-empty.

**Query-Time Recency Tie-Breaker & Enrichment (Mock-Safe):**
- In `HybridRetriever.search()`:
  - Memoizes `get_file_recency(repo_id, file_path)` per `(repo_id, file_path)` during the search call. Guards with `callable(get_recency)` and `isinstance(rec, dict)` + `isinstance(rec.get("recency_score"), (int, float))` (excluding `bool`) so `MagicMock` test doubles and missing `file_activity` rows contribute strictly `0.0`.
  - When present, adds `min(0.0005, max(0.0, float(rec["recency_score"]) * 0.0005))` to `base_scores[cid]` before class penalty and hop decay.
  - Memoizes `get_co_changed_files(repo_id, file_path, limit=5)` for final top-`k` results, accepting only `isinstance(co_files, list)` (guarding against `MagicMock`), and passes `co_changed_files=co_files` into `SearchResult`.
- `SearchResult` (`src/models/schema.py`) adds `co_changed_files: List[Dict[str, Any]] = field(default_factory=list)`. `SearchResult.to_dict()` includes `"co_changed_files": self.co_changed_files` ONLY when `self.co_changed_files` is non-empty (leaving default dicts for non-Git repos and `already_seen_in_session` stubs untouched). `context_packager._merge_two_chunks` preserves `co_changed_files` via `replace(prev, ...)`.
- `MultiRepoRAGService.get_symbol_info()` collects and deduplicates `co_changed_files` across unique `(d.repo_id, d.file_path)` pairs from resolved definitions (guarded for `isinstance(..., list)`, capped at 5) and includes `"co_changed_files"` in the returned dict, automatically enriching MCP `get_symbol_definition`, MCP `get_call_hierarchy`, and REST `GET /api/v1/symbols/<name>` without entering `embedding_session()`.

*Alternative considered*: Storing ticket coupling only in memory during a single sync. Rejected because repositories are typically synced one at a time; persisting `commit_tickets` in `graph.db` allows `recompute_cross_repo_ticket_coupling()` to discover cross-repo links whenever any repository syncs.

### 3. Automated Self-Play Evaluation Harness (`scripts/benchmark_from_git.py`)

**Pure-Stdlib Module & CLI Design:**
- Bootstraps repository root onto `sys.path` when executed directly (`python3 scripts/benchmark_from_git.py ...`) while remaining cleanly importable in unit tests (`from scripts.benchmark_from_git import ...`).
- Exported helpers:
  - `sample_commit_queries(repo_roots, max_samples=100, seed=42, max_commits_per_repo=500, max_files_per_commit=15) -> List[Dict[str, Any]]`:
    - Iterates `sorted(repo_roots.items())`, invokes local read-only `git -c core.quotePath=false log --no-merges -n {max_commits_per_repo} --format=@@@%H|%P|%s --name-only` (with `GIT_ALLOW_PROTOCOL=""`, `GIT_TERMINAL_PROMPT="0"`, `GIT_NO_LAZY_FETCH="1"`).
    - Skips merge commits (`len(parents.split()) > 1` or `Merge ` prefix), WIP/trivial subjects (`< 10` chars, `< 2` word tokens, or matching `^(wip|fixup!|squash!|tmp|temp|lint|format|fmt|typo|bump|merge\b|initial commit|update readme)\b`), and commits touching `0` or `> 15` files.
    - Strips optional leading conventional-commit / ticket prefixes only when the cleaned remainder still has `>= 10` characters; emits `{"repo_id", "commit_hash", "query", "expected_files"}` and samples deterministically via `random.Random(seed)`.
  - `compute_mrr(retrieved_files, expected_files, k) -> float`: reciprocal rank `1 / rank` of first item in `retrieved_files[:k]` present in `set(expected_files)`, else `0.0`.
  - `compute_recall(retrieved_files, expected_files, k) -> float`: `len(set(retrieved_files[:k]) & set(expected_files)) / len(set(expected_files))` (or `0.0` when `expected_files` is empty).
  - `compute_ndcg(retrieved_files, expected_files, k) -> float`: binary DCG counting each unique expected file at most once across `retrieved_files[:k]` divided by IDCG for `min(len(expected_set), k)` (guarantees `[0.0, 1.0]` even when multiple chunks come from the same file).
  - `compute_percentile(values, pct) -> float`: sorted linear-interpolation percentile (`0.0` if empty).
  - `run_benchmark(service, samples, top_k=8, rerank=None) -> Dict[str, Any]`: executes each sample via `service.search(query=..., repo_ids=[repo_id], top_k=top_k)` (forwarding `rerank` only when `rerank is not None`), records `time.perf_counter()` ms latencies, and returns aggregate `sample_count`, `top_k`, `mrr@1`, `mrr@5`, `mrr@8`, `recall@1`, `recall@5`, `recall@8`, `ndcg@8`, `latency_ms: {"p50", "p95", "p99", "mean"}`, and `per_repo` breakdowns.
- CLI (`main(argv=None) -> int`): initializes `MultiRepoRAGService(data_dir=args.data_dir, allow_multi_instance=True)` in a `try/finally: service.shutdown()` block, builds `repo_roots = {r.repo_id: service.repo_manager.get_repo_root_path(r) for r in service.list_repositories()}`, samples commits with `sample_commit_queries(repo_roots, max_samples=args.samples, seed=args.seed)`, and evaluates via `run_benchmark`. Accepts `--data-dir`, `--samples`, `--top-k`, `--seed`, `--rerank` / `--no-rerank`, `--output`, `--min-mrr`, `--min-recall`, and `--max-p95-ms`. Checks gates against `mrr@8`, `recall@8`, and `latency_ms["p95"]`, adds `"passed"` and `"gate_failures"` to the JSON output, writes `--output` if provided, prints JSON to stdout, and exits `0` on pass or `1` on gate failure.

## Risks / Trade-offs

- **[Risk] Ollama reranker latency on CPU or unavailable model** → Mitigation: Strictly opt-in (`RERANKER_ENABLED` defaults falsy), capped at `30` candidates, enforced `15s` cumulative deadline across requests, and immediate fallback to exact Stage-2 RRF order on timeout or error.
- **[Risk] Ollama version differences on `/api/generate` `logprobs` support** → Mitigation: Parse `logprobs` / `top_logprobs` when present for continuous `[0, 1]` probabilities, and fall back to parsing numeric scores or `"yes"`/`"no"` text responses with deterministic rank tie-breakers on older Ollama releases.
- **[Risk] `MagicMock` `graph_store` in unit tests returning truthy mocks for new methods** → Mitigation: Explicitly check `isinstance(rec, dict)` with numeric non-bool `recency_score` and `isinstance(co_files, list)` in `HybridRetriever` and `MultiRepoRAGService`, ensuring mocks behave identically to empty history.
- **[Risk] Regression in checked Git/SSH sync tests (`run_checked` call assertions)** → Mitigation: Use `_run_local_git_readonly` exclusively inside `mine_git_co_changes`, run mining only after index persistence in `_sync_repository_impl`, and catch all errors so sync never fails due to history mining.
- **[Risk] Quadratic pair explosion on huge commits or monorepo tickets** → Mitigation: Hard cap of `25` files per commit in `mine_git_co_changes` and `25` files per `(ticket_id, repo_id)` in `recompute_cross_repo_ticket_coupling`, plus `max_commits=500` window.

## Migration Plan

- **Schema migration**: `GraphStore._init_db()` creates the four new tables and their indexes via `CREATE TABLE IF NOT EXISTS` on startup against existing `graph.db` files with zero downtime or destructive migration.
- **Backfill**: Existing Git repositories automatically populate `co_change_edges`, `file_activity`, `commit_tickets`, and `cross_repo_co_change` on their next `sync_repository` run (even when HEAD has not advanced, via the `not has_file_activity(repo_id)` trigger).
- **Rollback**: Disabling `RERANKER_ENABLED` immediately reverts search to Stage-2 RRF; dropping or ignoring the additive tables leaves `symbols` and `call_edges` completely intact.
