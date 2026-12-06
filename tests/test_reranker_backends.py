"""
Unit and integration tests for multi-backend Stage-3 cross-encoder reranking:
- OMLXCrossEncoderReranker (`POST {base_url}/rerank`, auth, normalization, fallbacks)
- OnnxCpuCrossEncoderReranker (strictly lazy `flashrank` import, CPU scoring, fallbacks)
- create_reranker() provider priority & parameter isolation
- HybridRetriever post-rerank ChunkClass/hop_decay preservation and fallback parity
"""

import json
import math
import os
import sys
import time
import types
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

from src.models.schema import (
    ChunkType,
    CodeChunk,
    ExpandedRepo,
    RelationDirection,
)
from src.retriever import (
    DEFAULT_OMLX_RERANKER_MODEL,
    DEFAULT_ONNX_RERANKER_MODEL,
    DEFAULT_RERANKER_MAX_CANDIDATES,
    DEFAULT_RERANKER_TIMEOUT,
    HybridRetriever,
    OMLXCrossEncoderReranker,
    OllamaCrossEncoderReranker,
    OnnxCpuCrossEncoderReranker,
    create_reranker,
)
from src.retriever.reranker import DEFAULT_OMLX_HOST


def _make_chunk(
    chunk_id: str,
    file_path: str,
    symbol_name: str = None,
    repo_id: str = "repo-a",
    raw_content: str = None,
) -> CodeChunk:
    body = raw_content or f"def {symbol_name or chunk_id}():\n    return '{chunk_id}'\n"
    return CodeChunk(
        chunk_id=chunk_id,
        repo_id=repo_id,
        file_path=file_path,
        language="python",
        start_line=1,
        end_line=10,
        raw_content=body,
        enriched_content=f"// Context\n{body}",
        symbol_name=symbol_name,
        chunk_type=ChunkType.FUNCTION,
    )


def _mock_retriever(dense_results, sparse_results, **kwargs):
    vec_store = MagicMock()
    lex_store = MagicMock()
    graph_store = MagicMock()
    vec_store.search_vector.side_effect = (
        lambda query, repo_ids=None, limit=15, sig_weight=0.6: [
            (c, 1.0) for c in dense_results[:limit]
        ]
    )
    by_id = {c.chunk_id: c for c in list(dense_results) + list(sparse_results)}
    lex_store.search_bm25.side_effect = (
        lambda query, repo_ids=None, limit=15, field_weights=None: [
            (c.chunk_id, 1.0, []) for c in sparse_results[:limit]
        ]
    )
    vec_store.get_chunk.side_effect = lambda cid: by_id.get(cid)
    graph_store.get_symbol_centrality.return_value = 0.0
    graph_store.get_callers.return_value = []
    graph_store.get_callees.return_value = []
    kwargs.setdefault("dense_weight", 1.0)
    kwargs.setdefault("sparse_weight", 1.0)
    return HybridRetriever(vec_store, lex_store, graph_store, **kwargs)


class _FakeHTTPResponse:
    def __init__(self, payload, status: int = 200):
        if isinstance(payload, (bytes, bytearray)):
            self._raw = bytes(payload)
        elif isinstance(payload, str):
            self._raw = payload.encode("utf-8")
        else:
            self._raw = json.dumps(payload).encode("utf-8")
        self.status = status
        self.headers = {}

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


def _make_fake_flashrank_module(
    rerank_fn=None,
    init_spy=None,
    init_error=None,
):
    mod = types.ModuleType("flashrank")

    class FakeRerankRequest:
        def __init__(self, query=None, passages=None):
            self.query = query
            self.passages = passages

    class FakeRanker:
        def __init__(self, **kwargs):
            if init_spy is not None:
                init_spy.append(dict(kwargs))
            if init_error is not None:
                raise init_error

        def rerank(self, request):
            if rerank_fn is not None:
                return rerank_fn(request)
            return [
                {"id": p["id"], "text": p["text"], "score": 0.5}
                for p in request.passages
            ]

    mod.Ranker = FakeRanker
    mod.RerankRequest = FakeRerankRequest
    return mod


