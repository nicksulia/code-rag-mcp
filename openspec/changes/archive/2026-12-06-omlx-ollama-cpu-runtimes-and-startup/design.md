# Design

## Context

`code-rag-mcp` targets zero-dependency Python 3 stdlib execution across local developer machines and CI environments. Right now:
- `src/indexer/embeddings.py` provides `OllamaEmbeddingEngine`, `UnslothEmbeddingEngine`, `GeminiEmbeddingEngine`, `OpenAIEmbeddingEngine`, and `AdvancedSubwordNeuralEngine` (`dim=384`), but `src/service.py` unconditionally passes `OLLAMA_EMBEDDING_MODEL` / `DEFAULT_OLLAMA_EMBEDDING_MODEL` and `OLLAMA_HOST` into `EmbeddingFactory.create()`, masking other providers' defaults.
- `src/cli/main.py` sets `--embedding-provider` `default="ollama"`, overriding `$EMBEDDING_PROVIDER`, and lacks `"omlx"` / `"offline"` choices.
- `src/retriever/reranker.py` implements only `OllamaCrossEncoderReranker` (`POST /api/generate` up to 30 serial requests) with no `/v1/rerank` client and no optional CPU-only ONNX fallback.
- `start_server()` (`src/server/api.py`) and `serve --port` (`src/cli/main.py`) default to port `8000`, colliding with `oMLX` (and vLLM/FastAPI).

See [proposal.md](./proposal.md) and the delta specs under `specs/` for the normative requirements.

## Goals / Non-Goals

**Goals:**
- Support **oMLX** (`OMLXEmbeddingEngine` + `OMLXCrossEncoderReranker`), **Ollama** (`OllamaEmbeddingEngine` + `OllamaCrossEncoderReranker`), explicit **CPU `offline`** (`AdvancedSubwordNeuralEngine`), and optional lazy **CPU ONNX** reranking (`OnnxCpuCrossEncoderReranker`) cleanly side-by-side.
- Preserve zero required external Python dependencies across default imports, CLI, MCP, and REST API.
- Prevent `8000` port collision by switching the `serve` default port to `8001` (with `RAG_PORT` override and fail-fast bind errors).
- Add pre-startup probing, provenance-aware TTY selection for `serve`, and safe child-process lifecycle management for auto-starting `omlx serve`.

**Non-Goals:**
- Changing the SQLite storage schemas (`vectors_v2.db`, `bm25f_v2.db`, `graph.db`, `catalog.db`) or `SearchResult` wire payload structure.
- Silently auto-incrementing server ports on bind conflicts (breaks static IDE/agent MCP URLs).
- Making `flashrank` or `onnxruntime` mandatory runtime dependencies in `requirements.txt`.
- Prompting interactively during `mcp` (stdio), CI/non-TTY runs, or explicit `--embedding-provider` / `EMBEDDING_PROVIDER` invocations.

## Decisions

### 1. `OMLXEmbeddingEngine` & Provider-Isolated `MultiRepoRAGService` (`src/indexer/embeddings.py`, `src/service.py`)

- **URL Normalization & Optional Auth**:
  - Normalize `base_url` from explicit `base_url` / `host` arg -> `OMLX_HOST` -> `OMLX_BASE_URL` -> `"http://127.0.0.1:8000/v1"`. Strip trailing slashes and append `/v1` when missing so both `http://127.0.0.1:8000` and `http://127.0.0.1:8000/v1` target `{base_url}/embeddings` and `{base_url}/models`.
  - Resolve `model` via `model` arg -> `OMLX_EMBEDDING_MODEL` -> `DEFAULT_OMLX_EMBEDDING_MODEL = "Qwen3-Embedding-0.6B"`.
  - Resolve `api_key` via `api_key` arg -> `OMLX_API_KEY` -> `None`. Include `"Authorization": f"Bearer {self.api_key}"` ONLY when `self.api_key` is non-empty (local unauthenticated oMLX instances do not receive fake headers).
