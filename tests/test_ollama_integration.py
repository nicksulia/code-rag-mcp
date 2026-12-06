"""
Unit tests for Ollama embedding (default Qwen3-Embedding-0.6B) integration.
"""

import io
import json
import threading
import unittest
import urllib.error
from unittest.mock import patch, MagicMock
from src.indexer.embeddings import (
    BaseEmbeddingEngine,
    OllamaEmbeddingEngine,
    EmbeddingFactory,
    format_query_instruction,
)


class TestOllamaIntegration(unittest.TestCase):
    def test_ollama_embedding_engine_factory(self):
        engine = EmbeddingFactory.create(
            provider="ollama", model="qwen3-embedding:8b", host="http://localhost:11434"
        )
        self.assertIsInstance(engine, OllamaEmbeddingEngine)
        self.assertEqual(engine.model, "qwen3-embedding:8b")
        self.assertEqual(engine.host, "http://localhost:11434")

    @patch("urllib.request.urlopen")
    def test_ollama_api_embed_encoding(self, mock_urlopen):
        # Mock /api/embed response with 4096-dim vector for Qwen3-Embedding-8B
        mock_embedding = [0.01] * 4096
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(
            {"model": "qwen3-embedding:8b", "embeddings": [mock_embedding]}
        ).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_response

        engine = OllamaEmbeddingEngine(
            model="qwen3-embedding:8b", host="http://localhost:11434"
        )
        vec = engine.encode_text(
            "def authenticate_user(): pass", field_type="signature"
        )

        self.assertEqual(len(vec), 4096)
        self.assertEqual(engine.dimension, 4096)

    @patch("urllib.request.urlopen")
    def test_ollama_model_presence_check(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.read.return_value = json.dumps(
            {
                "models": [
                    {"name": "qwen3-embedding:8b", "size": 4500000000},
                    {"name": "qwen2.5-coder:7b", "size": 4700000000},
                ]
            }
        ).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_response

        engine = OllamaEmbeddingEngine(
            model="qwen3-embedding:8b", host="http://localhost:11434"
        )
        self.assertTrue(engine.is_server_online())
        self.assertTrue(engine.is_model_available("qwen3-embedding:8b"))
        self.assertFalse(engine.is_model_available("llama3.3:70b"))

        status = engine.ensure_model_ready()
        self.assertTrue(status["ok"])

    @patch("urllib.request.urlopen")
    def test_ollama_pull_model_progress(self, mock_urlopen):
        # Simulate streaming JSON chunks during pull
        mock_response = MagicMock()
        mock_response.__iter__.return_value = [
            json.dumps({"status": "pulling manifest"}).encode("utf-8") + b"\n",
            json.dumps(
                {"status": "downloading", "completed": 500, "total": 1000}
            ).encode("utf-8")
            + b"\n",
            json.dumps({"status": "success"}).encode("utf-8") + b"\n",
        ]
        mock_urlopen.return_value.__enter__.return_value = mock_response

        engine = OllamaEmbeddingEngine(
            model="qwen3-embedding:8b", host="http://localhost:11434"
        )
        progress_events = []

        def on_progress(msg, c, t):
            progress_events.append((msg, c, t))

        ok = engine.pull_model("qwen3-embedding:8b", progress_callback=on_progress)
        self.assertTrue(ok)
        self.assertEqual(len(progress_events), 3)
        self.assertEqual(progress_events[1], ("downloading", 500, 1000))

    @patch("urllib.request.urlopen")
    def test_ollama_unload_model(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.status = 200
        mock_urlopen.return_value.__enter__.return_value = mock_response

        engine = OllamaEmbeddingEngine(
            model="qwen3-embedding:0.6b", host="http://localhost:11434"
        )
        ok = engine.unload_model()
        self.assertTrue(ok)

    def test_format_query_instruction_qwen3_vs_non_qwen3_and_base_dual(self):
        q = "authenticate jwt token"
        sig_q = format_query_instruction("qwen3-embedding:0.6b", q, "signature")
        body_q = format_query_instruction("Qwen3-Embedding-8B", q, "body")
        gen_q = format_query_instruction("qwen3-embedding:4b", q, "general")

        self.assertTrue(sig_q.startswith("Instruct: "))
        self.assertIn("function signatures, symbol names, file paths, and docstrings\nQuery: authenticate jwt token", sig_q)
        self.assertTrue(body_q.startswith("Instruct: "))
        self.assertIn("source code implementations and logic\nQuery: authenticate jwt token", body_q)
        self.assertNotEqual(sig_q, body_q)
        self.assertTrue(gen_q.endswith("\nQuery: authenticate jwt token"))

        self.assertEqual(format_query_instruction("nomic-embed-text", q, "signature"), q)
        self.assertEqual(format_query_instruction(None, q, "body"), q)

        recorded = []

        class MinimalBaseEngine(BaseEmbeddingEngine):
            @property
            def dimension(self) -> int:
                return 3

            def encode_text(self, text: str, field_type: str = "general"):
                recorded.append((field_type, text))
                return [1.0, 0.0, 0.0] if field_type == "signature" else [0.0, 1.0, 0.0]

        base = MinimalBaseEngine()
        s_vec, b_vec = base.encode_query_dual(q)
        self.assertEqual(s_vec, [1.0, 0.0, 0.0])
        self.assertEqual(b_vec, [0.0, 1.0, 0.0])
        self.assertEqual(recorded, [("signature", q), ("body", q)])

    @patch("urllib.request.urlopen")
    def test_encode_query_dual_single_batch_and_raw_chunks(self, mock_urlopen):
        sent_payloads = []

        def fake_urlopen(req, timeout=12):
            payload = json.loads(req.data.decode("utf-8"))
            sent_payloads.append(payload)
            count = len(payload["input"]) if isinstance(payload["input"], list) else 1
            resp = MagicMock()
            resp.read.return_value = json.dumps(
                {"embeddings": [[float(i + 1)] * 1024 for i in range(count)]}
            ).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        mock_urlopen.side_effect = fake_urlopen

        qwen = OllamaEmbeddingEngine(model="qwen3-embedding:0.6b", host="http://localhost:11434")
        sig_v, body_v = qwen.encode_query_dual("parse config")
        self.assertEqual(len(sent_payloads), 1)
        self.assertEqual(len(sent_payloads[0]["input"]), 2)
        self.assertIn("function signatures", sent_payloads[0]["input"][0])
        self.assertIn("implementations and logic", sent_payloads[0]["input"][1])
        self.assertEqual(len(sig_v), 1024)
        self.assertEqual(len(body_v), 1024)

        # Mutating returned vectors must not mutate cache
        sig_v[0] = 999.0
        cached_sig, _ = qwen.encode_query_dual("parse config")
        self.assertEqual(cached_sig[0], 1.0)
        self.assertEqual(len(sent_payloads), 1)

        # Chunk indexing never prepends query instructions
        qwen.encode_batch(["def parse(): pass"], field_type="signature")
        self.assertEqual(sent_payloads[-1]["input"], ["def parse(): pass"])

        # Non-Qwen3 engine issues single batched request with raw query strings
        nomic = OllamaEmbeddingEngine(model="nomic-embed-text", host="http://localhost:11434")
        nomic.encode_query_dual("parse config")
        self.assertEqual(sent_payloads[-1]["input"], ["parse config", "parse config"])

    @patch("urllib.request.urlopen")
    def test_query_lru_cache_eviction_and_thread_safety(self, mock_urlopen):
        call_lock = threading.Lock()
        remote_calls = []

        def fake_urlopen(req, timeout=12):
            payload = json.loads(req.data.decode("utf-8"))
            with call_lock:
                remote_calls.append(payload["model"])
            resp = MagicMock()
            resp.read.return_value = json.dumps(
                {"embeddings": [[0.25] * 1024, [0.75] * 1024]}
            ).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        mock_urlopen.side_effect = fake_urlopen
        engine = OllamaEmbeddingEngine(model="qwen3-embedding:0.6b", host="http://localhost:11434")

        for i in range(512):
            engine.encode_query_dual(f"query_{i}")
        self.assertEqual(len(remote_calls), 512)
        self.assertEqual(len(engine._query_cache), 512)

        # Touch query_0 to promote to MRU, then insert query_512 so query_1 is evicted
        engine.encode_query_dual("query_0")
        self.assertEqual(len(remote_calls), 512)
        engine.encode_query_dual("query_512")
        self.assertEqual(len(remote_calls), 513)
        self.assertEqual(len(engine._query_cache), 512)

        # query_0 remains cached, query_1 was evicted and triggers remote call
        engine.encode_query_dual("query_0")
        self.assertEqual(len(remote_calls), 513)
        engine.encode_query_dual("query_1")
        self.assertEqual(len(remote_calls), 514)

        # Switching model keys separately
        engine.model = "qwen3-embedding:4b"
        engine.encode_query_dual("query_0")
        self.assertEqual(len(remote_calls), 515)

        # Concurrent dual queries stay thread-safe and bounded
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

    @patch("src.indexer.embeddings.time.sleep")
    @patch("urllib.request.urlopen")
    def test_query_offline_fallback_never_cached_and_recovers(self, mock_urlopen, mock_sleep):
        engine = OllamaEmbeddingEngine(model="qwen3-embedding:0.6b", host="http://localhost:11434")
        # Even when non-fallback dimension was already established, query context degrades gracefully
        engine._dim = 1024
        engine._dim_resolved = True

        mock_urlopen.side_effect = urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
        s_off, b_off = engine.encode_query_dual("auth flow")
        self.assertEqual(len(s_off), 384)
        self.assertEqual(len(b_off), 384)
        self.assertEqual(len(engine._query_cache), 0)
        mock_sleep.assert_not_called()

        # Runtime recovery must not return stale cached fallback vectors
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(
            {"embeddings": [[0.5] * 1024, [0.25] * 1024]}
        ).encode("utf-8")
        mock_urlopen.side_effect = None
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        s_on, b_on = engine.encode_query_dual("auth flow")
        self.assertEqual(len(s_on), 1024)
        self.assertEqual(len(b_on), 1024)
        self.assertEqual(len(engine._query_cache), 1)
        prev_calls = mock_urlopen.call_count
        engine.encode_query_dual("auth flow")
        self.assertEqual(mock_urlopen.call_count, prev_calls)

    @patch("src.indexer.embeddings.time.sleep")
    @patch("urllib.request.urlopen")
    def test_transient_retry_404_fast_fallback_and_strict_guard(self, mock_urlopen, mock_sleep):
        def ok_ctx(payload_dict):
            resp = MagicMock()
            resp.read.return_value = json.dumps(payload_dict).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        # 1. Transient 503 then 200 on encode_text -> 1 retry with 0.25s backoff
        engine = OllamaEmbeddingEngine(model="qwen3-embedding:0.6b")
        mock_urlopen.side_effect = [
            urllib.error.HTTPError("http://localhost:11434/api/embed", 503, "Busy", {}, None),
            ok_ctx({"embeddings": [[0.1] * 1024]}),
        ]
        vec = engine.encode_text("def a(): pass")
        self.assertEqual(len(vec), 1024)
        mock_sleep.assert_called_once_with(0.25)

        # 2. Two Timeouts then 200 on encode_batch -> 2 retries (0.25s, 0.75s)
        mock_sleep.reset_mock()
        mock_urlopen.side_effect = [
            TimeoutError("timed out"),
            TimeoutError("timed out"),
            ok_ctx({"embeddings": [[0.2] * 1024, [0.3] * 1024]}),
        ]
        vecs = engine.encode_batch(["a", "b"])
        self.assertEqual(len(vecs), 2)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [0.25, 0.75])

        # 3. HTTP 404 on /api/embed in encode_batch fails fast without sleep and falls back to /api/embeddings
        mock_sleep.reset_mock()
        urls_called = []

        def legacy_urlopen(req, timeout=12):
            urls_called.append(req.full_url)
            if req.full_url.endswith("/api/embed"):
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
            return ok_ctx({"embedding": [0.4] * 1024})

        mock_urlopen.side_effect = legacy_urlopen
        vecs_legacy = engine.encode_batch(["x", "y"])
        self.assertEqual(len(vecs_legacy), 2)
        self.assertEqual(
            urls_called,
            [
                "http://localhost:11434/api/embed",
                "http://localhost:11434/api/embeddings",
                "http://localhost:11434/api/embeddings",
            ],
        )
        mock_sleep.assert_not_called()

        # 4. Non-404 exhausted batch retries do NOT amplify into N*3 encode_text calls,
        #    and active non-fallback dimension raises RuntimeError
        mock_sleep.reset_mock()
        mock_urlopen.side_effect = urllib.error.HTTPError(
            "http://localhost:11434/api/embed", 503, "Down", {}, None
        )
        with self.assertRaises(RuntimeError):
            engine.encode_batch(["c1", "c2", "c3", "c4"])
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [0.25, 0.75])

        # 5. ConnectionRefusedError fails fast without sleep; unestablished engine retains fallback
        mock_sleep.reset_mock()
        fresh = OllamaEmbeddingEngine(model="qwen3-embedding:0.6b")
        mock_urlopen.side_effect = ConnectionRefusedError(61, "refused")
        fb = fresh.encode_batch(["c1", "c2"])
        self.assertEqual([len(v) for v in fb], [384, 384])
        mock_sleep.assert_not_called()
        with self.assertRaises(RuntimeError):
            fresh.encode_batch(["c1"], strict=True)


if __name__ == "__main__":
    unittest.main()