class TestLazyZeroDepImports(unittest.TestCase):
    def test_no_flashrank_or_onnxruntime_imported_on_init_or_default_search(self):
        with patch.dict(sys.modules):
            sys.modules.pop("flashrank", None)
            sys.modules.pop("onnxruntime", None)

            rr = OnnxCpuCrossEncoderReranker()
            self.assertEqual(rr.model, DEFAULT_ONNX_RERANKER_MODEL)
            self.assertNotIn("flashrank", sys.modules)
            self.assertNotIn("onnxruntime", sys.modules)

            with patch.dict(os.environ, {"RERANKER_PROVIDER": "onnx"}, clear=False):
                os.environ.pop("RERANKER_ENABLED", None)
                created = create_reranker()
                self.assertIsInstance(created, OnnxCpuCrossEncoderReranker)
                self.assertNotIn("flashrank", sys.modules)
                self.assertNotIn("onnxruntime", sys.modules)

                c1 = _make_chunk("c1", "src/a.py", "alpha")
                c2 = _make_chunk("c2", "src/b.py", "beta")
                retriever = _mock_retriever([c1, c2], [c1], reranker_provider="onnx")
                with patch("urllib.request.urlopen") as mock_http:
                    results = retriever.search("alpha", top_k=2)

                self.assertEqual([r.chunk.chunk_id for r in results], ["c1", "c2"])
                mock_http.assert_not_called()
                self.assertNotIn("flashrank", sys.modules)
                self.assertNotIn("onnxruntime", sys.modules)


