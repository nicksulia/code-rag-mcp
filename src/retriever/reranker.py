"""
Optional Stage-3 local cross-encoder reranker abstraction and backends
(Ollama, batched oMLX `/v1/rerank`, and lazy optional CPU ONNX via `flashrank`).

Pure Python standard library (`urllib.request`) with bounded candidate count,
strict cumulative timeout budget, and graceful fallback to Stage-2 RRF order.
"""

from abc import ABC, abstractmethod
import json
import logging
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..models.schema import CodeChunk
from ._reranker_helpers import (
    _extract_yes_no_logprobs,
    _filter_kwargs,
    _parse_indexed_score_items,
    _ScoreSchema,
)

logger = logging.getLogger("rag.retriever.reranker")

DEFAULT_OLLAMA_RERANKER_MODEL = "dengcao/Qwen3-Reranker-0.6B:Q8_0"
DEFAULT_OLLAMA_HOST = "http://localhost:11434"
DEFAULT_OMLX_RERANKER_MODEL = "Qwen3-Reranker-0.6B"
DEFAULT_OMLX_HOST = "http://127.0.0.1:8000/v1"
DEFAULT_ONNX_RERANKER_MODEL = "ms-marco-MiniLM-L-12-v2"
DEFAULT_RERANKER_MAX_CANDIDATES = 30
DEFAULT_RERANKER_TIMEOUT = 15.0

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_LOGPROB_FLOOR = -20.0
_MAX_DOC_CHARS = 1500


def is_reranker_enabled_from_env() -> bool:
    """Return True only when RERANKER_ENABLED is explicitly set to a truthy value."""
    raw = os.environ.get("RERANKER_ENABLED", "")
    return raw.strip().lower() in _TRUTHY_ENV_VALUES


def _clamp_timeout(timeout: float) -> float:
    try:
        parsed = float(timeout)
        if not math.isfinite(parsed) or parsed <= 0:
            parsed = DEFAULT_RERANKER_TIMEOUT
    except (TypeError, ValueError):
        parsed = DEFAULT_RERANKER_TIMEOUT
    return min(DEFAULT_RERANKER_TIMEOUT, max(0.01, parsed))


def _clamp_max_candidates(max_candidates: int) -> int:
    try:
        parsed = int(max_candidates)
    except (TypeError, ValueError):
        parsed = DEFAULT_RERANKER_MAX_CANDIDATES
    return max(1, min(DEFAULT_RERANKER_MAX_CANDIDATES, parsed))


def _format_document(chunk: CodeChunk) -> str:
    header_parts = [f"Repository: {chunk.repo_id}", f"File: {chunk.file_path}"]
    if chunk.symbol_name:
        header_parts.append(f"Symbol: {chunk.symbol_name}")
    body = (chunk.raw_content or "")[:_MAX_DOC_CHARS]
    return " | ".join(header_parts) + "\n" + body


def _normalize_omlx_base_url(host: Optional[str]) -> str:
    raw = (
        (host or "").strip()
        or os.environ.get("OMLX_HOST", "").strip()
        or os.environ.get("OMLX_BASE_URL", "").strip()
        or DEFAULT_OMLX_HOST
    )
    normalized = raw.rstrip("/")
    if "://" not in normalized:
        return normalized if normalized.endswith("/v1") else f"{normalized}/v1"
    parsed = urllib.parse.urlsplit(normalized)
    path = parsed.path.rstrip("/")
    if not path.endswith("/v1"):
        path = f"{path}/v1" if path else "/v1"
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment)
    )


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-x)
        val = 1.0 / (1.0 + z)
    else:
        z = math.exp(x)
        val = z / (1.0 + z)
    return min(1.0, max(0.0, val))


def _normalize_batch_scores(scores_by_idx: Dict[int, float]) -> Dict[int, float]:
    if not scores_by_idx:
        return {}
    # Apply sigmoid across the whole batch when any value falls outside [0, 1]
    # so raw-logit outputs stay monotonically ordered relative to each other.
    all_unit = all(0.0 <= val <= 1.0 for val in scores_by_idx.values())
    if all_unit:
        return {
            idx: min(1.0, max(0.0, float(val))) for idx, val in scores_by_idx.items()
        }
    return {idx: _sigmoid(float(val)) for idx, val in scores_by_idx.items()}


