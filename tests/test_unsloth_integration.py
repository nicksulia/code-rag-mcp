"""
Unit tests for Unsloth / vLLM / OpenAI-compatible embedding integration.
"""

import json
import unittest
import urllib.error
from unittest.mock import patch, MagicMock
from src.indexer.embeddings import UnslothEmbeddingEngine, EmbeddingFactory


class TestUnslothIntegration(unittest.TestCase):
    def test_unsloth_embedding_factory(self):
        engine = EmbeddingFactory.create(
            provider="unsloth",
            model="Qwen/Qwen2.5-Coder-7B",
            host="http://localhost:8000/v1",
        )
        self.assertIsInstance(engine, UnslothEmbeddingEngine)
        self.assertEqual(engine.model, "Qwen/Qwen2.5-Coder-7B")
        self.assertEqual(engine.base_url, "http://localhost:8000/v1")

    @patch("urllib.request.urlopen")
    def test_unsloth_embeddings_call(self, mock_urlopen):
        mock_embedding = [0.05] * 4096
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(
            {"data": [{"embedding": mock_embedding, "index": 0}]}
        ).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_response

        engine = UnslothEmbeddingEngine(
            base_url="http://localhost:8000/v1", model="Qwen/Qwen2.5-Coder-7B"
        )
        vec = engine.encode_text("def test_function(): pass", field_type="signature")

        self.assertEqual(len(vec), 4096)
        self.assertEqual(engine.dimension, 4096)

    @patch("urllib.request.urlopen")
    def test_unsloth_encode_batch_sorts_by_index_and_resolves_dim(self, mock_urlopen):
        vec0 = [0.1] * 1024
        vec1 = [0.9] * 1024
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(
            {
                "data": [
                    {"embedding": vec1, "index": 1},
                    {"embedding": vec0, "index": 0},
                ]
            }
        ).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_response

        engine = UnslothEmbeddingEngine(
            base_url="http://localhost:8000/v1", model="qwen3-embedding:0.6b"
        )
        self.assertFalse(engine._dim_resolved)
        batch = engine.encode_batch(["first", "second"], field_type="signature")
        self.assertEqual(batch, [vec0, vec1])
        self.assertEqual(engine._dim, 1024)
        self.assertTrue(engine._dim_resolved)

    @patch("urllib.request.urlopen")
    def test_unsloth_encode_query_dual_cache_and_offline_fallback(self, mock_urlopen):
        engine = UnslothEmbeddingEngine(
            base_url="http://localhost:8000/v1", model="qwen3-embedding:8b"
        )
        # Offline failure returns fallback without caching
        mock_urlopen.side_effect = urllib.error.URLError(ConnectionRefusedError(61, "refused"))
        s_off, b_off = engine.encode_query_dual("jwt verify")
        self.assertEqual(len(s_off), 4096)
        self.assertEqual(len(b_off), 4096)
        self.assertEqual(len(engine._query_cache), 0)
        with self.assertRaises(RuntimeError):
            engine.encode_batch(["chunk"], strict=True)

        # Online recovery uses single batched /v1/embeddings request with Qwen3 instructions and caches
        sent = []

        def fake_urlopen(req, timeout=25):
            payload = json.loads(req.data.decode("utf-8"))
            sent.append(payload)
            resp = MagicMock()
            resp.read.return_value = json.dumps(
                {
                    "data": [
                        {"index": 1, "embedding": [0.8] * 4096},
                        {"index": 0, "embedding": [0.2] * 4096},
                    ]
                }
            ).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        mock_urlopen.side_effect = fake_urlopen
        s_on, b_on = engine.encode_query_dual("jwt verify")
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(sent[0]["input"]), 2)
        self.assertIn("function signatures", sent[0]["input"][0])
        self.assertIn("implementations and logic", sent[0]["input"][1])
        self.assertEqual(s_on[0], 0.2)
        self.assertEqual(b_on[0], 0.8)
        self.assertEqual(len(engine._query_cache), 1)

        # Cache hit avoids duplicate HTTP request
        s_hit, b_hit = engine.encode_query_dual("jwt verify")
        self.assertEqual(len(sent), 1)
        self.assertEqual(s_hit[0], 0.2)
        self.assertEqual(b_hit[0], 0.8)


if __name__ == "__main__":
    unittest.main()