class TestOMLXCrossEncoderReranker(unittest.TestCase):
    def test_defaults_env_url_normalization_and_clamping(self):
        with patch.dict(os.environ, {}, clear=False):
            for key in ("OMLX_RERANKER_MODEL", "OMLX_HOST", "OMLX_BASE_URL", "OMLX_API_KEY"):
                os.environ.pop(key, None)

            rr = OMLXCrossEncoderReranker(timeout=99.0, max_candidates=99)
            self.assertEqual(rr.model, DEFAULT_OMLX_RERANKER_MODEL)
            self.assertEqual(rr.base_url, DEFAULT_OMLX_HOST)
            self.assertEqual(rr.host, DEFAULT_OMLX_HOST)
            self.assertIsNone(rr.api_key)
            self.assertEqual(rr.timeout, DEFAULT_RERANKER_TIMEOUT)
            self.assertEqual(rr.max_candidates, DEFAULT_RERANKER_MAX_CANDIDATES)

            rr_low = OMLXCrossEncoderReranker(timeout=-1.0, max_candidates=0)
            self.assertEqual(rr_low.timeout, DEFAULT_RERANKER_TIMEOUT)
            self.assertEqual(rr_low.max_candidates, 1)

            rr_tiny = OMLXCrossEncoderReranker(timeout=0.001, max_candidates="bad")
            self.assertEqual(rr_tiny.timeout, 0.01)
            self.assertEqual(rr_tiny.max_candidates, DEFAULT_RERANKER_MAX_CANDIDATES)

        cases = [
            ("http://127.0.0.1:8000", "http://127.0.0.1:8000/v1"),
            ("http://127.0.0.1:8000/", "http://127.0.0.1:8000/v1"),
            ("http://127.0.0.1:8000/v1", "http://127.0.0.1:8000/v1"),
            ("http://127.0.0.1:8000/v1/", "http://127.0.0.1:8000/v1"),
            ("http://localhost:9000/proxy", "http://localhost:9000/proxy/v1"),
            ("http://localhost:9000/proxy/v1/", "http://localhost:9000/proxy/v1"),
            ("http://localhost:9000/myv1", "http://localhost:9000/myv1/v1"),
        ]
        for raw_host, expected in cases:
            self.assertEqual(OMLXCrossEncoderReranker(host=raw_host).base_url, expected)

        with patch.dict(
            os.environ,
            {
                "OMLX_RERANKER_MODEL": "custom-rerank",
                "OMLX_BASE_URL": "http://127.0.0.1:8088",
                "OMLX_API_KEY": "env-secret",
            },
            clear=False,
        ):
            os.environ.pop("OMLX_HOST", None)
            env_rr = OMLXCrossEncoderReranker()
            self.assertEqual(env_rr.model, "custom-rerank")
            self.assertEqual(env_rr.base_url, "http://127.0.0.1:8088/v1")
            self.assertEqual(env_rr.api_key, "env-secret")

            with patch.dict(os.environ, {"OMLX_HOST": "http://127.0.0.1:8099/"}, clear=False):
                host_override = OMLXCrossEncoderReranker()
                self.assertEqual(host_override.base_url, "http://127.0.0.1:8099/v1")

    def test_single_batched_rerank_request_auth_and_candidate_cap_30(self):
        chunks = [
            (
                _make_chunk(
                    f"c_{i}",
                    f"src/m_{i}.py",
                    f"fn_{i}",
                    raw_content=("x" * 2000) if i == 0 else None,
                ),
                0.05 - i * 1e-4,
            )
            for i in range(40)
        ]
        seen_requests = []

        def fake_urlopen_no_auth(req, timeout=None):
            seen_requests.append((req, timeout))
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(req.full_url, "http://127.0.0.1:8000/v1/rerank")
            self.assertEqual(req.get_method(), "POST")
            self.assertNotIn("Authorization", req.headers)
            self.assertEqual(body["model"], DEFAULT_OMLX_RERANKER_MODEL)
            self.assertEqual(body["query"], "find auth")
            self.assertEqual(len(body["documents"]), 30)
            self.assertEqual(body["top_n"], 30)
            # First document body truncated to _MAX_DOC_CHARS (1500)
            header, doc_body = body["documents"][0].split("\n", 1)
            self.assertEqual(header, "Repository: repo-a | File: src/m_0.py | Symbol: fn_0")
            self.assertEqual(len(doc_body), 1500)

            results = [
                {"index": idx, "relevance_score": (idx + 1) / 30.0}
                for idx in range(30)
            ]
            return _FakeHTTPResponse({"results": results})

        with patch.dict(os.environ, {"OMLX_API_KEY": "   "}, clear=False):
            rr_no_auth = OMLXCrossEncoderReranker()
            with patch("urllib.request.urlopen", side_effect=fake_urlopen_no_auth):
                ranked = rr_no_auth.rerank("find auth", chunks, top_k=40)

        self.assertEqual(len(seen_requests), 1)
        self.assertEqual(len(ranked), 30)
        self.assertEqual(ranked[0][0].chunk_id, "c_29")
        self.assertEqual(ranked[-1][0].chunk_id, "c_0")

        # Now verify Authorization header is sent ONLY when api_key is non-empty
        seen_auth_headers = []

        def fake_urlopen_auth(req, timeout=None):
            seen_auth_headers.append(req.headers.get("Authorization"))
            return _FakeHTTPResponse(
                {
                    "data": [
                        {"index": 1, "score": 0.9},
                        {"index": 0, "score": 0.0},
                    ]
                }
            )

        rr_auth = OMLXCrossEncoderReranker(host="http://127.0.0.1:8000", api_key="secret-123")
        with patch("urllib.request.urlopen", side_effect=fake_urlopen_auth):
            ranked_auth = rr_auth.rerank("q", chunks[:2], top_k=2)

        self.assertEqual(seen_auth_headers, ["Bearer secret-123"])
        self.assertEqual([c.chunk_id for c, _ in ranked_auth], ["c_1", "c_0"])
        self.assertAlmostEqual(ranked_auth[0][1], 0.9, places=6)
        self.assertAlmostEqual(ranked_auth[1][1], 0.0, places=6)

    def test_logit_sigmoid_normalization_and_subset_ordering(self):
        c0 = _make_chunk("c0", "src/a.py", "a")
        c1 = _make_chunk("c1", "src/b.py", "b")
        c2 = _make_chunk("c2", "src/c.py", "c")
        c3 = _make_chunk("c3", "src/d.py", "d")
        cands = [(c0, 0.04), (c1, 0.03), (c2, 0.02), (c3, 0.01)]
        rr = OMLXCrossEncoderReranker()

        # Mixed raw logits (0.5 inside [0,1] alongside 3.0 and -2.0 outside [0,1])
        # must apply sigmoid uniformly so 3.0 > 0.5 > -2.0 stays strictly ordered,
        # while unreturned c1 sits below all scored items.
        payload = {
            "results": [
                {"index": 0, "relevance_score": -2.0},
                {"index": 3, "relevance_score": 0.5},
                {"index": 2, "relevance_score": 3.0},
            ]
        }
        with patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(payload)):
            ranked = rr.rerank("q", cands, top_k=4)

        self.assertEqual([c.chunk_id for c, _ in ranked], ["c2", "c3", "c0", "c1"])
        self.assertAlmostEqual(ranked[0][1], 1.0 / (1.0 + math.exp(-3.0)), places=6)
        self.assertAlmostEqual(ranked[1][1], 1.0 / (1.0 + math.exp(-0.5)), places=6)
        self.assertAlmostEqual(ranked[2][1], 1.0 / (1.0 + math.exp(2.0)), places=6)
        self.assertGreaterEqual(ranked[3][1], 0.0)
        self.assertLess(ranked[3][1], ranked[2][1])

        # Extreme logits must not raise OverflowError
        extreme_payload = {
            "results": [
                {"index": 0, "relevance_score": -1000.0},
                {"index": 1, "relevance_score": 1000.0},
            ]
        }
        with patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(extreme_payload)):
            ranked_ext = rr.rerank("q", cands[:2], top_k=2)
        self.assertEqual([c.chunk_id for c, _ in ranked_ext], ["c1", "c0"])
        self.assertEqual(ranked_ext[0][1], 1.0)
        self.assertEqual(ranked_ext[1][1], 0.0)

    def test_malformed_http_and_timeout_fallbacks_preserve_rrf_order(self):
        c1 = _make_chunk("c1", "src/a.py", "fn_a")
        c2 = _make_chunk("c2", "src/b.py", "fn_b")
        cands = [(c1, 0.031), (c2, 0.019)]
        rr = OMLXCrossEncoderReranker()

        self.assertEqual(rr.rerank("q", [], top_k=5), [])
        self.assertEqual(rr.rerank("q", cands, top_k=0), [])

        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            self.assertEqual(rr.rerank("q", cands, top_k=2), cands)

        err_500 = urllib.error.HTTPError("http://x", 500, "err", {}, None)
        try:
            with patch("urllib.request.urlopen", side_effect=err_500):
                self.assertEqual(rr.rerank("q", cands, top_k=2), cands)
        finally:
            err_500.close()

        with patch(
            "urllib.request.urlopen",
            return_value=_FakeHTTPResponse({"results": []}, status=503),
        ):
            self.assertEqual(rr.rerank("q", cands, top_k=2), cands)

        short_rr = OMLXCrossEncoderReranker(timeout=0.03)

        def slow_urlopen(req, timeout=None):
            time.sleep(0.06)
            return _FakeHTTPResponse({"results": [{"index": 1, "relevance_score": 0.9}]})

        with patch("urllib.request.urlopen", side_effect=slow_urlopen):
            self.assertEqual(short_rr.rerank("q", cands, top_k=2), cands)

        malformed_responses = [
            b"not-json",
            ["not", "an", "object"],
            {},
            {"results": []},
            {"results": ["bad-item"]},
            {"results": [{"index": -1, "relevance_score": 0.9}]},
            {"results": [{"index": 2, "relevance_score": 0.9}]},
            {"results": [{"index": True, "relevance_score": 0.9}]},
            {"results": [{"index": "0", "relevance_score": 0.9}]},
            {"results": [{"index": 0, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.1}]},
            {"results": [{"index": 0}]},
            {"results": [{"index": 0, "relevance_score": "nan"}]},
            {"results": [{"index": 0, "relevance_score": True}]},
        ]
        for bad_payload in malformed_responses:
            with patch(
                "urllib.request.urlopen",
                return_value=_FakeHTTPResponse(bad_payload),
            ):
                self.assertEqual(rr.rerank("q", cands, top_k=2), cands)