def _finalize_scored_pool(
    pool: Sequence[Tuple[CodeChunk, float]],
    scored_by_idx: Dict[int, float],
    top_k: int,
) -> List[Tuple[CodeChunk, float]]:
    normalized = _normalize_batch_scores(scored_by_idx)
    ranked: List[Tuple[float, int, CodeChunk]] = [
        (score, idx, pool[idx][0]) for idx, score in normalized.items()
    ]
    ranked.sort(key=lambda item: (-item[0], item[1]))

    if len(normalized) < len(pool):
        unreturned_indices = [idx for idx in range(len(pool)) if idx not in normalized]
        min_score = min(normalized.values()) if normalized else 0.0
        if min_score > 0.0:
            ceiling = min_score * 0.1
            step = ceiling / (len(unreturned_indices) + 1)
            for pos, idx in enumerate(unreturned_indices):
                fill_score = max(0.0, ceiling - pos * step)
                ranked.append((fill_score, idx, pool[idx][0]))
        else:
            for idx in unreturned_indices:
                ranked.append((0.0, idx, pool[idx][0]))

    return [(chunk, score) for score, _idx, chunk in ranked[:top_k]]


class BaseReranker(ABC):
    """Abstract interface for Stage-3 cross-encoder candidate rerankers."""

    max_candidates: int = DEFAULT_RERANKER_MAX_CANDIDATES

    @abstractmethod
    def rerank(
        self,
        query: str,
        candidates: Sequence[Tuple[CodeChunk, float]],
        top_k: int,
    ) -> List[Tuple[CodeChunk, float]]:
        """Score and reorder `(chunk, base_score)` candidates descending by relevance."""


