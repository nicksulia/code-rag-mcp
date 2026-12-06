"""
Unit tests for oMLX embedding runtime, URL/auth normalization, lazy readiness,
Qwen3 dual-query batching + LRU cache, transient retries, dimension guard, and factory routing.
"""

import io
import json
import threading
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

from src.indexer.embeddings import (
    AdvancedSubwordNeuralEngine,
    DEFAULT_OMLX_EMBEDDING_MODEL,
    EmbeddingFactory,
    OMLXEmbeddingEngine,
    normalize_omlx_base_url,
)
from src.indexer.lifecycle import EmbeddingLifecycle


def _json_response(payload, status: int = 200):
    resp = MagicMock()
    resp.status = status
    resp.read.return_value = json.dumps(payload).encode("utf-8")
    ctx = MagicMock()
    ctx.__enter__.return_value = resp
    return ctx


def _http_error(url: str, code: int, msg: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, msg, {}, io.BytesIO(b""))


class TestNormalizeOMLXBaseUrl(unittest.TestCase):
    def test_defaults_and_env_precedence(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(normalize_omlx_base_url(), "http://127.0.0.1:8000/v1")

        with patch.dict(
            "os.environ",
            {"OMLX_BASE_URL": "http://127.0.0.1:9100"},
            clear=True,
        ):
            self.assertEqual(normalize_omlx_base_url(), "http://127.0.0.1:9100/v1")

        with patch.dict(
            "os.environ",
            {
                "OMLX_HOST": "http://127.0.0.1:8088/",
                "OMLX_BASE_URL": "http://127.0.0.1:9100",
            },
            clear=True,
        ):
            self.assertEqual(normalize_omlx_base_url(), "http://127.0.0.1:8088/v1")
            self.assertEqual(
                normalize_omlx_base_url("http://10.0.0.5:8000/v1/"),
                "http://10.0.0.5:8000/v1",
            )

    def test_appends_v1_and_preserves_subpaths(self):
        self.assertEqual(
            normalize_omlx_base_url("http://127.0.0.1:8000"),
            "http://127.0.0.1:8000/v1",
        )
        self.assertEqual(
            normalize_omlx_base_url("http://127.0.0.1:8000/"),
            "http://127.0.0.1:8000/v1",
        )
        self.assertEqual(
            normalize_omlx_base_url("http://127.0.0.1:8000/v1"),
            "http://127.0.0.1:8000/v1",
        )
        self.assertEqual(
            normalize_omlx_base_url("http://127.0.0.1:8000/v1/"),
            "http://127.0.0.1:8000/v1",
        )
        self.assertEqual(
            normalize_omlx_base_url("https://proxy.local:8443/omlx"),
            "https://proxy.local:8443/omlx/v1",
        )
        self.assertEqual(
            normalize_omlx_base_url("https://proxy.local:8443/omlx/v1/"),
            "https://proxy.local:8443/omlx/v1",
        )
        self.assertEqual(
            normalize_omlx_base_url("127.0.0.1:8000"),
            "http://127.0.0.1:8000/v1",
        )


class TestOMLXAuthAndConfig(unittest.TestCase):
    @patch("urllib.request.urlopen")
    def test_defaults_ignore_ollama_env_and_omit_empty_bearer_header(self, mock_urlopen):
        captured_requests = []

        def fake_urlopen(req, timeout=12):
            captured_requests.append(req)
            if req.full_url.endswith("/models"):
                return _json_response({"data": [{"id": "Qwen3-Embedding-0.6B"}]})
            return _json_response({"data": [{"index": 0, "embedding": [0.1] * 1024}]})

        mock_urlopen.side_effect = fake_urlopen

        with patch.dict(
            "os.environ",
            {
                "OLLAMA_HOST": "http://127.0.0.1:11434",
                "OLLAMA_EMBEDDING_MODEL": "qwen3-embedding:8b",
                "OMLX_API_KEY": "   ",
            },
            clear=True,
        ):
            engine = OMLXEmbeddingEngine()
            self.assertEqual(engine.base_url, "http://127.0.0.1:8000/v1")
            self.assertEqual(engine.host, "http://127.0.0.1:8000/v1")
            self.assertEqual(engine.model, DEFAULT_OMLX_EMBEDDING_MODEL)
            self.assertIsNone(engine.api_key)
            mock_urlopen.assert_not_called()

            status = engine.ensure_model_ready()
            self.assertTrue(status["ok"])
            vec = engine.encode_text("def hello(): pass")
            self.assertEqual(len(vec), 1024)

        self.assertGreaterEqual(len(captured_requests), 3)
        for req in captured_requests:
            self.assertIsNone(req.get_header("Authorization"))

    @patch("urllib.request.urlopen")
    def test_bearer_header_sent_only_when_non_empty_api_key_configured(self, mock_urlopen):
        captured_requests = []

        def fake_urlopen(req, timeout=12):
            captured_requests.append(req)
            if req.full_url.endswith("/models"):
                return _json_response({"data": [{"id": "Qwen3-Embedding-0.6B"}]})
            return _json_response({"data": [{"index": 0, "embedding": [0.2] * 1024}]})

        mock_urlopen.side_effect = fake_urlopen

        with patch.dict("os.environ", {"OMLX_API_KEY": "env-secret-token"}, clear=True):
            env_engine = OMLXEmbeddingEngine(host="http://127.0.0.1:8000")
            self.assertEqual(env_engine.api_key, "env-secret-token")
            self.assertTrue(env_engine.is_model_available())
            env_engine.encode_text("sample")

            # Explicit empty string disables env Bearer header
            no_auth_engine = OMLXEmbeddingEngine(
                base_url="http://127.0.0.1:8000", api_key=""
            )
            self.assertIsNone(no_auth_engine.api_key)
            no_auth_engine.encode_text("sample")

        self.assertEqual(
            captured_requests[0].get_header("Authorization"),
            "Bearer env-secret-token",
        )
        self.assertEqual(
            captured_requests[1].get_header("Authorization"),
            "Bearer env-secret-token",
        )
        self.assertIsNone(captured_requests[2].get_header("Authorization"))


class TestOMLXLazyReadinessAndLifecycle(unittest.TestCase):
    @patch("urllib.request.urlopen")
    def test_lazy_construction_and_dimension_resolution(self, mock_urlopen):
        # Construction never calls urlopen
        engine = OMLXEmbeddingEngine(
            base_url="http://127.0.0.1:8000",
            dimension_provider=lambda model: 1024,
        )
        mock_urlopen.assert_not_called()
        self.assertEqual(engine.dimension, 1024)
        mock_urlopen.assert_not_called()

        # Without provenance, dimension probes once via /embeddings and caches result
        mock_urlopen.return_value = _json_response(
            {"data": [{"index": 0, "embedding": [0.5] * 768}]}
        )
        fresh = OMLXEmbeddingEngine(base_url="http://127.0.0.1:8000")
        self.assertEqual(fresh.dimension, 768)
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertEqual(fresh.dimension, 768)
        self.assertEqual(mock_urlopen.call_count, 1)

    @patch("urllib.request.urlopen")
    def test_ensure_model_ready_queries_models_only(self, mock_urlopen):
        mock_urlopen.return_value = _json_response(
            {
                "data": [
                    {"id": "mlx-community/Qwen3-Embedding-0.6B-4bit"},
                    {"name": "bge-m3"},
                ]
            }
        )
        engine = OMLXEmbeddingEngine(
            base_url="http://127.0.0.1:8000",
            model="Qwen3-Embedding-0.6B",
        )
        status = engine.ensure_model_ready()
        self.assertTrue(status["ok"])
        self.assertEqual(status["status"], "ready")
        self.assertEqual(status["model"], "Qwen3-Embedding-0.6B")
        self.assertIsNone(status["dimension"])
        self.assertEqual(engine.list_local_models(), [
            "mlx-community/Qwen3-Embedding-0.6B-4bit",
            "bge-m3",
        ])
        self.assertTrue(engine.is_model_available("bge-m3"))
        self.assertFalse(engine.is_model_available("Qwen3-Embedding-8B"))

        for call in mock_urlopen.call_args_list:
            req = call.args[0]
            self.assertEqual(req.full_url, "http://127.0.0.1:8000/v1/models")
            self.assertNotIn("/embeddings", req.full_url)

    @patch("urllib.request.urlopen")
    def test_ensure_model_ready_offline_and_missing_model(self, mock_urlopen):
        engine = OMLXEmbeddingEngine(base_url="http://127.0.0.1:8000")
        mock_urlopen.side_effect = urllib.error.URLError(
            ConnectionRefusedError(61, "Connection refused")
        )
        offline_status = engine.ensure_model_ready()
        self.assertFalse(offline_status["ok"])
        self.assertIn("not running", offline_status["reason"])

        mock_urlopen.side_effect = None
        mock_urlopen.return_value = _json_response(
            {"data": [{"id": "Qwen3-Reranker-0.6B"}]}
        )
        missing_status = engine.ensure_model_ready()
        self.assertFalse(missing_status["ok"])
        self.assertFalse(missing_status.get("can_pull", False))
        self.assertIn("Qwen3-Embedding-0.6B", missing_status["reason"])

    @patch("urllib.request.urlopen")
    def test_unload_model_is_runtime_managed_and_updates_lifecycle(self, mock_urlopen):
        mock_urlopen.return_value = _json_response(
            {"data": [{"index": 0, "embedding": [0.3] * 1024}]}
        )
        engine = OMLXEmbeddingEngine(base_url="http://127.0.0.1:8000")
        lifecycle = EmbeddingLifecycle(engine=engine, policy="0")

        with lifecycle.session("index"):
            vec = engine.encode_text("def run(): pass")
            self.assertEqual(len(vec), 1024)
            self.assertTrue(lifecycle.is_loaded)

        # Immediate release called engine.unload_model() without any HTTP call
        self.assertFalse(lifecycle.is_loaded)
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertEqual(
            mock_urlopen.call_args[0][0].full_url,
            "http://127.0.0.1:8000/v1/embeddings",
        )


class TestOMLXBatchAndDualQueryCache(unittest.TestCase):
    @patch("urllib.request.urlopen")
    def test_encode_batch_sorts_by_index_and_dual_query_caches(self, mock_urlopen):
        sent_payloads = []
        vec_a = [0.1] * 1024
        vec_b = [0.9] * 1024

        def fake_urlopen(req, timeout=30):
            payload = json.loads(req.data.decode("utf-8"))
            sent_payloads.append((req.full_url, payload))
            if len(payload["input"]) == 2 and "Instruct:" in payload["input"][0]:
                return _json_response(
                    {
                        "data": [
                            {"index": 1, "embedding": vec_b},
                            {"index": 0, "embedding": vec_a},
                        ]
                    }
                )
            return _json_response(
                {
                    "data": [
                        {"index": 1, "embedding": vec_b},
                        {"index": 0, "embedding": vec_a},
                    ]
                }
            )

        mock_urlopen.side_effect = fake_urlopen

        engine = OMLXEmbeddingEngine(
            base_url="http://127.0.0.1:8000",
            model="Qwen3-Embedding-0.6B",
        )
        self.assertEqual(engine.encode_batch([]), [])

        batch = engine.encode_batch(["first", "second"], field_type="signature")
        self.assertEqual(batch, [vec_a, vec_b])
        self.assertEqual(sent_payloads[0][0], "http://127.0.0.1:8000/v1/embeddings")
        # Document chunks never receive query instructions
        self.assertEqual(sent_payloads[0][1]["input"], ["first", "second"])

        # Qwen3 dual query sends single batched call with signature + body instructions
        s_vec, b_vec = engine.encode_query_dual("verify jwt")
        self.assertEqual(len(sent_payloads), 2)
        self.assertEqual(len(sent_payloads[1][1]["input"]), 2)
        self.assertIn("function signatures", sent_payloads[1][1]["input"][0])
        self.assertIn("implementations and logic", sent_payloads[1][1]["input"][1])
        self.assertEqual(s_vec, vec_a)
        self.assertEqual(b_vec, vec_b)

        # Mutating returned vector does not corrupt cached entry
        s_vec[0] = 42.0
        s_hit, b_hit = engine.encode_query_dual("verify jwt")
        self.assertEqual(len(sent_payloads), 2)
        self.assertEqual(s_hit[0], 0.1)
        self.assertEqual(b_hit[0], 0.9)

        # Non-Qwen3 model uses raw query strings without Instruct prefix
        non_qwen = OMLXEmbeddingEngine(
            base_url="http://127.0.0.1:8000",
            model="bge-m3",
        )
        non_qwen.encode_query_dual("verify jwt")
        self.assertEqual(sent_payloads[-1][1]["input"], ["verify jwt", "verify jwt"])

    @patch("urllib.request.urlopen")
    def test_query_lru_eviction_and_un_cached_offline_fallback(self, mock_urlopen):
        call_lock = threading.Lock()
        remote_calls = []

        def fake_urlopen(req, timeout=30):
            payload = json.loads(req.data.decode("utf-8"))
            with call_lock:
                remote_calls.append(payload["model"])
            return _json_response(
                {
                    "data": [
                        {"index": 0, "embedding": [0.25] * 1024},
                        {"index": 1, "embedding": [0.75] * 1024},
                    ]
                }
            )

        mock_urlopen.side_effect = fake_urlopen
        engine = OMLXEmbeddingEngine(
            base_url="http://127.0.0.1:8000",
            model="Qwen3-Embedding-0.6B",
        )

        for i in range(512):
            engine.encode_query_dual(f"q_{i}")
        self.assertEqual(len(remote_calls), 512)
        self.assertEqual(len(engine._query_cache), 512)

        # Promote q_0 and evict q_1
        engine.encode_query_dual("q_0")
        engine.encode_query_dual("q_512")
        self.assertEqual(len(remote_calls), 513)
        self.assertEqual(len(engine._query_cache), 512)
        engine.encode_query_dual("q_0")
        self.assertEqual(len(remote_calls), 513)
        engine.encode_query_dual("q_1")
        self.assertEqual(len(remote_calls), 514)

        # Degraded query fallback is NOT cached even when 1024-dim is already established
        mock_urlopen.side_effect = urllib.error.URLError(
            ConnectionRefusedError(61, "refused")
        )
        s_off, b_off = engine.encode_query_dual("fresh offline query")
        self.assertEqual(len(s_off), 384)
        self.assertEqual(len(b_off), 384)
        self.assertEqual(len(engine._query_cache), 512)

        # Once oMLX recovers, fresh offline query succeeds and gets cached
        mock_urlopen.side_effect = fake_urlopen
        s_on, b_on = engine.encode_query_dual("fresh offline query")
        self.assertEqual(len(s_on), 1024)
        self.assertEqual(len(b_on), 1024)
        prev = len(remote_calls)
        engine.encode_query_dual("fresh offline query")
        self.assertEqual(len(remote_calls), prev)

        # Concurrent dual queries remain thread-safe and bounded at 512 entries
        barrier = threading.Barrier(8)
        errors = []

        def worker(idx):
            try:
                barrier.wait(timeout=5)
                for j in range(10):
                    s, b = engine.encode_query_dual(f"concurrent_{(idx + j) % 4}")
                    self.assertEqual(len(s), 1024)
                    self.assertEqual(len(b), 1024)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertLessEqual(len(engine._query_cache), 512)

    @patch("urllib.request.urlopen")
    def test_encode_batch_handles_missing_index_and_invalid_payloads(self, mock_urlopen):
        engine = OMLXEmbeddingEngine(base_url="http://127.0.0.1:8000")
        mock_urlopen.return_value = _json_response(
            {
                "data": [
                    {"embedding": [0.1] * 512},
                    {"index": None, "embedding": [0.2] * 512},
                ]
            }
        )
        vecs = engine.encode_batch(["p0", "p1"])
        self.assertEqual(vecs[0][0], 0.1)
        self.assertEqual(vecs[1][0], 0.2)
        self.assertEqual(engine.dimension, 512)

        # Mismatched vector dimensions reject silent corruption when non-fallback dim is established
        mock_urlopen.return_value = _json_response(
            {
                "data": [
                    {"index": 0, "embedding": [0.1] * 512},
                    {"index": 1, "embedding": [0.2] * 256},
                ]
            }
        )
        with self.assertRaises(RuntimeError):
            engine.encode_batch(["p0", "p1"])

        # Unestablished engine falls back cleanly on malformed payload unless strict=True
        fresh = OMLXEmbeddingEngine(base_url="http://127.0.0.1:8000")
        mock_urlopen.return_value = _json_response({"data": []})
        fb = fresh.encode_batch(["p0", "p1"])
        self.assertEqual([len(v) for v in fb], [384, 384])


class TestOMLXRetriesAndDimensionGuard(unittest.TestCase):
    @patch("src.indexer.embeddings.time.sleep")
    @patch("urllib.request.urlopen")
    def test_transient_retries_and_strict_dimension_guard(self, mock_urlopen, mock_sleep):
        engine = OMLXEmbeddingEngine(base_url="http://127.0.0.1:8000")
        embed_url = "http://127.0.0.1:8000/v1/embeddings"

        # 1. Single 503 recovers after 0.25s backoff
        mock_urlopen.side_effect = [
            _http_error(embed_url, 503, "Busy"),
            _json_response({"data": [{"index": 0, "embedding": [0.1] * 1024}]}),
        ]
        vec = engine.encode_text("def foo(): pass")
        self.assertEqual(len(vec), 1024)
        mock_sleep.assert_called_once_with(0.25)

        # 2. 429 and 408 / Timeouts recover after 0.25s and 0.75s backoffs
        mock_sleep.reset_mock()
        mock_urlopen.side_effect = [
            _http_error(embed_url, 429, "Too Many Requests"),
            _http_error(embed_url, 408, "Request Timeout"),
            _json_response(
                {
                    "data": [
                        {"index": 1, "embedding": [0.3] * 1024},
                        {"index": 0, "embedding": [0.2] * 1024},
                    ]
                }
            ),
        ]
        vecs = engine.encode_batch(["a", "b"])
        self.assertEqual(vecs[0][0], 0.2)
        self.assertEqual(vecs[1][0], 0.3)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [0.25, 0.75])

        # 2b. TimeoutErrors also retry up to 2 times (0.25s, 0.75s)
        mock_sleep.reset_mock()
        mock_urlopen.side_effect = [
            TimeoutError("timed out"),
            TimeoutError("timed out"),
            _json_response({"data": [{"index": 0, "embedding": [0.4] * 1024}]}),
        ]
        vec_t = engine.encode_text("def retry_timeout(): pass")
        self.assertEqual(vec_t[0], 0.4)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [0.25, 0.75])

        # 3. Established non-fallback dimension raises RuntimeError after retries exhaust
        mock_sleep.reset_mock()
        mock_urlopen.side_effect = [
            _http_error(embed_url, 502, "Bad Gateway"),
            _http_error(embed_url, 502, "Bad Gateway"),
            _http_error(embed_url, 502, "Bad Gateway"),
        ]
        with self.assertRaises(RuntimeError):
            engine.encode_batch(["c1", "c2"])
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [0.25, 0.75])

        # 4. Non-transient HTTP 401 fails fast without sleeping
        mock_sleep.reset_mock()
        mock_urlopen.side_effect = _http_error(embed_url, 401, "Unauthorized")
        with self.assertRaises(RuntimeError):
            engine.encode_text("def auth(): pass")
        mock_sleep.assert_not_called()

        # 5. Established via provenance dimension_provider raises RuntimeError even before probing
        mock_sleep.reset_mock()
        provenance_engine = OMLXEmbeddingEngine(
            base_url="http://127.0.0.1:8000",
            dimension_provider=lambda model: 1024,
        )
        mock_urlopen.side_effect = ConnectionRefusedError(61, "refused")
        with self.assertRaises(RuntimeError):
            provenance_engine.encode_text("def bar(): pass")
        mock_sleep.assert_not_called()

        # 6. Fallback-dim provenance (384) and unestablished runtime retain 384-dim offline fallback
        fallback_prov = OMLXEmbeddingEngine(
            base_url="http://127.0.0.1:8000",
            dimension_provider=lambda model: 384,
        )
        self.assertEqual(len(fallback_prov.encode_text("def baz(): pass")), 384)
        fresh = OMLXEmbeddingEngine(base_url="http://127.0.0.1:8000")
        fb = fresh.encode_batch(["c1", "c2"])
        self.assertEqual([len(v) for v in fb], [384, 384])
        mock_sleep.assert_not_called()
        with self.assertRaises(RuntimeError):
            fresh.encode_batch(["c1"], strict=True)


