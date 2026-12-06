# Spec Delta: retrieval-quality

## MODIFIED Requirements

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