class TestOnnxCpuCrossEncoderReranker(unittest.TestCase):
    def test_mocked_flashrank_scoring_cap_and_logit_normalization(self):
        chunks = [
            (_make_chunk(f"c_{i}", f"src/m_{i}.py", f"fn_{i}"), 0.05 - i * 1e-4)
            for i in range(35)
        ]
        init_calls = []
        seen_requests = []

        def fake_rerank(req):
            seen_requests.append(req)
            # Return reverse-ordered raw scores including negative/positive logits
            return [
                {"id": p["id"], "text": p["text"], "score": float(p["id"] - 10)}
                for p in reversed(req.passages)
            ]

        fake_mod = _make_fake_flashrank_module(rerank_fn=fake_rerank, init_spy=init_calls)
        with patch.dict(
            os.environ,
            {"ONNX_RERANKER_MODEL": "custom-minilm", "ONNX_CACHE_DIR": "/tmp/onnx-cache"},
            clear=False,
        ):
            rr = OnnxCpuCrossEncoderReranker(timeout=99.0, max_candidates=99)
            self.assertEqual(rr.model, "custom-minilm")
            self.assertEqual(rr.cache_dir, "/tmp/onnx-cache")
            self.assertEqual(rr.timeout, DEFAULT_RERANKER_TIMEOUT)
            self.assertEqual(rr.max_candidates, DEFAULT_RERANKER_MAX_CANDIDATES)

            with patch.dict(sys.modules, {"flashrank": fake_mod}):
                ranked_first = rr.rerank("find helper", chunks, top_k=35)
                ranked_second = rr.rerank("second query", chunks[:3], top_k=2)

        # Ranker initialized lazily once and reused on subsequent calls
        self.assertEqual(len(init_calls), 1)
        self.assertEqual(
            init_calls[0],
            {"model_name": "custom-minilm", "cache_dir": "/tmp/onnx-cache"},
        )
        self.assertEqual(len(seen_requests), 2)
        self.assertEqual(seen_requests[0].query, "find helper")
        self.assertEqual(len(seen_requests[0].passages), 30)
        self.assertEqual(len(ranked_first), 30)
        self.assertEqual(ranked_first[0][0].chunk_id, "c_29")
        self.assertEqual(ranked_first[-1][0].chunk_id, "c_0")
        self.assertTrue(all(0.0 <= s <= 1.0 for _, s in ranked_first))
        self.assertEqual(len(ranked_second), 2)
        self.assertEqual([c.chunk_id for c, _ in ranked_second], ["c_2", "c_1"])

    def test_missing_flashrank_timeout_and_malformed_fallbacks(self):
        c1 = _make_chunk("c1", "src/a.py", "fn_a")
        c2 = _make_chunk("c2", "src/b.py", "fn_b")
        cands = [(c1, 0.031), (c2, 0.019)]

        # 1. Missing flashrank package -> logs warning, returns Stage-2 RRF order, no ImportError
        rr_missing = OnnxCpuCrossEncoderReranker()
        with patch.dict(sys.modules, {"flashrank": None}):
            with self.assertLogs("rag.retriever.reranker", level="WARNING") as cm:
                out_missing = rr_missing.rerank("q", cands, top_k=2)
        self.assertEqual(out_missing, cands)
        self.assertTrue(any("flashrank" in msg for msg in cm.output))

        # 2. Timeout exceeded during scoring -> graceful fallback
        def slow_rerank(req):
            time.sleep(0.06)
            return [{"id": 1, "score": 0.9}]

        rr_timeout = OnnxCpuCrossEncoderReranker(timeout=0.03)
        with patch.dict(sys.modules, {"flashrank": _make_fake_flashrank_module(rerank_fn=slow_rerank)}):
            self.assertEqual(rr_timeout.rerank("q", cands, top_k=2), cands)

        # 3. Ranker constructor raises -> graceful fallback
        rr_init_err = OnnxCpuCrossEncoderReranker()
        with patch.dict(
            sys.modules,
            {"flashrank": _make_fake_flashrank_module(init_error=RuntimeError("corrupt onnx"))},
        ):
            self.assertEqual(rr_init_err.rerank("q", cands, top_k=2), cands)

        # 4. Malformed flashrank payloads -> graceful fallback
        for bad_results in (
            [],
            "not-a-list",
            [{"id": 99, "score": 0.9}],
            [{"id": 0, "score": float("nan")}],
        ):
            rr_bad = OnnxCpuCrossEncoderReranker()
            with patch.dict(
                sys.modules,
                {"flashrank": _make_fake_flashrank_module(rerank_fn=lambda req, r=bad_results: r)},
            ):
                self.assertEqual(rr_bad.rerank("q", cands, top_k=2), cands)


