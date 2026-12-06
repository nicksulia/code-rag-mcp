import os
import re
import math
import json
import time
import socket
import logging
import threading
import http.client
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections import OrderedDict
from typing import List, Dict, Optional, Any, Tuple

logger = logging.getLogger("rag.embeddings")

DEFAULT_OLLAMA_EMBEDDING_MODEL = "qwen3-embedding:0.6b"
DEFAULT_OMLX_EMBEDDING_MODEL = "Qwen3-Embedding-0.6B"

_TRANSIENT_RETRY_DELAYS = (0.25, 0.75)


def _open_http(req: urllib.request.Request, timeout: float):
    """Validate http/https scheme and open *req* via urllib.request."""
    if urllib.parse.urlsplit(req.full_url).scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {req.full_url}")
    return urllib.request.urlopen(req, timeout=timeout)  # nosec B310  # http/https scheme validated


_QWEN3_QUERY_INSTRUCTIONS = {
    "signature": (
        "Instruct: Given a code search query, retrieve matching function "
        "signatures, symbol names, file paths, and docstrings\nQuery: "
    ),
    "body": (
        "Instruct: Given a code search query, retrieve matching source code "
        "implementations and logic\nQuery: "
    ),
}
_QWEN3_DEFAULT_QUERY_INSTRUCTION = (
    "Instruct: Given a code search query, retrieve relevant code chunks\nQuery: "
)


def format_query_instruction(
    model: Optional[str], query: str, field_type: str = "general"
) -> str:
    """Format asymmetric Qwen3 query instructions when using a Qwen3 model."""
    if "qwen3" in (model or "").lower():
        prefix = _QWEN3_QUERY_INSTRUCTIONS.get(
            field_type, _QWEN3_DEFAULT_QUERY_INSTRUCTION
        )
        return f"{prefix}{query}"
    return query