- **Parity with `OllamaEmbeddingEngine`**:
  - Subclass `(_CachedRemoteQueryMixin, BaseEmbeddingEngine)` so asymmetric Qwen3 query formatting (`format_query_instruction`), single batched `encode_query_dual([q_sig, q_body])`, 512-entry thread-safe LRU caching keyed by `(model, query)`, and non-cached degraded fallback protection work identically.
  - Reuse `_post_json` / `_TRANSIENT_RETRY_DELAYS = (0.25, 0.75)` for bounded transient HTTP `5xx` / `408` / `429` / timeout retries.
  - Implement `_is_strict_mode`, `_record_resolved_dim`, `set_dimension_provider`, and lazy `dimension` property matching `OllamaEmbeddingEngine` (never probing or loading weights inside `__init__`, `is_model_available()`, or `ensure_model_ready()`).
  - Implement `is_server_online()`, `list_local_models()`, `is_model_available()`, and `ensure_model_ready()` via `GET {base_url}/models` (extracting `[m["id"] for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]`).
  - Implement `attach_lifecycle()` + `_note_loaded()` for `EmbeddingLifecycle` telemetry, and `unload_model()` returning a non-destructive runtime-managed result (`oMLX` manages its own model pool and SSD cache rather than Ollama's `keep_alive=0`).
- **`EmbeddingFactory` & `MultiRepoRAGService` Fix**:
  - Register `"omlx"` -> `OMLXEmbeddingEngine` and `"offline"` -> `AdvancedSubwordNeuralEngine` in `EmbeddingFactory.create()`.
  - Update `MultiRepoRAGService.__init__(..., omlx_host=None, omlx_api_key=None, reranker_provider=None)` to resolve provider-specific `model`, `host`, and kwargs per `self.embedding_provider` rather than passing `DEFAULT_OLLAMA_EMBEDDING_MODEL` / `OLLAMA_HOST` globally.

### 2. Multi-Backend Stage-3 Cross-Encoder Reranker (`src/retriever/reranker.py`, `src/retriever/hybrid_retriever.py`, `src/service.py`)

- **`OMLXCrossEncoderReranker(BaseReranker)`**:
  - Issues one batched `POST {base_url}/rerank` call with `{"model": self.model, "query": query, "documents": [doc_text...], "top_n": len(pool)}` over up to `max_candidates` (`<= 30`) candidates within a strict `timeout <= 15.0s`.
  - Parses standard OpenAI/Jina/Cohere/oMLX/llama-server/vLLM/TEI payloads (`data.get("results")` or `data.get("data")`), extracting `{index, relevance_score}` (or `score`), validating `0 <= index < len(pool)`, normalizing/clamping finite scores to `[0.0, 1.0]` (using sigmoid normalization if a runtime emits raw logits outside `[0, 1]`, or keeping `[0, 1]` probabilities verbatim so rank ordering is strictly preserved), and filling any unreturned indices behind scored ones or falling back cleanly to `cand_list[:top_k]` on HTTP/network/timeout/schema errors.
- **`OnnxCpuCrossEncoderReranker(BaseReranker)`**:
  - Configurable via `ONNX_RERANKER_MODEL` (default `"ms-marco-MiniLM-L-12-v2"`), `ONNX_CACHE_DIR`, `max_candidates <= 30`, `timeout <= 15.0s`.
  - Keeps `import flashrank` strictly lazy inside a helper called only during `rerank()` (never at module import or `__init__`), guaranteeing zero import-time failures when `flashrank` / `onnxruntime` is absent.
  - Checks elapsed deadline against `self.timeout` and logs an actionable warning before falling back cleanly to `cand_list[:top_k]` if the package is missing, initialization fails, or scoring errors.
- **`create_reranker(...)` & `HybridRetriever`**:
  - `create_reranker(provider=None, embedding_provider=None, **kwargs)` resolves `provider or os.environ.get("RERANKER_PROVIDER") or ("omlx" if embedding_provider == "omlx" else "ollama")`.
  - `HybridRetriever.__init__` accepts optional `reranker_provider: Optional[str] = None` and `embedding_provider: Optional[str] = None` alongside existing `reranker` / `reranker_enabled`, passing them to `create_reranker(...)` inside `_get_reranker()`. When omitted, default behavior remains `OllamaCrossEncoderReranker()`.

### 3. Port `8001` Default & Fail-Fast Bind Conflict (`src/server/api.py`, `src/cli/main.py`)

- Change `start_server(..., port: int = 8001)` default in `src/server/api.py` and `--port` default in `src/cli/main.py` (`resolve_server_port(cli_port=None)` checking explicit CLI `--port` -> `RAG_PORT` env var validated in `1..65535` -> `8001`).
- Keep `listener_is_loopback` and dynamic same-port `Origin` / `Host` checks unchanged (they already inspect `bound_port` dynamically).
- On `OSError` during `server_bind()` (e.g., `errno.EADDRINUSE`), fail fast with an explicit error identifying the host/port and advising `--port` or `RAG_PORT`—never silently auto-incrementing.
- Note: `tests/http_fixture.py` / unit tests using `port=0` remain unaffected; any tests hardcoding `8000` for default server port assertions are checked and updated carefully.

### 4. Interactive Pre-Startup Runtime Selector & Managed oMLX Launcher (`src/cli/runtime_startup.py`, `src/cli/main.py`)

- **CLI Flag Fixes**:
  - Update `--embedding-provider` to `choices=["ollama", "omlx", "offline", "subword", "unsloth", "vllm", "gemini", "openai"]` and `default=None` so `$EMBEDDING_PROVIDER` works when the CLI flag is omitted!
  - Add `--omlx-host`, `--omlx-api-key`, `--reranker-provider` (`choices=["ollama", "omlx", "onnx", "cpu", "flashrank"]`, `default=None`), and on `serve`: `--auto-start-runtime` and `--non-interactive`.
- **Pre-Startup Module (`src/cli/runtime_startup.py`)**:
  - `probe_local_runtimes(omlx_host, ollama_host, omlx_api_key=None, timeout=1.0)` probes both loopback endpoints and discovers local executables (`omlx`, `/Applications/oMLX.app/Contents/MacOS/omlx-cli`, `ollama`).
  - `should_run_interactive_selector(command, stdin_isatty, stdout_isatty, explicit_provider, non_interactive, env)` returns `True` ONLY when `command == "serve"`, both `stdin` and `stdout` are TTYs, `non_interactive` is `False`, `explicit_provider is None`, and `EMBEDDING_PROVIDER` env is unset/empty.
  - When interactive selection runs, reads `IndexProvenanceStore(resolve_data_dir(data_dir)).all()` to display indexed provenance and warns if picking a different runtime will trigger re-embedding. Displays numbered options for oMLX (running or auto-start), Ollama, and CPU `offline` mode, plus optional model selection if the chosen runtime reports multiple models and no model override is configured.
  - `ManagedRuntimeProcess` wraps `subprocess.Popen([omlx_bin, "serve", "--port", str(omlx_port)], ...)` (polling `GET {base_url}/models` every `0.25s` up to `15s` and verifying the child did not exit prematurely). It stops the child (`terminate()`, bounded wait, `kill()` fallback) ONLY when started by the current CLI process, inside `cmd_serve`'s `try/finally`.
  - Also supports headless `--auto-start-runtime` / `AUTO_START_RUNTIME=1` when `provider == "omlx"` and oMLX is offline.
- **Engine Startup Notice (`check_and_ensure_embedding_engine`)**:
  - Branch cleanly across `OMLXEmbeddingEngine`, `OllamaEmbeddingEngine`, and local `AdvancedSubwordNeuralEngine` (`offline`/`subword`) so each provider reports accurate status and troubleshooting commands.

## Risks / Trade-offs

- **[Risk] Changing default `--embedding-provider` from `"ollama"` to `None` breaks code expecting `args.embedding_provider` to be `"ollama"`** → **Mitigation**: Resolve `effective_provider` explicitly after parsing (`args.embedding_provider or os.environ.get("EMBEDDING_PROVIDER") or "ollama"` when non-interactive) before calling `MultiRepoRAGService`, and test CLI defaults explicitly.
- **[Risk] Interactive prompts leak into `mcp` stdio JSON-RPC stream or automated test runners** → **Mitigation**: Hard gate interactive selection exclusively to `command == "serve"` AND `stdin.isatty() and stdout.isatty()` AND no `--non-interactive` AND no pinned `--embedding-provider`/`EMBEDDING_PROVIDER`; send any diagnostic warnings to `stderr` or only inside `serve`.
- **[Risk] Port `8001` default shift surprises existing tests or docs** → **Mitigation**: Audit tests for hardcoded `8000` assumptions (`test_api_*`, `test_cli_*`, `test_mcp_http_transport.py`) and leave `8000` strictly as oMLX's default while updating `README.md` in Proposal 2 (and noting the `mcp-http-transport` spec's `:8000` example ports remain illustrative port-matching scenarios).
- **[Risk] Auto-starting `omlx serve` kills an external user-managed daemon or leaks an orphan process** → **Mitigation**: Track `owned_by_us = True` ONLY when `ManagedRuntimeProcess` spawned the subprocess itself (never attaching to pre-existing servers) and terminate in `finally` on `KeyboardInterrupt`/`SystemExit`.

## Migration Plan

- Purely additive and backward-compatible on databases (`vectors_v2.db`, `bm25f_v2.db`, `graph.db`, `catalog.db`, `index_meta.json`).
- Existing Ollama users running via `EMBEDDING_PROVIDER=ollama` or non-TTY scripts experience identical behavior on Ollama, with the HTTP daemon now listening on port `8001` (override back to `8000` via `RAG_PORT=8000` or `--port 8000` if needed).
- Switching an existing Ollama-indexed `data/` directory to `omlx` automatically flags repositories as stale in `IndexProvenanceStore` and re-embeds on first search or `sync --force`.
