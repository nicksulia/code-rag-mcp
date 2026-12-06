# Tasks

## 1. oMLX + Ollama + Offline Embedding Runtimes & Service Provider Resolution

- [x] 1.1 Implement `OMLXEmbeddingEngine(_CachedRemoteQueryMixin, BaseEmbeddingEngine)` and `DEFAULT_OMLX_EMBEDDING_MODEL = "Qwen3-Embedding-0.6B"` in `src/indexer/embeddings.py` with normalized `/v1` base URL resolution (`OMLX_HOST` / `OMLX_BASE_URL` default `http://127.0.0.1:8000/v1`), optional `Authorization: Bearer <OMLX_API_KEY>`, lazy `/models` readiness checks, index-ordered `/embeddings` batching, asymmetric Qwen3 query batching + 512-entry LRU cache, bounded transient retry (`0.25s`, `0.75s`), active non-fallback dimension guard, and `EmbeddingLifecycle` integration. Update `EmbeddingFactory.create()` to accept `"omlx"` and `"offline"` (alias for `"subword"`).
- [x] 1.2 Fix `MultiRepoRAGService.__init__` in `src/service.py` to resolve provider-specific host, model, and auth defaults cleanly (`omlx`, `ollama`, `offline`/`subword`, `unsloth`/`vllm`/`openai-compatible`, `gemini`, `openai`) without leaking Ollama defaults onto non-Ollama providers, and add optional `omlx_host`, `omlx_api_key`, and `reranker_provider` parameters while preserving `(provider, model)` provenance tracking.
- [x] 1.3 Add unit tests in `tests/test_omlx_and_runtime_startup.py` (or `tests/test_embedding_lifecycle.py`) verifying `OMLXEmbeddingEngine` URL/auth handling, Qwen3 dual-query caching, batch ordering, transient retries, dimension guard, lazy readiness checks, `offline` CPU mode, and `MultiRepoRAGService` provider isolation + provenance switching.

## 2. Multi-Backend Stage-3 Cross-Encoder Reranker (`omlx`, `ollama`, optional CPU `onnx`)

- [x] 2.1 Implement `OMLXCrossEncoderReranker` (`POST {base_url}/rerank`, `OMLX_RERANKER_MODEL` default `Qwen3-Reranker-0.6B`), lazy optional `OnnxCpuCrossEncoderReranker` (`RERANKER_PROVIDER` in `onnx`/`cpu`/`flashrank`, `ONNX_RERANKER_MODEL` default `ms-marco-MiniLM-L-12-v2`, zero required third-party packages), and `create_reranker(provider=None, embedding_provider=None, ...)` in `src/retriever/reranker.py` and export them from `src/retriever/__init__.py`.
- [x] 2.2 Wire `reranker_provider` and `embedding_provider` into `HybridRetriever` (`src/retriever/hybrid_retriever.py`) and `MultiRepoRAGService` (`src/service.py`), preserving opt-in default (`rerank` off unless requested or `RERANKER_ENABLED` truthy), `<= 30` candidate cap, `<= 15s` timeout, post-rerank `ChunkClass`/`hop_decay` multiplication, and Stage-2 RRF fallback on errors or missing optional ONNX dependencies.
- [x] 2.3 Add unit tests verifying `OMLXCrossEncoderReranker` batched `/v1/rerank` scoring + malformed/timeout fallback, `OnnxCpuCrossEncoderReranker` mocked ONNX scoring + graceful missing-package fallback without `ImportError`, and `create_reranker` routing parity with `HybridRetriever`.

## 3. Default HTTP Port `8001` & Interactive Pre-Startup Runtime Selector

- [x] 3.1 Update default server port from `8000` to `8001` in `start_server()` (`src/server/api.py`) and CLI `serve` (`src/cli/main.py`), add `RAG_PORT` validation/fallback when `--port` is omitted, and add fail-fast conflict handling on bind errors (`EADDRINUSE`) without silent port auto-increment.
- [x] 3.2 Create `src/cli/runtime_startup.py` implementing fast loopback probing (`probe_local_runtimes`), provenance-aware interactive TTY runtime/model selection strictly gated to interactive `serve` (`should_run_interactive_selector`), and `ManagedRuntimeProcess` for launching/shutting down `omlx serve` / `omlx-cli serve` when requested or enabled via `--auto-start-runtime` / `AUTO_START_RUNTIME=1`.
- [x] 3.3 Update `src/cli/main.py` to change `--embedding-provider` default to `None` (supporting `"omlx"` and `"offline"` and honoring `$EMBEDDING_PROVIDER`), add `--omlx-host`, `--omlx-api-key`, `--reranker-provider`, `--auto-start-runtime`, and `--non-interactive` flags, integrate `resolve_startup_runtime()` + managed child cleanup in `serve`, and update `check_and_ensure_embedding_engine()` for `omlx`, `ollama`, and `offline`.
- [x] 3.4 Add unit/CLI tests covering `8001` default + `RAG_PORT` + bind conflict diagnostics, non-interactive guard for `mcp` and non-TTY/pinned runs, interactive TTY selection across oMLX/Ollama/`offline`, and managed oMLX child launch/cleanup without touching external processes.

## 4. Verification

- [x] 4.1 Run targeted runtime, reranker, port, and CLI startup tests (`python3 -m unittest tests.test_omlx_and_runtime_startup tests.test_embedding_lifecycle tests.test_p3_reranker_cochange_benchmark tests.test_cli_sync tests.test_mcp_http_transport`).
- [x] 4.2 Run the full test suite (`python3 -m unittest discover -s tests -p "test_*.py"`) and confirm 0 failures and 0 errors with zero new required packages.
