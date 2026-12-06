# Proposal

## Why

After P1 (structural chunking, calibrated fusion, intent routing, and incremental sync) and P2 (polyglot cross-repo contracts, contextual prefixes, PPR repo maps, and session-aware packaging), three high-leverage retrieval-quality gaps remain: first-stage bi-encoder + BM25F fusion lacks an optional local cross-encoder reranker for hard semantic queries, retrieval and symbol inspection lack git-evolutionary co-change coupling and recency awareness, and the project lacks an automated self-play benchmark harness to measure MRR/Recall/NDCG and latency regressions against real repository commit history.

## What Changes

- **Optional Stage-3 local cross-encoder reranking**: Add a pluggable `BaseReranker` abstraction and `OllamaCrossEncoderReranker` (defaulting to `dengcao/Qwen3-Reranker-0.6B:Q8_0` via `OLLAMA_HOST`, strictly opt-in via `RERANKER_ENABLED` or per-query `rerank=True`, 15s bounded timeout, 30-candidate cap, and graceful fallback to RRF order on any network/timeout error). Wire optional `rerank` through `HybridRetriever.search`, `MultiRepoRAGService.search`, MCP `search_codebases`, and REST `POST /api/v1/search`, preserving `ChunkClass` path demotion and `hop_decay` after reranking.
- **Git-evolutionary co-change graph and recency tie-breaking**: Extend `graph.db` with `co_change_edges`, `file_activity`, `commit_tickets`, and `cross_repo_co_change` tables (with cleanup on repository deletion). Add `RepoManager.mine_git_co_changes()` using strictly read-only local git inspection (`_run_local_git_readonly`, never calling checked remote git helpers or failing sync on non-git/mocked checkouts) to mine up to 500 commits while skipping bulk commits touching more than 25 files, extract intra-repo file pairs, commit recency, and ticket IDs (`\b[A-Z]{2,10}-\d+\b`), and recompute cross-repo ticket coupling during sync. Surface `co_changed_files` on `MultiRepoRAGService.get_symbol_info()` (backing MCP `get_symbol_definition`, MCP `get_call_hierarchy`, and REST `GET /api/v1/symbols/<name>`) and conditionally on `SearchResult.to_dict()` only when non-empty, plus a subtle recency tie-breaker (`<= 0.0005`) applied only when `file_activity` data exists.
- **Self-play git commit evaluation harness**: Add pure-stdlib CLI and importable benchmark utilities in `scripts/benchmark_from_git.py` that sample clean historical commits across indexed git repositories, evaluate retrieval quality (`mrr@1/5/8`, `recall@1/5/8`, `ndcg@8`), latency percentiles (`p50`, `p95`, `p99`), and per-repository breakdowns, and enforce optional CI threshold gates (`--min-mrr`, `--min-recall`, `--max-p95-ms`) with non-zero exit codes on gate failure.

## Capabilities

### New Capabilities

<!-- None: all behavioral requirements extend existing CLI-tracked capabilities. -->

### Modified Capabilities

- `retrieval-quality`: Add requirements for optional Stage-3 local cross-encoder reranking, git-evolutionary co-change coupling and recency tie-breaking, and the automated retrieval benchmark harness from git history.
- `mcp-server`: Add requirements for optional `rerank` control on `search_codebases` and additive `co_changed_files` enrichment on search results (omitted when empty) and symbol inspection tools.
- `mcp-http-transport`: Modify the `stdio transport unchanged` requirement to guarantee parity of the optional `rerank` parameter on `search_codebases` and additive `co_changed_files` enrichment across both stdio and HTTP `/mcp` transports without changing framing, protocol negotiation, or authentication behavior.

## Impact

- **New modules**: `src/retriever/reranker.py`, `scripts/benchmark_from_git.py`, `tests/test_p3_reranker_cochange_benchmark.py`.
- **Modified modules**: `src/retriever/__init__.py`, `src/retriever/hybrid_retriever.py`, `src/indexer/graph_store.py`, `src/ingestion/repo_manager.py`, `src/models/schema.py`, `src/service.py`, `src/mcp/server.py`, `src/server/api.py`.
- **Compatibility & Dependencies**: Zero new third-party runtime dependencies (uses Python standard library `urllib.request`, `sqlite3`, `subprocess`, `argparse`, `json`, `math`, `random`, `time`). Reranking is disabled by default (`RERANKER_ENABLED` falsy), `SearchResult.to_dict()` omits `co_changed_files` when empty, `MultiRepoRAGService.search` forwards `rerank` to `self.retriever.search` only when explicitly provided (`rerank is not None`) so existing retriever test doubles keep working untouched, and git co-change mining uses read-only `_run_local_git_readonly` so checked Git/SSH sync contracts remain unchanged.
