# Proposal: Dual oMLX + Ollama Local Runtimes, Optional CPU Reranker, Port 8001, and Pre-Startup Selector

## Why

On Apple Silicon macOS machines, **oMLX** accelerates `Qwen3-Embedding-0.6B` and `Qwen3-Reranker-0.6B` via Metal unified memory and exposes a native OpenAI-compatible `POST /v1/rerank` endpoint that evaluates up to 30 candidates in a single batched HTTP call instead of Ollama's 30 serial `/api/generate` requests. However, `code-rag-mcp` currently has four gaps preventing seamless `omlx`, `ollama`, and CPU-only operation:
1. **Hardwired Ollama defaults and missing oMLX support**: `MultiRepoRAGService.__init__` (`src/service.py`) unconditionally passes `OLLAMA_EMBEDDING_MODEL` / `DEFAULT_OLLAMA_EMBEDDING_MODEL` and `OLLAMA_HOST` into `EmbeddingFactory.create()`, `src/cli/main.py` sets `--embedding-provider` `default="ollama"` (masking `$EMBEDDING_PROVIDER`), and there is no dedicated `omlx` embedding or `/v1/rerank` cross-encoder implementation.
2. **Single reranker runtime**: `HybridRetriever` hardwires `OllamaCrossEncoderReranker` with no `RERANKER_PROVIDER` routing for `omlx` (`/v1/rerank`) or optional zero-required-dependency CPU-only ONNX cross-encoder reranking (`flashrank` / `onnxruntime` when installed).
3. **Port 8000 collision with oMLX**: Both `oMLX` and `code-rag-mcp serve` default to port `8000`, forcing manual `--port` overrides or colliding on startup.
4. **No pre-startup runtime discovery or managed launcher**: Starting `serve` without pinned environment variables gives users no interactive way to choose between a running/stopped oMLX runtime, Ollama, or explicit CPU `offline` mode, nor any option to auto-launch `omlx serve` safely.

## What Changes

- **Dual Local Runtime Support (`omlx` + `ollama`) & Explicit `offline` CPU Mode** (`src/indexer/embeddings.py`, `src/service.py`):
  - Add `OMLXEmbeddingEngine(_CachedRemoteQueryMixin, BaseEmbeddingEngine)` using stdlib `urllib.request` against `{base_url}/embeddings` and `{base_url}/models` (normalizing `OMLX_HOST`/`OMLX_BASE_URL` default `http://127.0.0.1:8000/v1`, optional `OMLX_API_KEY` Bearer auth, `OMLX_EMBEDDING_MODEL` default `Qwen3-Embedding-0.6B`, asymmetric Qwen3 query instructions + 512-entry LRU query cache, `2` transient retries at `0.25s`/`0.75s`, and active non-fallback dimension protection).
  - Register `"omlx"` -> `OMLXEmbeddingEngine` and `"offline"` -> `AdvancedSubwordNeuralEngine` (explicit CPU-only zero-dep mode) in `EmbeddingFactory.create()`.
  - Fix `MultiRepoRAGService.__init__` so provider-specific defaults resolve cleanly without leaking Ollama model/host defaults onto `omlx`, `offline`, or other providers, while preserving `(provider, model)` tracking in `IndexProvenanceStore` and adding optional `omlx_host`, `omlx_api_key`, and `reranker_provider` constructor parameters.
- **Multi-Backend Stage-3 Cross-Encoder Reranking (`omlx`, `ollama`, optional CPU `onnx`)** (`src/retriever/reranker.py`, `src/retriever/hybrid_retriever.py`, `src/service.py`):
  - Add `OMLXCrossEncoderReranker(BaseReranker)` using a single batched `POST {base_url}/rerank` request (`OMLX_RERANKER_MODEL` default `Qwen3-Reranker-0.6B`, `<= 30` candidates, `<= 15.0s` timeout, graceful RRF fallback).
  - Add `OnnxCpuCrossEncoderReranker(BaseReranker)` with strictly lazy optional import of `flashrank` (only on `rerank()` execution when `RERANKER_PROVIDER` is `onnx`/`cpu`/`flashrank`, zero required third-party packages), configurable via `ONNX_RERANKER_MODEL` (default `ms-marco-MiniLM-L-12-v2`) and `ONNX_CACHE_DIR`, with clean fallback to Stage-2 RRF order if missing or failing.
  - Add `create_reranker(provider=None, embedding_provider=None, ...)` resolving explicit `provider` -> `RERANKER_PROVIDER` -> `"omlx"` when `embedding_provider == "omlx"` else `"ollama"`.
- **Default HTTP Server Port `8001` with `RAG_PORT` Override** (`src/server/api.py`, `src/cli/main.py`):
  - Change default HTTP listener port from `8000` to `8001` with `RAG_PORT` environment variable fallback (validating integer range `1..65535`), and handle bind conflicts (`EADDRINUSE`) with fail-fast actionable diagnostics rather than silent port auto-incrementing.
- **Interactive Pre-Startup Runtime Selector & Managed oMLX Launcher** (`src/cli/runtime_startup.py`, `src/cli/main.py`):
  - Change CLI `--embedding-provider` `default` to `None` (adding `"omlx"` and `"offline"` choices) so `$EMBEDDING_PROVIDER` is respected, and add `--omlx-host`, `--omlx-api-key`, `--reranker-provider`, `--auto-start-runtime` (`AUTO_START_RUNTIME=1`), and `--non-interactive`.
  - Add fast loopback probing (`probe_local_runtimes`), provenance-aware TTY runtime/model selection strictly gated to interactive `serve` (never prompting in `mcp` stdio, CI/non-TTY, or pinned configurations), and `ManagedRuntimeProcess` to launch `omlx serve` / `omlx-cli serve` when requested and clean up only CLI-spawned child processes on exit.
  - Update `check_and_ensure_embedding_engine()` to report `omlx`, `ollama`, and `offline` engines accurately.

## Capabilities

### New Capabilities

_(None — all requirements extend existing tracked capabilities.)_

### Modified Capabilities

- `hybrid-indexing`: Add `OMLXEmbeddingEngine` (`/v1/embeddings` and `/v1/models`), explicit `"offline"` alias for `AdvancedSubwordNeuralEngine`, provider-isolated defaults in `MultiRepoRAGService`, and extend asymmetric Qwen3 query batching, transient retry, and active-dimension guards across `omlx` and `ollama`.
- `retrieval-quality`: Extend optional Stage-3 cross-encoder reranking with `OMLXCrossEncoderReranker` (`POST /v1/rerank`), lazy optional `OnnxCpuCrossEncoderReranker` (`flashrank` CPU mode), and `create_reranker` routing via `RERANKER_PROVIDER`.
- `embedding-model-lifecycle`: Add default server port `8001` with `RAG_PORT` override and fail-fast conflict reporting, plus the interactive pre-startup runtime selector and optional managed oMLX child launcher.

## Impact

- **New modules**: `src/cli/runtime_startup.py`, unit tests under `tests/`.
- **Modified modules**: `src/indexer/embeddings.py`, `src/retriever/reranker.py`, `src/retriever/hybrid_retriever.py`, `src/retriever/__init__.py`, `src/service.py`, `src/server/api.py`, `src/cli/main.py`.
- **Dependencies & Compatibility**: Zero new required runtime dependencies (`flashrank` / `onnxruntime` are strictly lazy optional imports only when `RERANKER_PROVIDER=onnx|cpu|flashrank` and `rerank` is active). Existing `ollama`, `subword`, `unsloth`, `vllm`, `gemini`, and `openai` configurations remain intact; `mcp` stdio remains strictly non-interactive.