class OllamaCrossEncoderReranker(BaseReranker):
    """
    Local Ollama cross-encoder reranker (defaulting to Qwen3-Reranker-0.6B).

    Evaluates at most `max_candidates` (capped at 30) candidates within a strict
    cumulative `timeout` budget (capped at 15.0s), falling back cleanly to the
    original RRF candidate order on any network, timeout, or parsing error.
    """

    def __init__(
        self,
        model: Optional[str] = None,
        host: Optional[str] = None,
        timeout: float = DEFAULT_RERANKER_TIMEOUT,
        max_candidates: int = DEFAULT_RERANKER_MAX_CANDIDATES,
    ):
        self.model = (
            (model or "").strip()
            or os.environ.get("OLLAMA_RERANKER_MODEL", "").strip()
            or DEFAULT_OLLAMA_RERANKER_MODEL
        )
        raw_host = (
            (host or "").strip()
            or os.environ.get("OLLAMA_HOST", "").strip()
            or DEFAULT_OLLAMA_HOST
        )
        self.host = raw_host.rstrip("/")
        self.timeout = _clamp_timeout(timeout)
        self.max_candidates = _clamp_max_candidates(max_candidates)

    @staticmethod
    def _format_document(chunk: CodeChunk) -> str:
        return _format_document(chunk)

    @classmethod
    def _format_prompt(cls, query: str, chunk: CodeChunk) -> str:
        doc_text = cls._format_document(chunk)
        return (
            "<|im_start|>system\n"
            "Judge whether the Document meets the requirements based on the Query "
            'and the Instruct provided. Note that the answer can only be "yes" or "no".'
            "<|im_end|>\n"
            "<|im_start|>user\n"
            "<Instruct>: Given a code search query, retrieve relevant code chunks "
            "that answer the query.\n"
            f"<Query>: {query}\n"
            f"<Document>: {doc_text}<|im_end|>\n"
            "<|im_start|>assistant\n"
            "<think>\n\n</think>\n"
        )

    @staticmethod
    def _parse_relevance_score(data: Any, idx: int, pool_len: int) -> float:
        if not isinstance(data, dict):
            raise ValueError("Reranker payload must be a JSON object")

        lp_yes, lp_no = _extract_yes_no_logprobs(data.get("logprobs"))
        if lp_yes is not None or lp_no is not None:
            yes_val = lp_yes if lp_yes is not None else _LOGPROB_FLOOR
            no_val = lp_no if lp_no is not None else _LOGPROB_FLOOR
            m = max(yes_val, no_val)
            exp_yes = math.exp(yes_val - m)
            exp_no = math.exp(no_val - m)
            prob = exp_yes / (exp_yes + exp_no)
            return min(1.0, max(0.0, prob))

        response_raw = data.get("response")
        if not isinstance(response_raw, str) or not response_raw.strip():
            raise ValueError("Reranker response missing valid score or yes/no text")

        text = response_raw.strip()
        try:
            numeric = float(text)
        except ValueError:
            numeric = None
        if numeric is not None and math.isfinite(numeric) and 0.0 <= numeric <= 1.0:
            return min(1.0, max(0.0, numeric))

        low = text.lower()
        tie_break = (pool_len - idx) * 1e-5
        if low.startswith("yes"):
            return min(1.0, 0.90 + tie_break)
        if low.startswith("no"):
            return min(1.0, 0.10 + tie_break)

        raise ValueError(f"Unparseable reranker response: {text!r}")

    def _score_candidate(
        self,
        query: str,
        chunk: CodeChunk,
        idx: int,
        pool_len: int,
        timeout: float,
    ) -> float:
        url = f"{self.host}/api/generate"
        payload = {
            "model": self.model,
            "prompt": self._format_prompt(query, chunk),
            "stream": False,
            "options": {"temperature": 0, "num_predict": 4},
            "logprobs": True,
            "top_logprobs": 5,
        }
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if urllib.parse.urlsplit(req.full_url).scheme.lower() not in ("http", "https"):
            raise ValueError(f"Unsupported URL scheme: {req.full_url}")
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310  # http/https scheme validated
            status = getattr(resp, "status", 200)
            if status != 200:
                raise urllib.error.HTTPError(
                    url, status, f"HTTP {status}", resp.headers, None
                )
            raw_bytes = resp.read()
        data = json.loads(raw_bytes.decode("utf-8"))
        return self._parse_relevance_score(data, idx=idx, pool_len=pool_len)

    def rerank(
        self,
        query: str,
        candidates: Sequence[Tuple[CodeChunk, float]],
        top_k: int,
    ) -> List[Tuple[CodeChunk, float]]:
        if not candidates or top_k <= 0:
            return []

        cand_list = list(candidates)
        pool = cand_list[: self.max_candidates]
        pool_len = len(pool)
        deadline = time.monotonic() + self.timeout
        scored: List[Tuple[float, int, CodeChunk]] = []

        try:
            for idx, (chunk, _base_score) in enumerate(pool):
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise TimeoutError("Reranker cumulative timeout exceeded")
                score = self._score_candidate(
                    query=query,
                    chunk=chunk,
                    idx=idx,
                    pool_len=pool_len,
                    timeout=remaining,
                )
                if time.monotonic() > deadline:
                    raise TimeoutError("Reranker cumulative timeout exceeded")
                scored.append((score, idx, chunk))
        except Exception as exc:
            close_fn = getattr(exc, "close", None)
            if callable(close_fn):
                close_fn()
            logger.warning(
                "Ollama cross-encoder reranker failed (%s); falling back to Stage-2 RRF order.",
                type(exc).__name__,
            )
            return cand_list[:top_k]

        scored.sort(key=lambda item: (-item[0], item[1]))
        return [(chunk, score) for score, _idx, chunk in scored[:top_k]]