class TestEmbeddingFactoryRouting(unittest.TestCase):
    def test_factory_creates_omlx_and_offline_engines(self):
        with patch.dict("os.environ", {}, clear=True):
            omlx = EmbeddingFactory.create(
                provider="omlx",
                model="Qwen3-Embedding-4B",
                host="http://127.0.0.1:8000",
                api_key="tok",
            )
            self.assertIsInstance(omlx, OMLXEmbeddingEngine)
            self.assertEqual(omlx.base_url, "http://127.0.0.1:8000/v1")
            self.assertEqual(omlx.model, "Qwen3-Embedding-4B")
            self.assertEqual(omlx.api_key, "tok")

            offline = EmbeddingFactory.create(provider="offline")
            self.assertIsInstance(offline, AdvancedSubwordNeuralEngine)
            self.assertEqual(offline.dimension, 384)

        with patch.dict("os.environ", {"EMBEDDING_PROVIDER": "omlx"}, clear=True):
            env_omlx = EmbeddingFactory.create()
            self.assertIsInstance(env_omlx, OMLXEmbeddingEngine)
            self.assertEqual(env_omlx.model, DEFAULT_OMLX_EMBEDDING_MODEL)

        with patch.dict("os.environ", {"EMBEDDING_PROVIDER": "offline"}, clear=True):
            env_offline = EmbeddingFactory.create()
            self.assertIsInstance(env_offline, AdvancedSubwordNeuralEngine)
            self.assertEqual(env_offline.dimension, 384)


if __name__ == "__main__":
    unittest.main()