class TestCreateRerankerAndHybridRetrieverIntegration(unittest.TestCase):
    def test_create_reranker_priority_aliases_and_host_isolation(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RERANKER_PROVIDER", None)
            os.environ.pop("OLLAMA_HOST", None)

            # Default fallback -> OllamaCrossEncoderReranker
            self.assertIsInstance(create_reranker(), OllamaCrossEncoderReranker)

            # embedding_provider == "omlx" selects OMLXCrossEncoderReranker
            rr_emb = create_reranker(
                embedding_provider="omlx",
                omlx_host="http://127.0.0.1:8123",
                omlx_api_key="tok",
            )
            self.assertIsInstance(rr_emb, OMLXCrossEncoderReranker)
            self.assertEqual(rr_emb.base_url, "http://127.0.0.1:8123/v1")
            self.assertEqual(rr_emb.api_key, "tok")

        # RERANKER_PROVIDER overrides embedding_provider without leaking omlx_host
        with patch.dict(os.environ, {"RERANKER_PROVIDER": "ollama"}, clear=False):
            os.environ.pop("OLLAMA_HOST", None)
            rr_env = create_reranker(
                embedding_provider="omlx",
                omlx_host="http://127.0.0.1:8123",
                omlx_api_key="tok",
            )
            self.assertIsInstance(rr_env, OllamaCrossEncoderReranker)
            self.assertEqual(rr_env.host, "http://localhost:11434")

            # Explicit provider overrides RERANKER_PROVIDER env
            rr_explicit = create_reranker(
                provider="OMLX",
                omlx_host="http://127.0.0.1:8199",
            )
            self.assertIsInstance(rr_explicit, OMLXCrossEncoderReranker)
            self.assertEqual(rr_explicit.base_url, "http://127.0.0.1:8199/v1")

        # CPU ONNX aliases
        for alias in ("onnx", "ONNX", "cpu", "FlashRank"):
            rr_cpu = create_reranker(provider=alias)
            self.assertIsInstance(rr_cpu, OnnxCpuCrossEncoderReranker)

        with self.assertRaises(ValueError):
            create_reranker(provider="unknown-backend")

    def test_hybrid_retriever_omlx_preserves_class_demotion_hop_decay_and_fallback(self):
        src_low = _make_chunk("src_low", "src/auth.py", "verify_jwt")
        src_high = _make_chunk("src_high", "src/misc.py", "helper")
        test_chunk = _make_chunk("test_1", "tests/test_auth.py", "test_verify_jwt")
        fixture_chunk = _make_chunk("fix_1", "fixtures/auth_fixture.json", "auth_fixture")
        noise_chunk = _make_chunk("noise_1", "__mocks__/auth_mock.ts", "mockAuth")
        example_chunk = _make_chunk("ex_1", "auth_test.go", "ExampleVerifyJWT")
        exp_chunk = _make_chunk("exp_1", "src/remote.py", "remote_verify", repo_id="repo-dep")

        expanded = {
            "repo-dep": ExpandedRepo(
                repo_id="repo-dep", direction=RelationDirection.UPSTREAM, hops=1
            )
        }
        dense = [src_high, exp_chunk, test_chunk, fixture_chunk, noise_chunk, example_chunk, src_low]
        sparse = [src_high]

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RERANKER_PROVIDER", None)
            retriever = _mock_retriever(
                dense,
                sparse,
                embedding_provider="omlx",
                omlx_host="http://127.0.0.1:8000",
                omlx_api_key="key-1",
            )

            seen_calls = []

            def fake_omlx_urlopen(req, timeout=None):
                seen_calls.append(req.full_url)
                body = json.loads(req.data.decode("utf-8"))
                self.assertEqual(req.headers.get("Authorization"), "Bearer key-1")
                score_by_id = {
                    "src_high": 0.20,
                    "src_low": 0.90,
                    "test_1": 0.90,
                    "fix_1": 0.90,
                    "noise_1": 0.90,
                    "ex_1": 0.88,
                    "exp_1": 0.90,
                }
                results = []
                for idx, doc in enumerate(body["documents"]):
                    cid = next(k for k in score_by_id if k in doc or (
                        k == "src_high" and "helper" in doc
                    ) or (
                        k == "src_low" and "verify_jwt" in doc and "src/auth.py" in doc
                    ) or (
                        k == "test_1" and "test_verify_jwt" in doc
                    ) or (
                        k == "fix_1" and "auth_fixture" in doc
                    ) or (
                        k == "noise_1" and "mockAuth" in doc
                    ) or (
                        k == "ex_1" and "ExampleVerifyJWT" in doc
                    ) or (
                        k == "exp_1" and "remote_verify" in doc
                    ))
                    results.append({"index": idx, "relevance_score": score_by_id[cid]})
                return _FakeHTTPResponse({"results": results})

            with patch("urllib.request.urlopen", side_effect=fake_omlx_urlopen):
                results = retriever.search(
                    "how does jwt verification work",
                    expanded_repos=expanded,
                    top_k=7,
                    rerank=True,
                )

            self.assertEqual(seen_calls, ["http://127.0.0.1:8000/v1/rerank"])
            self.assertEqual(
                [r.chunk.chunk_id for r in results],
                ["src_low", "ex_1", "exp_1", "test_1", "fix_1", "noise_1", "src_high"],
            )
            by_id = {r.chunk.chunk_id: r.score for r in results}
            self.assertAlmostEqual(by_id["src_low"], 0.90, places=6)
            self.assertAlmostEqual(by_id["ex_1"], 0.88, places=6)
            self.assertAlmostEqual(by_id["exp_1"], round(0.90 * 0.85, 6), places=6)
            self.assertAlmostEqual(by_id["test_1"], round(0.90 * 0.65, 6), places=6)
            self.assertAlmostEqual(by_id["fix_1"], round(0.90 * 0.50, 6), places=6)
            self.assertAlmostEqual(by_id["noise_1"], round(0.90 * 0.40, 6), places=6)

            # Fallback parity when oMLX endpoint errors
            baseline = retriever.search(
                "how does jwt verification work",
                expanded_repos=expanded,
                top_k=7,
                rerank=False,
            )
            with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
                fallback = retriever.search(
                    "how does jwt verification work",
                    expanded_repos=expanded,
                    top_k=7,
                    rerank=True,
                )
            self.assertEqual(
                [(r.chunk.chunk_id, r.score) for r in fallback],
                [(r.chunk.chunk_id, r.score) for r in baseline],
            )

    def test_hybrid_retriever_onnx_mocked_and_missing_fallback(self):
        src_high = _make_chunk("src_high", "src/misc.py", "helper")
        src_low = _make_chunk("src_low", "src/auth.py", "verify_jwt")
        test_chunk = _make_chunk("test_1", "tests/test_auth.py", "test_verify_jwt")

        retriever = _mock_retriever(
            [src_high, test_chunk, src_low],
            [src_high],
            reranker_provider="onnx",
        )
        baseline = retriever.search("verify jwt", top_k=3, rerank=False)

        # Missing flashrank -> exact Stage-2 RRF fallback without ImportError
        with patch.dict(sys.modules, {"flashrank": None}):
            missing_res = retriever.search("verify jwt", top_k=3, rerank=True)
        self.assertEqual(
            [(r.chunk.chunk_id, r.score) for r in missing_res],
            [(r.chunk.chunk_id, r.score) for r in baseline],
        )

        # Mocked flashrank -> reorders candidates while applying test penalty post-rerank
        def fake_rerank(req):
            out = []
            for p in req.passages:
                score = 0.92 if "src/auth.py" in p["text"] else (0.92 if "tests/test_auth.py" in p["text"] else 0.15)
                out.append({"id": p["id"], "score": score})
            return out

        with patch.dict(sys.modules, {"flashrank": _make_fake_flashrank_module(rerank_fn=fake_rerank)}):
            reranked = retriever.search("verify jwt", top_k=3, rerank=True)

        self.assertEqual([r.chunk.chunk_id for r in reranked], ["src_low", "test_1", "src_high"])
        self.assertAlmostEqual(reranked[0].score, 0.92, places=6)
        self.assertAlmostEqual(reranked[1].score, round(0.92 * 0.65, 6), places=6)
        self.assertAlmostEqual(reranked[2].score, 0.15, places=6)

        # rerank=False overrides RERANKER_ENABLED=true without hitting ONNX or HTTP
        with patch.dict(os.environ, {"RERANKER_ENABLED": "true"}, clear=False):
            with patch.dict(sys.modules):
                sys.modules.pop("flashrank", None)
                retriever_fresh = _mock_retriever(
                    [src_high, test_chunk, src_low],
                    [src_high],
                    reranker_provider="onnx",
                )
                with patch("urllib.request.urlopen") as mock_http:
                    res_off = retriever_fresh.search("verify jwt", top_k=3, rerank=False)
                self.assertEqual(
                    [(r.chunk.chunk_id, r.score) for r in res_off],
                    [(r.chunk.chunk_id, r.score) for r in baseline],
                )
                mock_http.assert_not_called()
                self.assertNotIn("flashrank", sys.modules)

    def test_hybrid_retriever_omlx_caps_30_backfills_and_isolates_ollama_override(self):
        chunks = [_make_chunk(f"c_{i}", f"src/m_{i}.py", f"fn_{i}") for i in range(40)]
        retriever = _mock_retriever(chunks, [], reranker_provider="omlx")

        def fake_rerank_30(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(len(body["documents"]), 30)
            self.assertEqual(body["top_n"], 30)
            return _FakeHTTPResponse(
                {
                    "results": [
                        {"index": idx, "relevance_score": 0.5 + idx * 0.001}
                        for idx in range(len(body["documents"]))
                    ]
                }
            )

        with patch("urllib.request.urlopen", side_effect=fake_rerank_30) as mock_http:
            res = retriever.search("module", top_k=35, rerank=True)
        self.assertEqual(mock_http.call_count, 1)
        self.assertEqual(len(res), 35)

        # reranker_provider="ollama" with embedding_provider="omlx" must target Ollama host
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OLLAMA_HOST", None)
            ret_ollama = _mock_retriever(
                chunks[:2],
                [],
                reranker_provider="ollama",
                embedding_provider="omlx",
                omlx_host="http://127.0.0.1:9999",
            )
            seen_urls = []

            def fake_ollama(req, timeout=None):
                seen_urls.append(req.full_url)
                return _FakeHTTPResponse({"response": "0.8"})

            with patch("urllib.request.urlopen", side_effect=fake_ollama):
                ret_ollama.search("module", top_k=2, rerank=True)
            self.assertEqual(
                seen_urls,
                ["http://localhost:11434/api/generate", "http://localhost:11434/api/generate"],
            )

    def test_hybrid_retriever_doc_penalty_and_doc_intent_lift(self):
        src_chunk = _make_chunk("src_1", "src/auth.py", "verify_token")
        doc_chunk = _make_chunk("doc_1", "docs/api-collection.json", "")
        readme_chunk = _make_chunk("doc_2", "README.md", "Authentication")

        retriever = _mock_retriever(
            [doc_chunk, readme_chunk, src_chunk],
            [doc_chunk, src_chunk],
            reranker_provider="omlx",
        )

        # Code query: equal Stage-3 reranker scores -> source beats docs via doc_penalty (0.75)
        def equal_rerank(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            return _FakeHTTPResponse(
                {
                    "results": [
                        {"index": idx, "relevance_score": 0.80}
                        for idx in range(len(body["documents"]))
                    ]
                }
            )

        with patch("urllib.request.urlopen", side_effect=equal_rerank):
            code_res = retriever.search("verify authentication token", top_k=3, rerank=True)
        code_scores = {r.chunk.chunk_id: r.score for r in code_res}
        self.assertEqual(code_res[0].chunk.chunk_id, "src_1")
        self.assertAlmostEqual(code_scores["src_1"], 0.80, places=5)
        self.assertAlmostEqual(code_scores["doc_1"], 0.60, places=5)
        self.assertAlmostEqual(code_scores["doc_2"], 0.60, places=5)

        # Explicit doc-intent query: doc_penalty lifts to 1.0
        with patch("urllib.request.urlopen", side_effect=equal_rerank):
            doc_res = retriever.search("authentication documentation guide", top_k=3, rerank=True)
        doc_scores = {r.chunk.chunk_id: r.score for r in doc_res}
        self.assertAlmostEqual(doc_scores["src_1"], 0.80, places=5)
        self.assertAlmostEqual(doc_scores["doc_1"], 0.80, places=5)
        self.assertAlmostEqual(doc_scores["doc_2"], 0.80, places=5)


if __name__ == "__main__":
    unittest.main()