class OMLXCrossEncoderReranker(BaseReranker):
    """
    Batched oMLX / OpenAI-compatible `POST {base_url}/rerank` cross-encoder reranker.

    Evaluates up to `max_candidates` (capped at 30) candidates in a single HTTP
    request within `timeout` (capped at 15.0s) and falls back cleanly to Stage-2
    RRF order on any network, timeout, or schema error.
    """

    def __init__(
        self,
        model: Optional[str] = None,
        host: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = DEFAULT_RERANKER_TIMEOUT,
        max_candidates: int = DEFAULT_RERANKER_MAX_CANDIDATES,
    ):
        self.model = (
            (model or "").strip()
            or os.environ.get("OMLX_RERANKER_MODEL", "").strip()
            or DEFAULT_OMLX_RERANKER_MODEL
        )
        self.base_url = _normalize_omlx_base_url(host)
        self.host = self.base_url
        self.api_key: Optional[str] = (
            (api_key or "").strip()
            or os.environ.get("OMLX_API_KEY", "").strip()
            or None
        )
        self.timeout = _clamp_timeout(timeout)
        self.max_candidates = _clamp_max_candidates(max_candidates)

    @staticmethod
    def _parse_batched_scores(data: Any, pool_len: int) -> Dict[int, float]:
        if not isinstance(data, dict):
            raise ValueError("oMLX rerank response must be a JSON object")
        raw_items = data.get("results")
        if raw_items is None:
            raw_items = data.get("data")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("oMLX rerank response missing non-empty results/data list")
        return _parse_indexed_score_items(
            raw_items,
            pool_len,
            _ScoreSchema(
                id_keys=("index",),
                score_keys=("relevance_score", "score"),
                strict_numeric=True,
                label="oMLX rerank",
            ),
        )

    def rerank(
        self,
        query: str,
        candidates: Sequence[Tuple[CodeChunk, float]],
        top_k: int,
    ) -> List[Tuple[CodeChunk, float]]:
        if not candidates or top_k <= 0:
            return []

        cand_list = list(candidates)
        pool = cand_list[: self.max_candidates]
        docs = [_format_document(chunk) for chunk, _base_score in pool]
        url = f"{self.base_url}/rerank"
        payload = {
            "model": self.model,
            "query": query,
            "documents": docs,
            "top_n": len(pool),
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        deadline = time.monotonic() + self.timeout
        try:
            if urllib.parse.urlsplit(req.full_url).scheme.lower() not in (
                "http",
                "https",
            ):
                raise ValueError(f"Unsupported URL scheme: {req.full_url}")
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # nosec B310  # http/https scheme validated
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise urllib.error.HTTPError(
                        url,
                        status,
                        f"HTTP {status}",
                        getattr(resp, "headers", None),
                        None,
                    )
                raw_bytes = resp.read()
            if time.monotonic() > deadline:
                raise TimeoutError("oMLX reranker cumulative timeout exceeded")
            data = json.loads(raw_bytes.decode("utf-8"))
            scored_by_idx = self._parse_batched_scores(data, len(pool))
        except Exception as exc:
            close_fn = getattr(exc, "close", None)
            if callable(close_fn):
                close_fn()
            logger.warning(
                "oMLX cross-encoder reranker failed (%s); falling back to Stage-2 RRF order.",
                type(exc).__name__,
            )
            return cand_list[:top_k]

        return _finalize_scored_pool(pool, scored_by_idx, top_k)


class OnnxCpuCrossEncoderReranker(BaseReranker):
    """
    Optional CPU-only ONNX cross-encoder reranker backed lazily by `flashrank`.

    Imports `flashrank` only inside `_load_ranker()` during `rerank()`, keeping
    default imports and startups completely free of third-party dependencies.
    """

    def __init__(
        self,
        model: Optional[str] = None,
        cache_dir: Optional[str] = None,
        timeout: float = DEFAULT_RERANKER_TIMEOUT,
        max_candidates: int = DEFAULT_RERANKER_MAX_CANDIDATES,
    ):
        self.model = (
            (model or "").strip()
            or os.environ.get("ONNX_RERANKER_MODEL", "").strip()
            or DEFAULT_ONNX_RERANKER_MODEL
        )
        raw_cache = (cache_dir or "").strip() or os.environ.get(
            "ONNX_CACHE_DIR", ""
        ).strip()
        self.cache_dir: Optional[str] = raw_cache or None
        self.timeout = _clamp_timeout(timeout)
        self.max_candidates = _clamp_max_candidates(max_candidates)
        self._ranker: Any = None

    def _load_ranker(self) -> Tuple[Any, Any]:
        # Strictly lazy import so environments without flashrank/onnxruntime incur zero cost.
        from flashrank import Ranker, RerankRequest

        if self._ranker is None:
            ranker_kwargs: Dict[str, Any] = {"model_name": self.model}
            if self.cache_dir:
                ranker_kwargs["cache_dir"] = self.cache_dir
            self._ranker = Ranker(**ranker_kwargs)
        return self._ranker, RerankRequest

    @staticmethod
    def _parse_flashrank_results(raw_results: Any, pool_len: int) -> Dict[int, float]:
        if not isinstance(raw_results, list) or not raw_results:
            raise ValueError("ONNX CPU reranker returned empty or non-list results")
        return _parse_indexed_score_items(
            raw_results,
            pool_len,
            _ScoreSchema(
                id_keys=("id", "index"),
                score_keys=("score", "relevance_score"),
                strict_numeric=False,
                label="ONNX CPU reranker",
            ),
        )

    def rerank(
        self,
        query: str,
        candidates: Sequence[Tuple[CodeChunk, float]],
        top_k: int,
    ) -> List[Tuple[CodeChunk, float]]:
        if not candidates or top_k <= 0:
            return []

        cand_list = list(candidates)
        pool = cand_list[: self.max_candidates]
        deadline = time.monotonic() + self.timeout

        try:
            ranker, rerank_request_cls = self._load_ranker()
            if time.monotonic() > deadline:
                raise TimeoutError(
                    "ONNX CPU reranker timeout exceeded during model load"
                )

            passages = [
                {"id": idx, "text": _format_document(chunk)}
                for idx, (chunk, _base_score) in enumerate(pool)
            ]
            request = rerank_request_cls(query=query, passages=passages)
            raw_results = ranker.rerank(request)
            if time.monotonic() > deadline:
                raise TimeoutError("ONNX CPU reranker cumulative timeout exceeded")

            scored_by_idx = self._parse_flashrank_results(raw_results, len(pool))
        except ImportError as exc:
            logger.warning(
                "Optional ONNX CPU reranker unavailable (%s); falling back to Stage-2 RRF order. "
                "Install `flashrank` (and `onnxruntime`) or switch RERANKER_PROVIDER.",
                exc,
            )
            return cand_list[:top_k]
        except Exception as exc:
            logger.warning(
                "ONNX CPU cross-encoder reranker failed (%s); falling back to Stage-2 RRF order.",
                type(exc).__name__,
            )
            return cand_list[:top_k]

        return _finalize_scored_pool(pool, scored_by_idx, top_k)


def create_reranker(
    provider: Optional[str] = None,
    embedding_provider: Optional[str] = None,
    **kwargs: Any,
) -> BaseReranker:
    """
    Instantiate a Stage-3 cross-encoder reranker by priority:
    explicit `provider` -> `RERANKER_PROVIDER` env -> `"omlx"` when
    `embedding_provider == "omlx"` -> `"ollama"`.
    """
    resolved = (
        (provider or "").strip().lower()
        or os.environ.get("RERANKER_PROVIDER", "").strip().lower()
        or (
            "omlx" if (embedding_provider or "").strip().lower() == "omlx" else "ollama"
        )
    )

    if resolved == "omlx":
        omlx_kwargs = _filter_kwargs(
            kwargs, ("model", "host", "api_key", "timeout", "max_candidates")
        )
        if "host" not in omlx_kwargs and kwargs.get("omlx_host") is not None:
            omlx_kwargs["host"] = kwargs["omlx_host"]
        if "api_key" not in omlx_kwargs and kwargs.get("omlx_api_key") is not None:
            omlx_kwargs["api_key"] = kwargs["omlx_api_key"]
        return OMLXCrossEncoderReranker(**omlx_kwargs)

    if resolved in ("onnx", "cpu", "flashrank"):
        return OnnxCpuCrossEncoderReranker(
            **_filter_kwargs(
                kwargs, ("model", "cache_dir", "timeout", "max_candidates")
            )
        )

    if resolved == "ollama":
        return OllamaCrossEncoderReranker(
            **_filter_kwargs(kwargs, ("model", "host", "timeout", "max_candidates"))
        )

    raise ValueError(f"Unsupported reranker provider: {resolved}")