def _is_transient_error(exc: BaseException) -> bool:
    """Return True for transient network/server errors eligible for bounded retry."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500 or exc.code in (408, 429)
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, (ConnectionRefusedError, PermissionError)):
            return False
        if isinstance(
            reason,
            (
                TimeoutError,
                socket.timeout,
                ConnectionResetError,
                http.client.HTTPException,
            ),
        ):
            return True
        return isinstance(reason, str) and "timed out" in reason.lower()
    if isinstance(exc, (ConnectionRefusedError, PermissionError)):
        return False
    return isinstance(
        exc,
        (TimeoutError, socket.timeout, http.client.HTTPException, ConnectionResetError),
    )


def normalize_omlx_base_url(host: Optional[str] = None) -> str:
    """Resolve and normalize an oMLX OpenAI-compatible base URL ending with /v1."""
    raw: Optional[str] = None
    for candidate in (
        host,
        os.environ.get("OMLX_HOST"),
        os.environ.get("OMLX_BASE_URL"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            raw = candidate.strip()
            break
    if raw is None:
        raw = "http://127.0.0.1:8000/v1"
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urllib.parse.urlsplit(raw)
    path = parsed.path.rstrip("/")
    if not path.endswith("/v1"):
        path = f"{path}/v1" if path else "/v1"
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment)
    )


def _extract_openai_embeddings(
    data: Any, expected_count: int
) -> Optional[List[List[float]]]:
    """Validate and index-align an OpenAI-compatible /embeddings response payload."""
    if not isinstance(data, dict) or expected_count <= 0:
        return None
    items = data.get("data")
    if not isinstance(items, list) or len(items) != expected_count:
        return None
    if not all(
        isinstance(item, dict) and isinstance(item.get("embedding"), list)
        for item in items
    ):
        return None
    sorted_items = [
        item
        for _, item in sorted(
            enumerate(items),
            key=lambda pair: (
                pair[1].get("index")
                if isinstance(pair[1].get("index"), int)
                else pair[0],
                pair[0],
            ),
        )
    ]
    embs = [item["embedding"] for item in sorted_items]
    if embs and embs[0] and all(len(e) == len(embs[0]) for e in embs):
        return embs
    return None


class _DualQueryLRUCache:
    """Thread-safe bounded LRU cache keyed by (model, query) returning vector copies."""

    def __init__(self, maxsize: int = 512):
        self._maxsize = max(1, maxsize)
        self._lock = threading.Lock()
        self._entries: "OrderedDict[Tuple[Optional[str], str], Tuple[List[float], List[float]]]" = OrderedDict()

    def get(
        self, key: Tuple[Optional[str], str]
    ) -> Optional[Tuple[List[float], List[float]]]:
        with self._lock:
            pair = self._entries.get(key)
            if pair is None:
                return None
            self._entries.move_to_end(key)
            return list(pair[0]), list(pair[1])

    def put(
        self,
        key: Tuple[Optional[str], str],
        value: Tuple[List[float], List[float]],
    ) -> None:
        sig_copy, body_copy = list(value[0]), list(value[1])
        with self._lock:
            self._entries[key] = (sig_copy, body_copy)
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


class BaseEmbeddingEngine(ABC):
    lifecycle: Any = None

    def attach_lifecycle(self, lifecycle: Any):
        """Binds a residency controller. Engines without a runtime ignore it."""
        self.lifecycle = lifecycle

    @property
    @abstractmethod
    def dimension(self) -> int:
        pass

    def unload_model(self) -> bool:
        """Unload model from memory/VRAM if applicable."""
        return True

    @abstractmethod
    def encode_text(self, text: str, field_type: str = "general") -> List[float]:
        pass

    def encode_batch(
        self, texts: List[str], field_type: str = "general"
    ) -> List[List[float]]:
        return [self.encode_text(t, field_type) for t in texts]

    def encode_query_dual(self, query: str) -> Tuple[List[float], List[float]]:
        """Encode signature and body query vectors for dual-vector retrieval."""
        return (
            self.encode_text(query, field_type="signature"),
            self.encode_text(query, field_type="body"),
        )


class _CachedRemoteQueryMixin:
    """Shared dual-query batching, 512-entry LRU caching, and non-cached fallback guard."""

    _fallback: Any

    def _init_query_cache(self, maxsize: int = 512) -> None:
        self._query_cache = _DualQueryLRUCache(maxsize=maxsize)
        self._query_local = threading.local()

    def _is_in_query(self) -> bool:
        local = getattr(self, "_query_local", None)
        return bool(getattr(local, "in_query", False)) if local is not None else False

    def _encode_fallback_text(self, text: str, field_type: str) -> List[float]:
        local = getattr(self, "_query_local", None)
        if local is not None and getattr(local, "in_query", False):
            local.used_fallback = True
        return self._fallback.encode_text(text, field_type)

    def encode_query_dual(self, query: str) -> Tuple[List[float], List[float]]:
        model = getattr(self, "model", None)
        cache_key = (model, query)
        cache = getattr(self, "_query_cache", None)
        if cache is not None:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached

        q_sig = format_query_instruction(model, query, "signature")
        q_body = format_query_instruction(model, query, "body")

        local = getattr(self, "_query_local", None)
        if local is None:
            local = threading.local()
            self._query_local = local

        prev_in_query = getattr(local, "in_query", False)
        prev_used_fallback = getattr(local, "used_fallback", False)
        local.in_query = True
        local.used_fallback = False
        try:
            vecs = self.encode_batch([q_sig, q_body], field_type="query")
            used_fallback = bool(getattr(local, "used_fallback", False))
        finally:
            local.in_query = prev_in_query
            local.used_fallback = prev_used_fallback

        if len(vecs) != 2:
            raise RuntimeError(f"Expected 2 dual-query vectors, received {len(vecs)}")
        sig_vec, body_vec = list(vecs[0]), list(vecs[1])
        if cache is not None and sig_vec and body_vec and not used_fallback:
            cache.put(cache_key, (sig_vec, body_vec))
        return sig_vec, body_vec


class _RemoteLifecycleMixin:
    """Shared residency lifecycle, lazy dimension resolution, strict-mode, and bounded-retry POST."""

    _runtime_label: str = "Remote"

    def _init_remote_runtime(
        self, fallback_dim: int, dimension_provider: Optional[Any]
    ) -> None:
        self._dim = fallback_dim
        self._dim_resolved = False
        self._dimension_provider = dimension_provider
        self._fallback = AdvancedSubwordNeuralEngine(dim=fallback_dim)
        self.lifecycle = None
        self._init_query_cache(maxsize=512)

    def attach_lifecycle(self, lifecycle: Any):
        """Binds a residency controller that supplies residency and load state."""
        self.lifecycle = lifecycle

    def set_dimension_provider(self, provider: Optional[Any]):
        """Sets a callable returning a persisted dimension for the active model."""
        self._dimension_provider = provider

    def _note_loaded(self, elapsed_seconds: Optional[float] = None):
        if self.lifecycle is not None:
            self.lifecycle.note_loaded(elapsed_seconds)

    def _post_headers(self) -> Dict[str, str]:
        return {"Content-Type": "application/json"}

    def _is_strict_mode(self, strict: bool) -> bool:
        if strict:
            return True
        if self._is_in_query():
            return False
        if self._dim_resolved:
            return self._dim != self._fallback.dimension
        if self._dimension_provider is not None:
            try:
                recorded = self._dimension_provider(self.model)
            except Exception:
                recorded = None
            if recorded and int(recorded) != self._fallback.dimension:
                return True
        return False

    def _record_resolved_dim(self, dim: int) -> None:
        if dim <= 0:
            return
        if dim != self._dim:
            logger.info(
                f"{self._runtime_label} detected new vector dimension: {dim} (previous was {self._dim})"
            )
            self._dim = dim
        self._dim_resolved = True

    @property
    def dimension(self) -> int:
        """
        Lazily resolved vector dimension:
        1. cached value from a previous resolution
        2. persisted index provenance for this provider+model
        3. a one-shot probe against the model runtime
        """
        if self._dim_resolved:
            return self._dim

        if self._dimension_provider is not None:
            try:
                recorded = self._dimension_provider(self.model)
            except Exception:
                recorded = None
            if recorded:
                self._dim = int(recorded)
                self._dim_resolved = True
                logger.debug(
                    f"Embedding dimension for '{self.model}' resolved from index metadata: {self._dim}"
                )
                return self._dim

        self._probe_dimension()
        return self._dim

    def _post_json(
        self, url: str, payload: Dict[str, Any], timeout: float
    ) -> Dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        max_attempts = 1 + len(_TRANSIENT_RETRY_DELAYS)
        for attempt in range(max_attempts):
            req = urllib.request.Request(
                url,
                data=body,
                headers=self._post_headers(),
            )
            try:
                with _open_http(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except Exception as exc:
                if attempt < len(_TRANSIENT_RETRY_DELAYS) and _is_transient_error(exc):
                    delay = _TRANSIENT_RETRY_DELAYS[attempt]
                    logger.debug(
                        f"Transient {self._runtime_label} error on {url} "
                        f"(attempt {attempt + 1}/{max_attempts}): {exc}; retrying in {delay}s"
                    )
                    time.sleep(delay)
                    continue
                raise


def _append_subword_and_ngram_tokens(
    word: str, word_lower: str, weight: float, out: List[Tuple[str, float]]
) -> None:
    """Append camelCase/acronym subwords and character 3/4-grams for *word*."""
    subparts = re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+", word)
    if len(subparts) > 1:
        out.extend((sub.lower(), weight * 1.3) for sub in subparts)
    out.extend(
        (f"c3_{word_lower[i : i + 3]}", weight * 0.7)
        for i in range(len(word_lower) - 2)
    )
    out.extend(
        (f"c4_{word_lower[i : i + 4]}", weight * 0.5)
        for i in range(len(word_lower) - 3)
    )


class AdvancedSubwordNeuralEngine(BaseEmbeddingEngine):
    """
    High-dimensional (dim=384) Positional Syntax-Weighted Subword Feature Encoder.
    Applies syntactic token tagging (symbols, types, keywords, docstrings), subword splitting,
    character n-gram feature buckets, log-frequency damping, and L2 unit-sphere projection.
    """

    def __init__(self, dim: int = 384):
        self._dim = dim
        self._code_keywords = {
            "function",
            "def",
            "async",
            "class",
            "interface",
            "struct",
            "enum",
            "type",
            "import",
            "from",
            "export",
            "return",
            "const",
            "let",
            "var",
            "public",
            "private",
            "get",
            "post",
            "put",
            "delete",
            "route",
            "endpoint",
            "api",
            "jwt",
            "auth",
            "token",
        }

    @property
    def dimension(self) -> int:
        return self._dim

    def _tokenize_with_syntax_weights(
        self, text: str, field_type: str
    ) -> List[Tuple[str, float]]:
        field_mult = {
            "symbol": 3.5,
            "signature": 2.5,
            "docstring": 2.0,
            "body": 1.0,
            "general": 1.5,
        }.get(field_type, 1.5)

        raw_words = re.findall(r"[A-Za-z0-9_]+|[^\s\w]", text)
        weighted_tokens: List[Tuple[str, float]] = []
        for idx, word in enumerate(raw_words):
            word_lower = word.lower()
            weight = field_mult * max(0.5, 1.0 - (idx / 400.0))
            if word_lower in self._code_keywords:
                weight *= 2.2
            elif word.isupper() and len(word) > 1:
                weight *= 2.0
            elif any(c.isupper() for c in word[1:]):
                weight *= 2.5

            weighted_tokens.append((word_lower, weight))
            _append_subword_and_ngram_tokens(word, word_lower, weight, weighted_tokens)

        return weighted_tokens

    def encode_text(self, text: str, field_type: str = "general") -> List[float]:
        vec = [0.0] * self._dim
        if not text or not text.strip():
            return vec

        weighted_tokens = self._tokenize_with_syntax_weights(text, field_type)
        if not weighted_tokens:
            return vec

        for tok, weight in weighted_tokens:
            h1 = hash(tok) % self._dim
            h2 = hash(f"rot_{tok}") % self._dim
            vec[h1] += weight * 0.75
            vec[h2] += weight * 0.25

        norm_sq = 0.0
        for i in range(self._dim):
            if vec[i] > 0:
                vec[i] = 1.0 + math.log(vec[i])
                norm_sq += vec[i] * vec[i]

        norm = math.sqrt(norm_sq)
        if norm > 0:
            for i in range(self._dim):
                vec[i] /= norm

        return vec


class OllamaEmbeddingEngine(
    _CachedRemoteQueryMixin, _RemoteLifecycleMixin, BaseEmbeddingEngine
):
    """
    Local Ollama Embedding Engine supporting Qwen3-Embedding-4B, Qwen3-Embedding-8B, Qwen2.5-Coder, etc.
    Connects to Ollama REST server on http://localhost:11434 with dynamic dimension probing
    and model presence check / auto-pull capabilities.
    """

    _runtime_label = "Ollama"

    def __init__(
        self,
        model: Optional[str] = None,
        host: Optional[str] = None,
        fallback_dim: int = 384,
        dimension_provider: Optional[Any] = None,
    ):
        self.model = (
            model
            or os.environ.get("OLLAMA_EMBEDDING_MODEL")
            or DEFAULT_OLLAMA_EMBEDDING_MODEL
        )
        self.host = (
            host or os.environ.get("OLLAMA_HOST") or "http://localhost:11434"
        ).rstrip("/")
        self._init_remote_runtime(
            fallback_dim=fallback_dim, dimension_provider=dimension_provider
        )
        # NOTE: no dimension probe here - constructing the engine must never
        # pull the model into memory. Dimension is resolved lazily.

    def _keep_alive_value(self) -> Any:
        if self.lifecycle is not None:
            return self.lifecycle.keep_alive_value
        return None

    def _with_keep_alive(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        keep_alive = self._keep_alive_value()
        if keep_alive is not None:
            payload["keep_alive"] = keep_alive
        return payload

    def is_server_online(self) -> bool:
        """Checks if Ollama REST server is responding."""
        try:
            req = urllib.request.Request(f"{self.host}/api/tags")
            with _open_http(req, timeout=3) as resp:
                return resp.status == 200
        except Exception:
            return False

    def list_local_models(self) -> List[str]:
        """Returns list of all models currently downloaded in Ollama."""
        try:
            req = urllib.request.Request(f"{self.host}/api/tags")
            with _open_http(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                models = data.get("models", [])
                return [m.get("name", "") for m in models]
        except Exception:
            return []

    def is_model_available(self, model_name: Optional[str] = None) -> bool:
        """Checks if target model is present in Ollama."""
        target = model_name or self.model
        clean_target = target.split(":")[0].lower()
        local_models = self.list_local_models()
        for m in local_models:
            m_clean = m.split(":")[0].lower()
            if (
                target.lower() in m.lower()
                or m.lower() in target.lower()
                or clean_target == m_clean
            ):
                return True
        return False

    def pull_model(
        self, model_name: Optional[str] = None, progress_callback: Optional[Any] = None
    ) -> bool:
        """
        Pulls model from Ollama library with streaming progress reporting.
        """
        target = model_name or self.model
        url = f"{self.host}/api/pull"
        payload = {"name": target, "stream": True}
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with _open_http(req, timeout=3600) as resp:
                for line in resp:
                    if line:
                        chunk = json.loads(line.decode("utf-8"))
                        status = chunk.get("status", "")
                        completed = chunk.get("completed", 0)
                        total = chunk.get("total", 0)
                        if progress_callback:
                            progress_callback(status, completed, total)
                        if status == "success":
                            return True
            return True
        except Exception as e:
            if progress_callback:
                progress_callback(f"Error pulling model: {e}", 0, 0)
            return False

    def ensure_model_ready(
        self, auto_pull: bool = False, prompt_user: bool = True
    ) -> Dict[str, Any]:
        """
        Inspects Ollama health and model availability.
        Optionally prompts or auto-pulls if absent.
        """
        if not self.is_server_online():
            return {
                "ok": False,
                "reason": f"Ollama server is not running on {self.host}. Please start it with `ollama serve`.",
            }

        if self.is_model_available():
            # Availability is decided from /api/tags only; the model is not
            # loaded and the dimension is not probed here.
            return {
                "ok": True,
                "model": self.model,
                "dimension": self._dim if self._dim_resolved else None,
                "status": "ready",
            }

        return {
            "ok": False,
            "reason": (
                f"Model '{self.model}' is not in local Ollama library. "
                f"Run `ollama pull {self.model}` to install it."
            ),
            "pull_command": f"ollama pull {self.model}",
            "can_pull": True,
            "model": self.model,
        }

    def _probe_dimension(self):
        """Probes Ollama once to detect model dimension (loads the model)."""
        try:
            sample_vec = self._fetch_ollama_embedding("test probe")
            if sample_vec and len(sample_vec) > 0:
                self._dim = len(sample_vec)
                self._dim_resolved = True
        except Exception:
            pass

    def unload_model(self) -> bool:
        """
        Unloads embedding model from Ollama memory (GPU VRAM / RAM) by sending keep_alive: 0.
        """
        logger.info(f"Unloading Ollama embedding model '{self.model}' from memory...")
        try:
            url = f"{self.host}/api/generate"
            payload = {"model": self.model, "keep_alive": 0}
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with _open_http(req, timeout=5) as resp:
                if resp.status == 200:
                    logger.info(f"Successfully unloaded Ollama model '{self.model}'.")
                    if self.lifecycle is not None:
                        self.lifecycle.note_unloaded()
                    return True
        except Exception as e:
            logger.debug(f"Ollama unload request for '{self.model}' returned: {e}")
        return False

    def _fetch_ollama_embedding(
        self, text: str, skip_embed_endpoint: bool = False
    ) -> Optional[List[float]]:
        t0 = time.time()
        # 1. Try /api/embed (Ollama v0.1.30+)
        if not skip_embed_endpoint:
            try:
                url = f"{self.host}/api/embed"
                payload = self._with_keep_alive(
                    {"model": self.model, "input": text[:4000]}
                )
                logger.debug(
                    f"Calling Ollama /api/embed: model={self.model}, input_len={len(text[:4000])}"
                )
                data = self._post_json(url, payload, timeout=12)
                embeddings = data.get("embeddings")
                if embeddings and len(embeddings) > 0:
                    dur = round((time.time() - t0) * 1000, 1)
                    dim = len(embeddings[0])
                    logger.debug(
                        f"Ollama /api/embed success: dim={dim}, latency={dur}ms"
                    )
                    self._note_loaded(time.time() - t0)
                    return embeddings[0]
            except urllib.error.HTTPError as he:
                logger.debug(f"Ollama /api/embed returned HTTP {he.code}: {he.reason}")
                if he.code != 404:
                    raise

        # 2. Fallback to /api/embeddings (older endpoint, only when /api/embed returned 404 or skipped)
        try:
            url = f"{self.host}/api/embeddings"
            payload = self._with_keep_alive(
                {"model": self.model, "prompt": text[:4000]}
            )
            logger.debug(f"Falling back to Ollama /api/embeddings: model={self.model}")
            data = self._post_json(url, payload, timeout=12)
            emb = data.get("embedding")
            if emb:
                dur = round((time.time() - t0) * 1000, 1)
                logger.debug(
                    f"Ollama /api/embeddings success: dim={len(emb)}, latency={dur}ms"
                )
                self._note_loaded(time.time() - t0)
                return emb
        except Exception as e:
            logger.warning(f"Ollama embedding request failed: {e}")
            raise RuntimeError(
                f"Failed to generate embedding with Ollama model '{self.model}' at {self.host}. "
                f"Make sure Ollama is running and run `ollama pull {self.model}`. Error: {str(e)}"
            ) from e

        return None

    def _encode_text_impl(
        self,
        text: str,
        field_type: str = "general",
        strict: bool = False,
        skip_embed_endpoint: bool = False,
    ) -> List[float]:
        strict_mode = self._is_strict_mode(strict)
        err: Optional[Exception] = None
        try:
            vec = self._fetch_ollama_embedding(
                text, skip_embed_endpoint=skip_embed_endpoint
            )
            if vec:
                self._record_resolved_dim(len(vec))
                return vec
            err = RuntimeError(
                f"Ollama returned empty embedding for model '{self.model}'"
            )
        except Exception as ex:
            err = ex

        if strict_mode:
            raise RuntimeError(
                f"Failed to generate embedding with Ollama model '{self.model}' at {self.host}: {err}"
            ) from err
        logger.debug(
            f"Ollama encode_text failed, using offline subword fallback: {err}"
        )
        return self._encode_fallback_text(text, field_type)

    def encode_text(
        self, text: str, field_type: str = "general", strict: bool = False
    ) -> List[float]:
        return self._encode_text_impl(text, field_type, strict=strict)

    def encode_batch(
        self, texts: List[str], field_type: str = "general", strict: bool = False
    ) -> List[List[float]]:
        if not texts:
            return []

        strict_mode = self._is_strict_mode(strict)
        t0 = time.time()
        last_error: Optional[Exception] = None
        # Batch request via /api/embed if possible
        try:
            url = f"{self.host}/api/embed"
            payload = self._with_keep_alive(
                {"model": self.model, "input": [t[:4000] for t in texts]}
            )
            logger.debug(
                f"Sending batch embed request to Ollama: count={len(texts)}, model={self.model}"
            )
            data = self._post_json(url, payload, timeout=30)
            embs = data.get("embeddings")
            if (
                embs
                and len(embs) == len(texts)
                and embs[0]
                and all(e and len(e) == len(embs[0]) for e in embs)
            ):
                dur = round((time.time() - t0) * 1000, 1)
                logger.debug(
                    f"Ollama batch embed returned {len(embs)} vectors in {dur}ms"
                )
                self._note_loaded(time.time() - t0)
                self._record_resolved_dim(len(embs[0]))
                return embs
            last_error = RuntimeError(
                f"Ollama /api/embed returned invalid batch embeddings for model '{self.model}'"
            )
        except urllib.error.HTTPError as he:
            if he.code == 404:
                logger.debug(
                    "Ollama /api/embed returned HTTP 404; falling back to /api/embeddings"
                )
                return [
                    self._encode_text_impl(
                        t, field_type, strict=strict, skip_embed_endpoint=True
                    )
                    for t in texts
                ]
            last_error = he
        except Exception as ex:
            last_error = ex

        logger.debug(f"Ollama batch request failed ({last_error})")
        if strict_mode:
            raise RuntimeError(
                f"Failed to generate batch embeddings with Ollama model '{self.model}' at {self.host}: {last_error}"
            ) from last_error
        return [self._encode_fallback_text(t, field_type) for t in texts]


class OMLXEmbeddingEngine(
    _CachedRemoteQueryMixin, _RemoteLifecycleMixin, BaseEmbeddingEngine
):
    """
    Local Apple Silicon oMLX OpenAI-compatible Embedding Engine.
    Connects to {base_url}/models and {base_url}/embeddings (default http://127.0.0.1:8000/v1)
    with optional Bearer authentication, lazy dimension resolution, and transient retries.
    """

    _runtime_label = "oMLX"

    def __init__(
        self,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        fallback_dim: int = 384,
        dimension_provider: Optional[Any] = None,
        host: Optional[str] = None,
    ):
        effective_host = (
            base_url if (isinstance(base_url, str) and base_url.strip()) else host
        )
        self.base_url = normalize_omlx_base_url(effective_host)
        self.host = self.base_url
        self.model = (
            (model.strip() if isinstance(model, str) and model.strip() else None)
            or (os.environ.get("OMLX_EMBEDDING_MODEL") or "").strip()
            or DEFAULT_OMLX_EMBEDDING_MODEL
        )
        raw_key = api_key if api_key is not None else os.environ.get("OMLX_API_KEY")
        self.api_key = (
            raw_key.strip() if isinstance(raw_key, str) and raw_key.strip() else None
        )
        self._init_remote_runtime(
            fallback_dim=fallback_dim, dimension_provider=dimension_provider
        )
        # NOTE: no dimension probe or model weight load inside __init__.

    def _build_headers(self, json_content: bool = False) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if json_content:
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _post_headers(self) -> Dict[str, str]:
        return self._build_headers(json_content=True)

    def is_server_online(self) -> bool:
        """Checks if the oMLX /v1/models endpoint is responding."""
        try:
            req = urllib.request.Request(
                f"{self.base_url}/models",
                headers=self._build_headers(),
            )
            with _open_http(req, timeout=3) as resp:
                status = getattr(resp, "status", None)
                return status == 200 if isinstance(status, int) else True
        except Exception:
            return False

    def list_local_models(self) -> List[str]:
        """Returns model IDs reported by GET {base_url}/models."""
        try:
            req = urllib.request.Request(
                f"{self.base_url}/models",
                headers=self._build_headers(),
            )
            with _open_http(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                models = data.get("data", []) if isinstance(data, dict) else []
                if not isinstance(models, list):
                    return []
                ids: List[str] = []
                for m in models:
                    if isinstance(m, dict):
                        mid = m.get("id") or m.get("name")
                        if isinstance(mid, str) and mid.strip():
                            ids.append(mid.strip())
                return ids
        except Exception:
            return []

    def is_model_available(self, model_name: Optional[str] = None) -> bool:
        """Checks if target model is listed in oMLX /v1/models without loading weights."""
        target = (model_name or self.model or "").strip()
        if not target:
            return False
        target_lower = target.lower()
        for m in self.list_local_models():
            m_lower = m.lower()
            if (
                m_lower == target_lower
                or target_lower in m_lower
                or m_lower in target_lower
            ):
                return True
        return False

    def ensure_model_ready(
        self, auto_pull: bool = False, prompt_user: bool = True
    ) -> Dict[str, Any]:
        """Inspects oMLX health and model availability strictly via GET /models."""
        if not self.is_server_online():
            return {
                "ok": False,
                "reason": (
                    f"oMLX server is not running on {self.base_url}. "
                    "Please start it with `omlx serve`."
                ),
            }

        if self.is_model_available():
            return {
                "ok": True,
                "model": self.model,
                "dimension": self._dim if self._dim_resolved else None,
                "status": "ready",
            }

        return {
            "ok": False,
            "reason": (
                f"Model '{self.model}' is not available in oMLX at {self.base_url}. "
                "Ensure it is loaded or configured in your oMLX model directory."
            ),
            "can_pull": False,
            "model": self.model,
        }

    def _probe_dimension(self) -> None:
        """Probes oMLX once to detect model dimension."""
        try:
            sample_vec = self.encode_text("test probe", strict=True)
            if sample_vec and len(sample_vec) > 0:
                self._record_resolved_dim(len(sample_vec))
        except Exception:
            pass

    def unload_model(self) -> bool:
        """
        oMLX manages its own model pool and SSD cache.
        Updates local lifecycle residency state without calling Ollama endpoints.
        """
        logger.info(
            f"oMLX manages residency for model '{self.model}' via its own model pool and SSD cache."
        )
        if self.lifecycle is not None:
            self.lifecycle.note_unloaded()
        return True

    def encode_text(
        self, text: str, field_type: str = "general", strict: bool = False
    ) -> List[float]:
        strict_mode = self._is_strict_mode(strict)
        t0 = time.time()
        err: Optional[Exception] = None
        try:
            url = f"{self.base_url}/embeddings"
            payload = {"model": self.model, "input": text[:4000]}
            data = self._post_json(url, payload, timeout=12)
            embs = _extract_openai_embeddings(data, 1)
            if embs:
                vec = embs[0]
                self._note_loaded(time.time() - t0)
                self._record_resolved_dim(len(vec))
                return vec
            err = RuntimeError(
                f"oMLX returned empty or invalid embedding for model '{self.model}'"
            )
        except Exception as ex:
            err = ex

        if strict_mode:
            raise RuntimeError(
                f"Failed to generate embedding with oMLX model '{self.model}' at {self.base_url}: {err}"
            ) from err
        logger.debug(f"oMLX encode_text failed, using offline subword fallback: {err}")
        return self._encode_fallback_text(text, field_type)

    def encode_batch(
        self, texts: List[str], field_type: str = "general", strict: bool = False
    ) -> List[List[float]]:
        if not texts:
            return []
        strict_mode = self._is_strict_mode(strict)
        t0 = time.time()
        last_error: Optional[Exception] = None
        try:
            url = f"{self.base_url}/embeddings"
            payload = {"model": self.model, "input": [t[:4000] for t in texts]}
            data = self._post_json(url, payload, timeout=30)
            embs = _extract_openai_embeddings(data, len(texts))
            if embs:
                self._note_loaded(time.time() - t0)
                self._record_resolved_dim(len(embs[0]))
                return embs
            last_error = RuntimeError(
                f"oMLX /embeddings returned invalid batch embeddings for model '{self.model}'"
            )
        except Exception as ex:
            last_error = ex

        logger.debug(f"oMLX batch request failed ({last_error})")
        if strict_mode:
            raise RuntimeError(
                f"Failed to generate batch embeddings with oMLX model '{self.model}' at {self.base_url}: {last_error}"
            ) from last_error
        return [self._encode_fallback_text(t, field_type) for t in texts]


class GeminiEmbeddingEngine(BaseEmbeddingEngine):
    """Google Gemini Remote Embedding Provider (text-embedding-004, dim=768)"""

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY")
        self._fallback = AdvancedSubwordNeuralEngine(dim=768)

    @property
    def dimension(self) -> int:
        return 768

    def encode_text(self, text: str, field_type: str = "general") -> List[float]:
        if not self.api_key:
            return self._fallback.encode_text(text, field_type)
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/text-embedding-004:embedContent?key={self.api_key}"
            payload = {
                "model": "models/text-embedding-004",
                "content": {"parts": [{"text": text[:2048]}]},
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with _open_http(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data["embedding"]["values"]
        except Exception:
            return self._fallback.encode_text(text, field_type)


class OpenAIEmbeddingEngine(BaseEmbeddingEngine):
    """OpenAI Remote Embedding Provider (text-embedding-3-small, dim=1536)"""

    def __init__(
        self, api_key: Optional[str] = None, model: str = "text-embedding-3-small"
    ):
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY")
        self.model = model
        self._dim = 1536
        self._fallback = AdvancedSubwordNeuralEngine(dim=self._dim)

    @property
    def dimension(self) -> int:
        return self._dim

    def encode_text(self, text: str, field_type: str = "general") -> List[float]:
        if not self.api_key:
            return self._fallback.encode_text(text, field_type)
        try:
            url = "https://api.openai.com/v1/embeddings"
            payload = {"input": text[:4000], "model": self.model}
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
            )
            with _open_http(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data["data"][0]["embedding"]
        except Exception:
            return self._fallback.encode_text(text, field_type)


class UnslothEmbeddingEngine(_CachedRemoteQueryMixin, BaseEmbeddingEngine):
    """
    Unsloth / vLLM / OpenAI-compatible Local Inference Server Embedding Engine.
    Connects to http://localhost:8000/v1/embeddings (or custom base_url).
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        fallback_dim: int = 4096,
    ):
        self.base_url = (
            base_url
            or os.environ.get("UNSLOTH_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "http://localhost:8000/v1"
        ).rstrip("/")
        self.model = (
            model or os.environ.get("UNSLOTH_EMBEDDING_MODEL") or "qwen3-embedding:8b"
        )
        self.api_key = api_key or os.environ.get("UNSLOTH_API_KEY") or "EMPTY"
        self._dim = fallback_dim
        self._dim_resolved = False
        self._fallback = AdvancedSubwordNeuralEngine(dim=fallback_dim)
        self._init_query_cache(maxsize=512)
        # Dimension is probed lazily; construction never loads the model.

    def _is_strict_mode(self, strict: bool) -> bool:
        if strict:
            return True
        if self._is_in_query():
            return False
        return self._dim_resolved and self._dim != self._fallback.dimension

    def _record_resolved_dim(self, dim: int) -> None:
        if dim <= 0:
            return
        if dim != self._dim:
            self._dim = dim
        self._dim_resolved = True

    def _probe_dimension(self):
        try:
            sample = self.encode_text("test probe", strict=True)
            if sample and len(sample) > 0:
                self._record_resolved_dim(len(sample))
        except Exception:
            pass

    @property
    def dimension(self) -> int:
        if not self._dim_resolved:
            self._probe_dimension()
        return self._dim

    def encode_text(
        self, text: str, field_type: str = "general", strict: bool = False
    ) -> List[float]:
        strict_mode = self._is_strict_mode(strict)
        try:
            url = f"{self.base_url}/embeddings"
            payload = {"input": text[:4000], "model": self.model}
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
            )
            with _open_http(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                vec = data["data"][0]["embedding"]
                self._record_resolved_dim(len(vec))
                return vec
        except Exception as exc:
            if strict_mode:
                raise RuntimeError(
                    f"Failed to generate embedding with Unsloth model '{self.model}' at {self.base_url}: {exc}"
                ) from exc
            return self._encode_fallback_text(text, field_type)

    def encode_batch(
        self, texts: List[str], field_type: str = "general", strict: bool = False
    ) -> List[List[float]]:
        if not texts:
            return []
        strict_mode = self._is_strict_mode(strict)
        last_error: Optional[Exception] = None
        try:
            url = f"{self.base_url}/embeddings"
            payload = {"input": [t[:4000] for t in texts], "model": self.model}
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
            )
            with _open_http(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                embs = _extract_openai_embeddings(data, len(texts))
                if embs is not None:
                    self._record_resolved_dim(len(embs[0]))
                    return embs
                last_error = RuntimeError(
                    f"Unsloth /embeddings returned invalid batch embeddings for model '{self.model}'"
                )
        except Exception as exc:
            last_error = exc

        if strict_mode:
            raise RuntimeError(
                f"Failed to generate batch embeddings with Unsloth model '{self.model}' at {self.base_url}: {last_error}"
            ) from last_error
        return [self._encode_fallback_text(t, field_type) for t in texts]


class EmbeddingFactory:
    @staticmethod
    def create(
        provider: Optional[str] = None,
        model: Optional[str] = None,
        host: Optional[str] = None,
        **kwargs,
    ) -> BaseEmbeddingEngine:
        prov = (
            (provider or os.environ.get("EMBEDDING_PROVIDER") or "ollama")
            .strip()
            .lower()
        )
        if prov == "omlx":
            return OMLXEmbeddingEngine(base_url=host, model=model, **kwargs)
        elif prov in ("unsloth", "vllm", "openai-compatible"):
            return UnslothEmbeddingEngine(base_url=host, model=model, **kwargs)
        elif prov == "ollama":
            # model=None lets the engine resolve $OLLAMA_EMBEDDING_MODEL, then the default.
            return OllamaEmbeddingEngine(model=model, host=host)
        elif prov in ("gemini", "google") and os.environ.get("GEMINI_API_KEY"):
            return GeminiEmbeddingEngine(**kwargs)
        elif prov in ("openai", "gpt") and os.environ.get("OPENAI_API_KEY"):
            return OpenAIEmbeddingEngine(**kwargs)
        elif prov in ("subword", "offline"):
            dim = kwargs.get("dim", 384)
            return AdvancedSubwordNeuralEngine(dim=dim)
        else:
            dim = kwargs.get("dim", 384)
            return AdvancedSubwordNeuralEngine(dim=dim)
