"""
Comprehensive unit and integration tests for P3:
- Stage-3 local cross-encoder reranker (BaseReranker, OllamaCrossEncoderReranker)
- HybridRetriever reranking, post-rerank demotion/hop-decay preservation, and fallback
- MCP stdio/HTTP and REST surface parity for `rerank` and `co_changed_files`
- Git-evolutionary co-change graph, cross-repo ticket coupling, recency tie-breaker
- Pure-stdlib automated git commit benchmark harness (`scripts/benchmark_from_git.py`)
"""

import contextlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

try:
    from tests.http_fixture import attach_http_context
except ImportError:
    from http_fixture import attach_http_context
from scripts.benchmark_from_git import (
    compute_mrr,
    compute_ndcg,
    compute_percentile,
    compute_recall,
    main as benchmark_main,
    run_benchmark,
    sample_commit_queries,
)
from src.indexer.graph_store import GraphStore
from src.mcp.server import MCPServer
from src.models.schema import (
    ChunkType,
    CodeChunk,
    ExpandedRepo,
    RelationDirection,
    SearchResult,
)
from src.retriever import (
    BaseReranker,
    DEFAULT_OLLAMA_RERANKER_MODEL,
    DEFAULT_RERANKER_MAX_CANDIDATES,
    DEFAULT_RERANKER_TIMEOUT,
    HybridRetriever,
    OllamaCrossEncoderReranker,
    is_reranker_enabled_from_env,
)
from src.server.api import make_request_handler
from src.service import MultiRepoRAGService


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


def _mock_retriever(dense_results, sparse_results, graph_store=None, **kwargs):
    vec_store = MagicMock()
    lex_store = MagicMock()
    g_store = graph_store if graph_store is not None else MagicMock()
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
    if graph_store is None:
        g_store.get_symbol_centrality.return_value = 0.0
        g_store.get_callers.return_value = []
        g_store.get_callees.return_value = []
    kwargs.setdefault("dense_weight", 1.0)
    kwargs.setdefault("sparse_weight", 1.0)
    return HybridRetriever(vec_store, lex_store, g_store, **kwargs)


class _FakeHTTPResponse:
    def __init__(self, payload: dict, status: int = 200):
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status
        self.headers = {}

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


def _git(cwd: Path, args, env_extra=None):
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test Bot",
            "GIT_AUTHOR_EMAIL": "bot@example.com",
            "GIT_COMMITTER_NAME": "Test Bot",
            "GIT_COMMITTER_EMAIL": "bot@example.com",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    if env_extra:
        env.update(env_extra)
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, ["init", "-b", "main"])


def _commit_files(
    repo_dir: Path, files: dict, message: str, timestamp: int
) -> str:
    for rel, content in files.items():
        full = repo_dir / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    _git(repo_dir, ["add", "-A"])
    ts_str = f"{int(timestamp)} +0000"
    _git(
        repo_dir,
        ["commit", "-m", message],
        env_extra={"GIT_AUTHOR_DATE": ts_str, "GIT_COMMITTER_DATE": ts_str},
    )
    return _git(repo_dir, ["rev-parse", "HEAD"])


def _invoke_handler(handler_cls, method: str, path: str, data=None):
    handler = handler_cls.__new__(handler_cls)
    handler.path = path
    handler.command = method
    handler.headers = {}
    if data is not None:
        raw = json.dumps(data).encode("utf-8")
        handler.headers["Content-Length"] = str(len(raw))
        handler.rfile = io.BytesIO(raw)
    else:
        handler.rfile = io.BytesIO(b"")
    handler.wfile = io.BytesIO()
    handler.response_code = 200
    handler.sent_headers = {}

    def fake_send_response(code, message=None):
        handler.response_code = code

    def fake_send_header(k, v):
        handler.sent_headers[k] = v

    handler.send_response = fake_send_response
    handler.send_header = fake_send_header
    handler.end_headers = lambda: None
    attach_http_context(handler)

    if method == "GET":
        handler.do_GET()
    elif method == "POST":
        handler.do_POST()
    elif method == "DELETE":
        handler.do_DELETE()
    elif method == "PUT":
        handler.do_PUT()

    raw_out = handler.wfile.getvalue().decode("utf-8")
    body = json.loads(raw_out) if raw_out else {}
    return handler.response_code, body, raw_out


class _StaticScoreReranker(BaseReranker):
    def __init__(self, scores_by_id: dict, max_candidates: int = 30):
        self.scores_by_id = dict(scores_by_id)
        self.max_candidates = max_candidates
        self.calls = []

    def rerank(self, query, candidates, top_k):
        self.calls.append((query, [(c.chunk_id, s) for c, s in candidates], top_k))
        scored = [
            (chunk, self.scores_by_id.get(chunk.chunk_id, score))
            for chunk, score in candidates
        ]
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:top_k]


class TestOllamaCrossEncoderReranker(unittest.TestCase):
    def test_env_toggle_and_defaults(self):
        for val in ("", "0", "false", "False", "no", "off", "random"):
            with patch.dict(os.environ, {"RERANKER_ENABLED": val}, clear=False):
                self.assertFalse(is_reranker_enabled_from_env())

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RERANKER_ENABLED", None)
            self.assertFalse(is_reranker_enabled_from_env())

        for val in ("1", "true", "TRUE", "yes", "Yes", "on", " ON "):
            with patch.dict(os.environ, {"RERANKER_ENABLED": val}, clear=False):
                self.assertTrue(is_reranker_enabled_from_env())

        with patch.dict(
            os.environ,
            {
                "OLLAMA_RERANKER_MODEL": "custom/reranker:q4",
                "OLLAMA_HOST": "http://127.0.0.1:22434/",
            },
            clear=False,
        ):
            custom_rr = OllamaCrossEncoderReranker()
            self.assertEqual(custom_rr.model, "custom/reranker:q4")
            self.assertEqual(custom_rr.host, "http://127.0.0.1:22434")

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OLLAMA_RERANKER_MODEL", None)
            os.environ.pop("OLLAMA_HOST", None)
            reranker = OllamaCrossEncoderReranker(timeout=99.0, max_candidates=99)
            self.assertEqual(reranker.model, DEFAULT_OLLAMA_RERANKER_MODEL)
            self.assertEqual(reranker.host, "http://localhost:11434")
            self.assertEqual(reranker.timeout, DEFAULT_RERANKER_TIMEOUT)
            self.assertEqual(reranker.max_candidates, DEFAULT_RERANKER_MAX_CANDIDATES)

    def test_logprobs_and_text_score_parsing(self):
        reranker = OllamaCrossEncoderReranker(host="http://ollama.local:11434")
        c1 = _make_chunk("c1", "src/a.py", "fn_a")
        c2 = _make_chunk("c2", "src/b.py", "fn_b")
        c3 = _make_chunk("c3", "src/c.py", "fn_c")
        c4 = _make_chunk("c4", "src/d.py", "fn_d")

        responses = [
            # c1: logprobs strongly preferring "no"
            {
                "response": "no",
                "logprobs": [
                    {
                        "token": "no",
                        "logprob": -0.05,
                        "top_logprobs": [
                            {"token": "no", "logprob": -0.05},
                            {"token": "yes", "logprob": -3.0},
                        ],
                    }
                ],
            },
            # c2: logprobs strongly preferring "yes" (dict format)
            {
                "response": "yes",
                "logprobs": [{"top_logprobs": {" yes": -0.02, "no": -4.0}}],
            },
            # c3: numeric float string response
            {"response": "0.72"},
            # c4: plain "yes" text fallback without logprobs
            {"response": "Yes"},
        ]
        idx = [0]

        def fake_urlopen(req, timeout=None):
            self.assertEqual(req.full_url, "http://ollama.local:11434/api/generate")
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["model"], DEFAULT_OLLAMA_RERANKER_MODEL)
            self.assertFalse(body["stream"])
            self.assertTrue(body["logprobs"])
            resp = _FakeHTTPResponse(responses[idx[0]])
            idx[0] += 1
            return resp

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            ranked = reranker.rerank(
                "find handler",
                [(c1, 0.03), (c2, 0.025), (c3, 0.02), (c4, 0.01)],
                top_k=4,
            )

        self.assertEqual([c.chunk_id for c, _ in ranked], ["c2", "c4", "c3", "c1"])
        self.assertGreater(ranked[0][1], 0.95)
        self.assertAlmostEqual(ranked[2][1], 0.72, places=6)
        self.assertLess(ranked[3][1], 0.1)

    def test_candidate_cap_limits_http_requests_to_30(self):
        reranker = OllamaCrossEncoderReranker()
        chunks = [(_make_chunk(f"c_{i}", f"src/m_{i}.py", f"fn_{i}"), 0.03 - i * 1e-4) for i in range(40)]
        call_count = [0]

        def fake_urlopen(req, timeout=None):
            call_count[0] += 1
            return _FakeHTTPResponse({"response": "0.5"})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            ranked = reranker.rerank("query", chunks, top_k=40)

        self.assertEqual(call_count[0], 30)
        self.assertEqual(len(ranked), 30)

    def test_network_timeout_and_malformed_fallbacks_preserve_rrf_order(self):
        c1 = _make_chunk("c1", "src/a.py", "fn_a")
        c2 = _make_chunk("c2", "src/b.py", "fn_b")
        cands = [(c1, 0.031), (c2, 0.019)]

        # 1. Connection refused (URLError)
        reranker = OllamaCrossEncoderReranker()
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            self.assertEqual(reranker.rerank("q", cands, top_k=2), cands)

        # 2. HTTP 500
        with patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.HTTPError("http://x", 500, "err", {}, None),
        ):
            self.assertEqual(reranker.rerank("q", cands, top_k=2), cands)

        # 3. Cumulative timeout budget exceeded
        short_reranker = OllamaCrossEncoderReranker(timeout=0.03)

        def slow_urlopen(req, timeout=None):
            time.sleep(0.06)
            return _FakeHTTPResponse({"response": "yes"})

        with patch("urllib.request.urlopen", side_effect=slow_urlopen):
            self.assertEqual(short_reranker.rerank("q", cands, top_k=2), cands)

        # 4. Malformed response text
        with patch(
            "urllib.request.urlopen",
            return_value=_FakeHTTPResponse({"response": "maybe???"}),
        ):
            self.assertEqual(reranker.rerank("q", cands, top_k=2), cands)


class TestHybridRetrieverReranking(unittest.TestCase):
    def test_disabled_by_default_never_calls_reranker_or_ollama(self):
        c1 = _make_chunk("src_1", "src/catalog.py", "create_catalog")
        c2 = _make_chunk("test_1", "tests/test_catalog.py", "test_create_catalog")
        reranker = _StaticScoreReranker({"test_1": 0.99, "src_1": 0.10})
        retriever = _mock_retriever([c1], [c2], reranker=reranker)

        with patch.dict(os.environ, {"RERANKER_ENABLED": "false"}, clear=False):
            with patch("urllib.request.urlopen") as mock_http:
                results = retriever.search("create catalog", top_k=8)

        self.assertEqual(reranker.calls, [])
        mock_http.assert_not_called()
        self.assertEqual([r.chunk.chunk_id for r in results], ["src_1", "test_1"])
        self.assertAlmostEqual(results[1].score, round(results[0].score * 0.65, 6), places=5)

    def test_rerank_reorders_and_preserves_class_demotion_example_test_lookup_and_hop_decay(self):
        src_low = _make_chunk("src_low", "src/auth.py", "verify_jwt")
        src_high = _make_chunk("src_high", "src/misc.py", "helper")
        test_chunk = _make_chunk("test_1", "tests/test_auth.py", "test_verify_jwt")
        fixture_chunk = _make_chunk("fix_1", "fixtures/auth_fixture.json", "auth_fixture")
        noise_chunk = _make_chunk("noise_1", "__mocks__/auth_mock.ts", "mockAuth")
        example_chunk = _make_chunk("ex_1", "auth_test.go", "ExampleVerifyJWT")
        exp_chunk = _make_chunk("exp_1", "src/remote.py", "remote_verify", repo_id="repo-dep")

        reranker = _StaticScoreReranker(
            {
                "src_high": 0.20,
                "src_low": 0.90,
                "test_1": 0.90,     # equal raw score -> demoted by 0.65 -> 0.585
                "fix_1": 0.90,      # fixture -> demoted by 0.50 -> 0.45
                "noise_1": 0.90,    # noise -> demoted by 0.40 -> 0.36
                "ex_1": 0.88,       # Example* exempt -> keeps 1.0 -> 0.88
                "exp_1": 0.90,      # 1-hop expanded -> 0.90 * 0.85 = 0.765
            }
        )
        retriever = _mock_retriever(
            [src_high, exp_chunk, test_chunk, fixture_chunk, noise_chunk, example_chunk, src_low],
            [src_high],
            reranker=reranker,
        )
        expanded = {
            "repo-dep": ExpandedRepo(
                repo_id="repo-dep", direction=RelationDirection.UPSTREAM, hops=1
            )
        }

        results = retriever.search(
            "how does jwt verification work", expanded_repos=expanded, top_k=7, rerank=True
        )
        self.assertEqual(len(reranker.calls), 1)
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

        # TEST_LOOKUP intent removes test penalty after reranking as well
        test_lookup_results = retriever.search(
            "unit test for verify_jwt", top_k=5, rerank=True
        )
        tl_by_id = {r.chunk.chunk_id: r.score for r in test_lookup_results}
        self.assertAlmostEqual(tl_by_id["test_1"], 0.90, places=6)

    def test_rerank_false_overrides_env_enabled(self):
        c1 = _make_chunk("c1", "src/a.py", "alpha")
        c2 = _make_chunk("c2", "src/b.py", "beta")
        reranker = _StaticScoreReranker({"c1": 0.1, "c2": 0.99})
        retriever = _mock_retriever([c1, c2], [c1], reranker=reranker)

        with patch.dict(os.environ, {"RERANKER_ENABLED": "true"}, clear=False):
            res_enabled = retriever.search("alpha", top_k=2)
            self.assertEqual(res_enabled[0].chunk.chunk_id, "c2")

            res_disabled = retriever.search("alpha", top_k=2, rerank=False)
            self.assertEqual(res_disabled[0].chunk.chunk_id, "c1")
            self.assertEqual(len(reranker.calls), 1)

    def test_reranker_failure_does_not_double_penalize(self):
        src = _make_chunk("src_1", "src/a.py", "alpha")
        test = _make_chunk("test_1", "tests/test_a.py", "test_alpha")
        exp = _make_chunk("exp_1", "src/b.py", "beta", repo_id="repo-b")
        expanded = {
            "repo-b": ExpandedRepo(
                repo_id="repo-b", direction=RelationDirection.UPSTREAM, hops=1
            )
        }

        baseline_retriever = _mock_retriever([src, test, exp], [test, exp])
        baseline = baseline_retriever.search("alpha", expanded_repos=expanded, top_k=3)

        # 1. Reranker raises exception
        class _RaisingReranker(BaseReranker):
            def rerank(self, query, candidates, top_k):
                raise RuntimeError("boom")

        r1 = _mock_retriever([src, test, exp], [test, exp], reranker=_RaisingReranker())
        fb1 = r1.search("alpha", expanded_repos=expanded, top_k=3, rerank=True)
        self.assertEqual(
            [(r.chunk.chunk_id, r.score) for r in fb1],
            [(r.chunk.chunk_id, r.score) for r in baseline],
        )

        # 2. OllamaCrossEncoderReranker internal HTTP failure fallback
        ollama_reranker = OllamaCrossEncoderReranker()
        r2 = _mock_retriever([src, test, exp], [test, exp], reranker=ollama_reranker)
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            fb2 = r2.search("alpha", expanded_repos=expanded, top_k=3, rerank=True)
        self.assertEqual(
            [(r.chunk.chunk_id, r.score) for r in fb2],
            [(r.chunk.chunk_id, r.score) for r in baseline],
        )

    def test_candidate_cap_30_and_backfill_when_top_k_exceeds_30(self):
        chunks = [_make_chunk(f"c_{i}", f"src/m_{i}.py", f"fn_{i}") for i in range(40)]
        reranker = _StaticScoreReranker({f"c_{i}": 0.5 + i * 0.001 for i in range(40)})
        retriever = _mock_retriever(chunks, [], reranker=reranker)
        results = retriever.search("module", top_k=35, rerank=True)
        self.assertEqual(len(reranker.calls[0][1]), 30)
        self.assertEqual(len(results), 35)


class TestRerankSurfaceParity(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="p3_surface_"))
        self.repo_dir = self.temp_dir / "repo-a"
        self.repo_dir.mkdir()
        (self.repo_dir / "alpha.py").write_text(
            "def alpha_handler():\n    return 'alpha'\n", encoding="utf-8"
        )
        (self.repo_dir / "beta.py").write_text(
            "def beta_handler():\n    return 'beta'\n", encoding="utf-8"
        )
        self.service = MultiRepoRAGService(
            data_dir=str(self.temp_dir / "data"),
            embedding_provider="subword",
            allow_multi_instance=True,
        )
        self.service.add_repository("repo-a", "Repo A", "local", str(self.repo_dir), auto_sync=True)

    def tearDown(self):
        self.service.shutdown()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_service_search_preserves_4arg_stub_compatibility_when_rerank_omitted(self):
        calls = []

        def stub_search(query, repo_ids=None, expanded_repos=None, top_k=8):
            calls.append((query, repo_ids, expanded_repos, top_k))
            return []

        self.service.retriever.search = stub_search
        self.assertEqual(self.service.search("alpha", repo_ids=["repo-a"], top_k=4), [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "alpha")

    def test_mcp_stdio_http_and_rest_forward_rerank_identically(self):
        # Capture all kwargs sent to retriever.search while reversing order when rerank=True
        orig_search = self.service.retriever.search
        seen_rerank_args = []

        class _ReversingReranker(BaseReranker):
            def rerank(self, query, candidates, top_k):
                # Give highest score to the lowest-ranked candidate so order flips visibly
                n = len(candidates)
                return [
                    (chunk, 0.5 + (idx + 1) * 0.1)
                    for idx, (chunk, _s) in enumerate(candidates)
                ][::-1][:top_k]

        self.service.retriever.reranker = _ReversingReranker()

        def spy_search(*args, **kwargs):
            seen_rerank_args.append(kwargs.get("rerank", "<OMITTED>"))
            return orig_search(*args, **kwargs)

        self.service.retriever.search = spy_search

        mcp = MCPServer(service=self.service)
        handler_cls = make_request_handler(self.service, self.temp_dir / "web")

        # 1. tools/list advertises optional boolean rerank identically on stdio & HTTP
        tools_req = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        stdio_tools = mcp.handle_request(tools_req)
        status, http_tools, _ = _invoke_handler(handler_cls, "POST", "/mcp", tools_req)
        self.assertEqual(status, 200)
        self.assertEqual(stdio_tools, http_tools)
        search_tool = next(
            t for t in stdio_tools["result"]["tools"] if t["name"] == "search_codebases"
        )
        self.assertEqual(
            search_tool["inputSchema"]["properties"]["rerank"]["type"], "boolean"
        )

        # 2. Omitted rerank -> not forwarded to retriever
        req_default = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "search_codebases", "arguments": {"query": "handler", "repos": ["repo-a"]}},
        }
        stdio_def = mcp.handle_request(req_default)
        status_def, http_def, _ = _invoke_handler(handler_cls, "POST", "/mcp", req_default)
        self.assertEqual(status_def, 200)
        self.assertEqual(stdio_def, http_def)
        self.assertEqual(seen_rerank_args[-2:], ["<OMITTED>", "<OMITTED>"])

        # 3. Explicit rerank=True -> forwarded and matches across stdio, HTTP /mcp, and REST
        req_true = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "search_codebases",
                "arguments": {"query": "handler", "repos": ["repo-a"], "rerank": True},
            },
        }
        stdio_true = mcp.handle_request(req_true)
        status_true, http_true, _ = _invoke_handler(handler_cls, "POST", "/mcp", req_true)
        self.assertEqual(status_true, 200)
        self.assertEqual(stdio_true, http_true)
        self.assertEqual(seen_rerank_args[-2:], [True, True])

        rest_status, rest_body, _ = _invoke_handler(
            handler_cls,
            "POST",
            "/api/v1/search",
            {"query": "handler", "repo_ids": ["repo-a"], "rerank": True},
        )
        self.assertEqual(rest_status, 200)
        self.assertEqual(seen_rerank_args[-1], True)
        mcp_parsed = json.loads(stdio_true["result"]["content"][0]["text"])
        self.assertEqual(
            [r["chunk"]["chunk_id"] for r in rest_body["results"]],
            [r["chunk"]["chunk_id"] for r in mcp_parsed["results"]],
        )

        # 4. Explicit rerank=False forwarded cleanly
        rest_status_f, _, _ = _invoke_handler(
            handler_cls,
            "POST",
            "/api/v1/search",
            {"query": "handler", "repo_ids": ["repo-a"], "rerank": False},
        )
        self.assertEqual(rest_status_f, 200)
        self.assertEqual(seen_rerank_args[-1], False)


class TestCoChangeGraphStore(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="p3_graph_"))
        self.store = GraphStore(data_dir=str(self.temp_dir))

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_idempotent_tables_intra_cross_repo_recency_and_cleanup(self):
        # Idempotent re-initialization
        store2 = GraphStore(data_dir=str(self.temp_dir))
        with contextlib.closing(sqlite3.connect(str(store2.db_path))) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        self.assertTrue(
            {
                "co_change_edges",
                "file_activity",
                "commit_tickets",
                "cross_repo_co_change",
            }.issubset(tables)
        )

        self.assertFalse(self.store.has_file_activity("api-svc"))
        self.assertIsNone(self.store.get_file_recency("api-svc", "src/orders.py"))

        now_ts = 1_700_000_000
        self.store.update_co_changes(
            repo_id="api-svc",
            co_change_edges=[
                # Intentionally unsorted pair to verify canonical file_a < file_b
                {
                    "file_a": "src/orders.py",
                    "file_b": "src/cart.py",
                    "co_change_count": 4,
                    "coupling_strength": 0.8,
                    "last_co_changed_at": now_ts - 100,
                }
            ],
            file_activity=[
                {"file_path": "src/orders.py", "commit_count": 5, "last_commit_ts": now_ts},
                {
                    "file_path": "src/cart.py",
                    "commit_count": 4,
                    "last_commit_ts": now_ts - 90 * 86400,
                },
            ],
            commit_tickets=[
                {"ticket_id": "ENG-42", "file_path": "src/orders.py", "commit_ts": now_ts},
                {"ticket_id": "ENG-99", "file_path": "src/orders.py", "commit_ts": now_ts},
            ],
        )
        self.assertTrue(self.store.has_file_activity("api-svc"))

        # Second repo synced separately sharing ENG-42 + a sweep ticket exceeding 25 files
        sweep_tickets = [
            {"ticket_id": "SWEEP-1", "file_path": f"gen/f_{i}.ts", "commit_ts": now_ts}
            for i in range(26)
        ]
        self.store.update_co_changes(
            repo_id="web-ui",
            co_change_edges=[],
            file_activity=[
                {"file_path": "src/OrderForm.tsx", "commit_count": 2, "last_commit_ts": now_ts}
            ],
            commit_tickets=[
                {"ticket_id": "ENG-42", "file_path": "src/OrderForm.tsx", "commit_ts": now_ts},
                *sweep_tickets,
            ],
        )
        # Also attach SWEEP-1 to api-svc to prove >25 files in web-ui skips SWEEP-1
        self.store.update_co_changes(
            repo_id="api-svc",
            co_change_edges=[
                {
                    "file_a": "src/orders.py",
                    "file_b": "src/cart.py",
                    "co_change_count": 4,
                    "coupling_strength": 0.8,
                    "last_co_changed_at": now_ts - 100,
                }
            ],
            file_activity=[
                {"file_path": "src/orders.py", "commit_count": 5, "last_commit_ts": now_ts},
                {
                    "file_path": "src/cart.py",
                    "commit_count": 4,
                    "last_commit_ts": now_ts - 90 * 86400,
                },
            ],
            commit_tickets=[
                {"ticket_id": "ENG-42", "file_path": "src/orders.py", "commit_ts": now_ts},
                {"ticket_id": "ENG-99", "file_path": "src/orders.py", "commit_ts": now_ts},
                {"ticket_id": "SWEEP-1", "file_path": "src/orders.py", "commit_ts": now_ts},
            ],
        )
        cross_count = self.store.recompute_cross_repo_ticket_coupling()
        self.assertEqual(cross_count, 1)

        # Lookup from api-svc sees both intra-repo cart.py and cross-repo web-ui OrderForm.tsx
        co_api = self.store.get_co_changed_files("api-svc", "src/orders.py", limit=5)
        self.assertEqual(len(co_api), 2)
        self.assertEqual(co_api[0]["file_path"], "src/cart.py")
        self.assertFalse(co_api[0]["cross_repo"])
        self.assertEqual(co_api[1]["repo_id"], "web-ui")
        self.assertEqual(co_api[1]["file_path"], "src/OrderForm.tsx")
        self.assertTrue(co_api[1]["cross_repo"])
        self.assertEqual(co_api[1]["shared_tickets"], ["ENG-42"])

        # Lookup from web-ui sees api-svc orders.py
        co_web = self.store.get_co_changed_files("web-ui", "src/OrderForm.tsx", limit=5)
        self.assertEqual(len(co_web), 1)
        self.assertEqual(co_web[0]["repo_id"], "api-svc")
        self.assertEqual(co_web[0]["file_path"], "src/orders.py")

        # 5-neighbor cap enforcement when >5 co-change partners exist
        self.store.update_co_changes(
            repo_id="many-repo",
            co_change_edges=[
                {
                    "file_a": "src/hub.py",
                    "file_b": f"src/spoke_{i}.py",
                    "co_change_count": i + 1,
                    "coupling_strength": round((i + 1) / 10.0, 6),
                    "last_co_changed_at": now_ts + i,
                }
                for i in range(8)
            ],
            file_activity=[{"file_path": "src/hub.py", "commit_count": 10, "last_commit_ts": now_ts}],
        )
        capped_neighbors = self.store.get_co_changed_files("many-repo", "src/hub.py", limit=5)
        self.assertEqual(len(capped_neighbors), 5)
        self.assertEqual(
            [c["file_path"] for c in capped_neighbors],
            [f"src/spoke_{i}.py" for i in (7, 6, 5, 4, 3)],
        )

        # Recency decay math (0 days -> 1.0, 90 days -> exp(-1))
        rec_now = self.store.get_file_recency("api-svc", "src/orders.py", now_ts=now_ts)
        rec_old = self.store.get_file_recency("api-svc", "src/cart.py", now_ts=now_ts)
        self.assertAlmostEqual(rec_now["recency_score"], 1.0, places=6)
        self.assertAlmostEqual(rec_old["recency_score"], round(math.exp(-1.0), 6), places=6)

        # delete_file_data cleans targeted file rows
        self.store.delete_file_data("api-svc", "src/cart.py")
        self.assertIsNone(self.store.get_file_recency("api-svc", "src/cart.py"))
        self.assertEqual(
            [c["file_path"] for c in self.store.get_co_changed_files("api-svc", "src/orders.py")],
            ["src/OrderForm.tsx"],
        )

        # delete_repo_data cleans all 4 tables referencing repo_id
        self.store.delete_repo_data("api-svc")
        self.assertFalse(self.store.has_file_activity("api-svc"))
        self.assertEqual(self.store.get_co_changed_files("web-ui", "src/OrderForm.tsx"), [])
        with contextlib.closing(sqlite3.connect(str(self.store.db_path))) as conn:
            for tbl, col in (
                ("co_change_edges", "repo_id"),
                ("file_activity", "repo_id"),
                ("commit_tickets", "repo_id"),
            ):
                cnt = conn.execute(
                    f"SELECT COUNT(*) FROM {tbl} WHERE {col} = ?", ("api-svc",)
                ).fetchone()[0]
                self.assertEqual(cnt, 0)
            xcnt = conn.execute(
                "SELECT COUNT(*) FROM cross_repo_co_change WHERE repo_a = ? OR repo_b = ?",
                ("api-svc", "api-svc"),
            ).fetchone()[0]
            self.assertEqual(xcnt, 0)


class TestGitCoChangeMiningAndSync(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="p3_git_mine_"))
        self.service = MultiRepoRAGService(
            data_dir=str(self.temp_dir / "data"),
            embedding_provider="subword",
            allow_multi_instance=True,
        )

    def tearDown(self):
        self.service.shutdown()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_mine_git_co_changes_skips_bulk_commits_extracts_tickets_and_never_uses_run_checked(self):
        repo_a = self.temp_dir / "api-svc"
        _init_git_repo(repo_a)
        base_ts = int(time.time()) - 3600

        # Two feature commits touching src/auth.py + src/session.py
        _commit_files(
            repo_a,
            {
                "src/auth.py": "def verify_session(tok):\n    return tok\n",
                "src/session.py": "def load_session(sid):\n    return sid\n",
            },
            "ENG-42: add session verification flow",
            base_ts - 600,
        )
        _commit_files(
            repo_a,
            {
                "src/auth.py": "def verify_session(tok):\n    return tok.strip()\n",
                "src/session.py": "def load_session(sid):\n    return str(sid)\n",
            },
            "ENG-42: harden token whitespace handling",
            base_ts - 300,
        )
        # Single-file commit touching only src/auth.py -> Jaccard = 2 / (3 + 2 - 2) = 2/3
        _commit_files(
            repo_a,
            {"src/auth.py": "def verify_session(tok):\n    return bool(tok.strip())\n"},
            "PLAT-7: tighten verify_session return type",
            base_ts - 200,
        )
        # Bulk formatting commit touching 26 files -> MUST be skipped
        bulk_files = {f"bulk/file_{i:02d}.py": f"VAL_{i} = {i}\n" for i in range(26)}
        _commit_files(repo_a, bulk_files, "chore: reformat 26 bulk files", base_ts - 100)

        self.service.repo_manager.register_repo("api-svc", "API", "local", str(repo_a))
        repo_obj = self.service.repo_manager.get_repo("api-svc")

        # Verify mine_git_co_changes never invokes checked run_checked helper
        with patch("src.ingestion.repo_manager.run_checked") as mock_checked:
            mined = self.service.repo_manager.mine_git_co_changes(repo_obj)
            mock_checked.assert_not_called()

        edges = mined["co_change_edges"]
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["file_a"], "src/auth.py")
        self.assertEqual(edges[0]["file_b"], "src/session.py")
        self.assertEqual(edges[0]["co_change_count"], 2)
        self.assertAlmostEqual(edges[0]["coupling_strength"], round(2 / 3, 6), places=6)

        # No bulk/file_* activity or edges
        act_paths = {a["file_path"] for a in mined["file_activity"]}
        self.assertEqual(act_paths, {"src/auth.py", "src/session.py"})
        tickets = {(t["ticket_id"], t["file_path"]) for t in mined["commit_tickets"]}
        self.assertIn(("ENG-42", "src/auth.py"), tickets)
        self.assertIn(("ENG-42", "src/session.py"), tickets)
        self.assertIn(("PLAT-7", "src/auth.py"), tickets)

        # Full sync persists intra-repo + cross-repo coupling with a second git repo
        self.service.sync_repository("api-svc")

        repo_b = self.temp_dir / "web-ui"
        _init_git_repo(repo_b)
        _commit_files(
            repo_b,
            {"src/OrderForm.tsx": "export function OrderForm() { return 'order'; }\n"},
            "ENG-42: wire OrderForm submission to auth session",
            base_ts - 50,
        )
        self.service.add_repository("web-ui", "Web UI", "local", str(repo_b), auto_sync=True)

        co_from_api = self.service.graph_store.get_co_changed_files("api-svc", "src/auth.py")
        self.assertTrue(any(c["file_path"] == "src/session.py" and not c["cross_repo"] for c in co_from_api))
        self.assertTrue(
            any(
                c["repo_id"] == "web-ui"
                and c["file_path"] == "src/OrderForm.tsx"
                and c["cross_repo"]
                and "ENG-42" in c.get("shared_tickets", [])
                for c in co_from_api
            )
        )

        # Deleting api-svc removes cross-repo links and activity cleanly
        self.service.delete_repository("api-svc")
        self.assertFalse(self.service.graph_store.has_file_activity("api-svc"))
        self.assertEqual(
            self.service.graph_store.get_co_changed_files("web-ui", "src/OrderForm.tsx"),
            [],
        )

    def test_non_git_and_broken_git_sync_succeed_without_co_change_rows(self):
        plain_dir = self.temp_dir / "plain-repo"
        plain_dir.mkdir()
        (plain_dir / "hello.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        self.service.add_repository("plain", "Plain", "local", str(plain_dir), auto_sync=True)
        self.assertFalse(self.service.graph_store.has_file_activity("plain"))

        # Broken/mock .git dir (not a valid repo) returns empty safely from mine_git_co_changes
        broken_dir = self.temp_dir / "broken-git"
        (broken_dir / ".git").mkdir(parents=True)
        (broken_dir / "mod.py").write_text("def mod():\n    return 1\n", encoding="utf-8")
        self.service.repo_manager.register_repo("broken", "Broken", "local", str(broken_dir))
        broken_repo = self.service.repo_manager.get_repo("broken")
        mined = self.service.repo_manager.mine_git_co_changes(broken_repo)
        self.assertEqual(
            mined, {"co_change_edges": [], "file_activity": [], "commit_tickets": []}
        )


class TestCoChangeEnrichmentAndRecency(unittest.TestCase):
    def test_search_result_to_dict_omits_empty_and_stub_co_changed_files(self):
        chunk = _make_chunk("c1", "src/a.py", "fn_a")
        empty_res = SearchResult(chunk=chunk, score=0.5)
        self.assertNotIn("co_changed_files", empty_res.to_dict())

        co_entry = {
            "repo_id": "repo-a",
            "file_path": "src/b.py",
            "co_change_count": 3,
            "coupling_strength": 0.75,
            "last_co_changed_at": 1700000000,
            "cross_repo": False,
        }
        pop_res = SearchResult(chunk=chunk, score=0.5, co_changed_files=[co_entry])
        self.assertEqual(pop_res.to_dict()["co_changed_files"], [co_entry])

        stub_res = SearchResult(
            chunk=chunk, score=0.5, already_seen_in_session=True, co_changed_files=[co_entry]
        )
        self.assertNotIn("co_changed_files", stub_res.to_dict())

    def test_recency_tie_breaker_capped_at_0_0005_and_mock_safe(self):
        recent_chunk = _make_chunk("c_recent", "src/recent.py", "fn_recent")
        stale_chunk = _make_chunk("c_stale", "src/stale.py", "fn_stale")

        # 1. MagicMock graph_store adds strictly 0.0 bonus and empty co_changed_files
        mock_ret = _mock_retriever([recent_chunk], [stale_chunk])
        mock_res = mock_ret.search("compute value", top_k=2)
        self.assertAlmostEqual(mock_res[0].score, mock_res[1].score, places=6)
        self.assertEqual(mock_res[0].co_changed_files, [])
        self.assertNotIn("co_changed_files", mock_res[0].to_dict())

        # 2. Real GraphStore with file_activity breaks exact RRF tie cleanly within <= 0.0005
        with tempfile.TemporaryDirectory(prefix="p3_recency_") as tmp:
            g_store = GraphStore(data_dir=tmp)
            now_ts = int(time.time())
            g_store.update_co_changes(
                repo_id="repo-a",
                co_change_edges=[
                    {
                        "file_a": "src/recent.py",
                        "file_b": "src/partner.py",
                        "co_change_count": 3,
                        "coupling_strength": 0.6,
                        "last_co_changed_at": now_ts,
                    }
                ],
                file_activity=[
                    {"file_path": "src/recent.py", "commit_count": 4, "last_commit_ts": now_ts},
                    {
                        "file_path": "src/stale.py",
                        "commit_count": 4,
                        "last_commit_ts": now_ts - 365 * 86400,
                    },
                ],
            )
            ret = _mock_retriever([stale_chunk], [recent_chunk], graph_store=g_store)
            res = ret.search("compute value", top_k=2)
            self.assertEqual(res[0].chunk.chunk_id, "c_recent")
            self.assertEqual(res[1].chunk.chunk_id, "c_stale")
            diff = res[0].score - res[1].score
            self.assertGreater(diff, 0.0)
            self.assertLessEqual(diff, 0.000501)
            self.assertEqual(len(res[0].co_changed_files), 1)
            self.assertIn("co_changed_files", res[0].to_dict())
            self.assertNotIn("co_changed_files", res[1].to_dict())

            # Recency must NEVER override a stronger rank difference (rank 1 vs rank 3)
            top_stale = _make_chunk("c_top_stale", "src/stale.py", "fn_stale")
            mid_chunk = _make_chunk("c_mid", "src/mid.py", "fn_mid")
            low_recent = _make_chunk("c_low_recent", "src/recent.py", "fn_recent")
            ret2 = _mock_retriever(
                [top_stale, mid_chunk, low_recent], [], graph_store=g_store
            )
            res2 = ret2.search("compute value", top_k=3)
            self.assertEqual(res2[0].chunk.chunk_id, "c_top_stale")

    def test_symbol_inspection_includes_co_changed_files_without_embedding_session(self):
        with tempfile.TemporaryDirectory(prefix="p3_sym_co_") as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "svc"
            _init_git_repo(repo_dir)
            ts = int(time.time()) - 120
            _commit_files(
                repo_dir,
                {
                    "src/orders.py": "def create_order(item):\n    return item\n",
                    "src/billing.py": "def charge_order(item):\n    return item\n",
                },
                "ENG-10: add order and billing coupling",
                ts,
            )

            svc = MultiRepoRAGService(
                data_dir=str(tmp_path / "data"),
                embedding_provider="subword",
                allow_multi_instance=True,
            )
            self.addCleanup(svc.shutdown)
            svc.add_repository("svc", "Svc", "local", str(repo_dir), auto_sync=True)

            mcp = MCPServer(service=svc)
            handler_cls = make_request_handler(svc, tmp_path / "web")

            for tool_name in ("get_symbol_definition", "get_call_hierarchy"):
                with patch.object(svc, "embedding_session") as sess:
                    resp = mcp.handle_request(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {
                                "name": tool_name,
                                "arguments": {"symbol_name": "create_order"},
                            },
                        }
                    )["result"]
                    sess.assert_not_called()
                data = json.loads(resp["content"][0]["text"])
                self.assertIn("co_changed_files", data)
                self.assertEqual(data["co_changed_files"][0]["file_path"], "src/billing.py")

            # REST GET /api/v1/symbols/<name> includes co_changed_files without embeddings
            with patch.object(svc, "embedding_session") as sess:
                status, rest_sym, _ = _invoke_handler(
                    handler_cls, "GET", "/api/v1/symbols/create_order"
                )
                sess.assert_not_called()
            self.assertEqual(status, 200)
            self.assertEqual(rest_sym["co_changed_files"][0]["file_path"], "src/billing.py")


class TestGitBenchmarkHarness(unittest.TestCase):
    def test_metric_helpers_exact_math(self):
        self.assertAlmostEqual(compute_mrr(["a.py", "b.py"], ["b.py"], 5), 0.5)
        self.assertAlmostEqual(compute_mrr(["a.py", "b.py"], ["b.py"], 1), 0.0)
        self.assertAlmostEqual(compute_mrr(["a.py"], ["a.py"], 1), 1.0)

        self.assertAlmostEqual(compute_recall(["a.py", "b.py"], ["a.py", "c.py"], 5), 0.5)
        self.assertAlmostEqual(compute_recall(["a.py", "a.py"], ["a.py", "b.py"], 5), 0.5)
        self.assertAlmostEqual(compute_recall(["a.py"], [], 5), 0.0)

        # Duplicate retrieved chunks from same file must not exceed 1.0
        self.assertAlmostEqual(compute_ndcg(["a.py", "a.py", "a.py"], ["a.py"], 8), 1.0)
        expected_ndcg = (1.0 / math.log2(3)) / (1.0 / math.log2(2))
        self.assertAlmostEqual(
            compute_ndcg(["x.py", "a.py"], ["a.py"], 8), expected_ndcg, places=6
        )

        self.assertAlmostEqual(compute_percentile([], 95.0), 0.0)
        self.assertAlmostEqual(compute_percentile([10.0], 95.0), 10.0)
        self.assertAlmostEqual(compute_percentile([10.0, 20.0, 30.0, 40.0], 50.0), 25.0)
        self.assertAlmostEqual(compute_percentile([10.0, 20.0, 30.0, 40.0], 95.0), 38.5)

    def test_sample_commit_queries_filters_merges_wip_sweeps_and_is_deterministic(self):
        with tempfile.TemporaryDirectory(prefix="p3_bench_sample_") as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            ts = int(time.time()) - 5000

            # 1. Trivial initial commit -> filtered
            _commit_files(repo, {"README.md": "# Repo\n"}, "Initial commit", ts)
            # 2. Valid descriptive commit with conventional + ticket prefix
            _commit_files(
                repo,
                {"src/payments.py": "def charge_card(amount):\n    return amount\n"},
                "feat(billing): ENG-12: charge customer credit card safely",
                ts + 10,
            )
            # 3. WIP commit -> filtered
            _commit_files(
                repo,
                {"src/payments.py": "def charge_card(amount):\n    return amount * 1\n"},
                "WIP: temporary debug prints in payment handler",
                ts + 20,
            )
            # 4. fixup! commit -> filtered
            _commit_files(
                repo,
                {"src/payments.py": "def charge_card(amount):\n    return amount * 2\n"},
                "fixup! charge customer credit card safely",
                ts + 30,
            )
            # 5. 16-file sweep commit -> filtered (> 15 files)
            sweep = {f"sweep/f_{i:02d}.py": f"X = {i}\n" for i in range(16)}
            _commit_files(repo, sweep, "refactor: update sixteen generated modules", ts + 40)
            # 6. Merge commit -> filtered
            _git(repo, ["checkout", "-b", "feature/ledger"])
            _commit_files(
                repo,
                {"src/ledger.py": "def record_ledger_entry(tx):\n    return tx\n"},
                "add immutable ledger entry persistence",
                ts + 50,
            )
            _git(repo, ["checkout", "main"])
            _commit_files(
                repo,
                {"src/audit.py": "def write_audit_event(evt):\n    return evt\n"},
                "add audit event log writer for compliance",
                ts + 60,
            )
            _git(
                repo,
                ["merge", "--no-ff", "feature/ledger", "-m", "Merge branch 'feature/ledger'"],
                env_extra={
                    "GIT_AUTHOR_DATE": f"{ts + 70} +0000",
                    "GIT_COMMITTER_DATE": f"{ts + 70} +0000",
                },
            )

            s1 = sample_commit_queries({"demo": repo}, max_samples=10, seed=42)
            s2 = sample_commit_queries({"demo": repo}, max_samples=10, seed=42)
            self.assertEqual(s1, s2)
            queries = {s["query"] for s in s1}
            self.assertEqual(
                queries,
                {
                    "charge customer credit card safely",
                    "add immutable ledger entry persistence",
                    "add audit event log writer for compliance",
                },
            )
            # Bounded sample cap + deterministic seed ordering
            capped_1 = sample_commit_queries({"demo": repo}, max_samples=2, seed=7)
            capped_2 = sample_commit_queries({"demo": repo}, max_samples=2, seed=7)
            self.assertEqual(len(capped_1), 2)
            self.assertEqual(capped_1, capped_2)

    def test_run_benchmark_and_cli_gates_and_output_file(self):
        with tempfile.TemporaryDirectory(prefix="p3_bench_cli_") as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "billing-repo"
            _init_git_repo(repo)
            ts = int(time.time()) - 1000
            _commit_files(
                repo,
                {
                    "src/invoice_processor.py": (
                        "def process_invoice_payment(invoice_id, amount):\n"
                        "    return {'invoice': invoice_id, 'amount': amount}\n"
                    )
                },
                "add invoice payment processor for customer billing",
                ts,
            )
            _commit_files(
                repo,
                {
                    "src/refund_service.py": (
                        "def issue_customer_refund(refund_id):\n"
                        "    return {'refund': refund_id}\n"
                    )
                },
                "implement customer refund issuance service",
                ts + 60,
            )

            data_dir = tmp_path / "data"
            svc = MultiRepoRAGService(
                data_dir=str(data_dir),
                embedding_provider="subword",
                allow_multi_instance=True,
            )
            svc.add_repository("billing", "Billing", "local", str(repo), auto_sync=True)
            samples = sample_commit_queries({"billing": repo}, max_samples=10, seed=42)
            summary = run_benchmark(svc, samples, top_k=8)
            svc.shutdown()

            self.assertEqual(summary["sample_count"], 2)
            for key in (
                "mrr@1",
                "mrr@5",
                "mrr@8",
                "recall@1",
                "recall@5",
                "recall@8",
                "ndcg@8",
                "latency_ms",
                "per_repo",
            ):
                self.assertIn(key, summary)
            self.assertIn("billing", summary["per_repo"])
            self.assertGreater(summary["mrr@8"], 0.0)
            self.assertGreater(summary["recall@8"], 0.0)
            for pkey in ("p50", "p95", "p99", "mean"):
                self.assertIn(pkey, summary["latency_ms"])

            # CLI passing run with --output file
            out_file = tmp_path / "reports" / "bench.json"
            buf_pass = io.StringIO()
            with patch.dict(os.environ, {"EMBEDDING_PROVIDER": "subword"}, clear=False):
                with contextlib.redirect_stdout(buf_pass):
                    rc_pass = benchmark_main(
                        [
                            "--data-dir",
                            str(data_dir),
                            "--samples",
                            "10",
                            "--top-k",
                            "8",
                            "--seed",
                            "42",
                            "--no-rerank",
                            "--output",
                            str(out_file),
                            "--min-mrr",
                            "0.1",
                            "--min-recall",
                            "0.1",
                            "--max-p95-ms",
                            "60000",
                        ]
                    )
            self.assertEqual(rc_pass, 0)
            self.assertTrue(out_file.is_file())
            report_pass = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertTrue(report_pass["passed"])
            self.assertEqual(report_pass["gate_failures"], [])
            self.assertEqual(json.loads(buf_pass.getvalue()), report_pass)

            # CLI failing gates (impossible min_mrr, min_recall, max_p95_ms)
            buf_fail = io.StringIO()
            with patch.dict(os.environ, {"EMBEDDING_PROVIDER": "subword"}, clear=False):
                with contextlib.redirect_stdout(buf_fail):
                    rc_fail = benchmark_main(
                        [
                            "--data-dir",
                            str(data_dir),
                            "--samples",
                            "10",
                            "--min-mrr",
                            "1.1",
                            "--min-recall",
                            "1.1",
                            "--max-p95-ms",
                            "0.0",
                        ]
                    )
            self.assertNotEqual(rc_fail, 0)
            report_fail = json.loads(buf_fail.getvalue())
            self.assertFalse(report_fail["passed"])
            self.assertEqual(len(report_fail["gate_failures"]), 3)


class TestP3EndToEndIntegration(unittest.TestCase):
    def test_multi_repo_git_sync_http_stdio_parity_and_benchmark_subprocess(self):
        with tempfile.TemporaryDirectory(prefix="p3_e2e_") as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "data"

            api_repo = tmp_path / "api-svc"
            _init_git_repo(api_repo)
            ts = int(time.time()) - 600
            _commit_files(
                api_repo,
                {
                    "src/checkout.py": (
                        "def process_checkout(cart_id):\n"
                        "    return {'cart': cart_id, 'status': 'ok'}\n"
                    ),
                    "src/inventory.py": (
                        "def reserve_inventory(sku):\n"
                        "    return {'sku': sku, 'reserved': True}\n"
                    ),
                },
                "ENG-77: implement checkout and inventory reservation flow",
                ts,
            )

            web_repo = tmp_path / "web-ui"
            _init_git_repo(web_repo)
            _commit_files(
                web_repo,
                {
                    "src/CheckoutPage.tsx": (
                        "export function CheckoutPage() {\n"
                        "  return 'checkout';\n"
                        "}\n"
                    )
                },
                "ENG-77: add CheckoutPage UI calling checkout API",
                ts + 30,
            )

            plain_repo = tmp_path / "plain-docs"
            plain_repo.mkdir()
            (plain_repo / "notes.py").write_text(
                "def static_helper():\n    return 'plain'\n", encoding="utf-8"
            )

            svc = MultiRepoRAGService(
                data_dir=str(data_dir),
                embedding_provider="subword",
                allow_multi_instance=True,
            )
            svc.add_repository("api-svc", "API Service", "local", str(api_repo), auto_sync=True)
            svc.add_repository("web-ui", "Web UI", "local", str(web_repo), auto_sync=True)
            svc.add_repository("plain-docs", "Plain Docs", "local", str(plain_repo), auto_sync=True)

            mcp = MCPServer(service=svc)
            handler_cls = make_request_handler(svc, tmp_path / "web")

            # 1. Search on git repo surfaces intra-repo + cross-repo co_changed_files identically on stdio & HTTP
            req_git = {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "search_codebases",
                    "arguments": {
                        "query": "process_checkout",
                        "repos": ["api-svc"],
                        "rerank": False,
                    },
                },
            }
            stdio_git = mcp.handle_request(req_git)
            http_status, http_git, raw_http = _invoke_handler(
                handler_cls, "POST", "/mcp", req_git
            )
            self.assertEqual(http_status, 200)
            self.assertEqual(stdio_git, http_git)
            self.assertNotIn("\n  ", raw_http)

            git_payload = json.loads(stdio_git["result"]["content"][0]["text"])
            checkout_hit = next(
                r for r in git_payload["results"] if r["chunk"]["file_path"] == "src/checkout.py"
            )
            self.assertIn("co_changed_files", checkout_hit)
            co_paths = {(c["repo_id"], c["file_path"]) for c in checkout_hit["co_changed_files"]}
            self.assertIn(("api-svc", "src/inventory.py"), co_paths)
            self.assertIn(("web-ui", "src/CheckoutPage.tsx"), co_paths)

            # 2. Search on non-git repo omits co_changed_files identically on stdio, HTTP /mcp, and REST
            req_plain = {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "search_codebases",
                    "arguments": {"query": "static_helper", "repos": ["plain-docs"]},
                },
            }
            stdio_plain = mcp.handle_request(req_plain)
            _, http_plain, _ = _invoke_handler(handler_cls, "POST", "/mcp", req_plain)
            self.assertEqual(stdio_plain, http_plain)
            plain_payload = json.loads(stdio_plain["result"]["content"][0]["text"])
            self.assertGreaterEqual(len(plain_payload["results"]), 1)
            self.assertNotIn("co_changed_files", plain_payload["results"][0])

            # REST conditional co_changed_files parity (present on git repo, omitted on plain repo)
            rest_git_status, rest_git_body, _ = _invoke_handler(
                handler_cls,
                "POST",
                "/api/v1/search",
                {"query": "process_checkout", "repo_ids": ["api-svc"]},
            )
            self.assertEqual(rest_git_status, 200)
            rest_checkout = next(
                r for r in rest_git_body["results"] if r["chunk"]["file_path"] == "src/checkout.py"
            )
            self.assertIn("co_changed_files", rest_checkout)

            rest_plain_status, rest_plain_body, _ = _invoke_handler(
                handler_cls,
                "POST",
                "/api/v1/search",
                {"query": "static_helper", "repo_ids": ["plain-docs"]},
            )
            self.assertEqual(rest_plain_status, 200)
            self.assertNotIn("co_changed_files", rest_plain_body["results"][0])

            # Backfill on already-synced repo when co-change/file_activity is absent (pre-P3 DB) and HEAD did not move
            svc.graph_store.update_co_changes("api-svc", [], [], [])
            svc.graph_store.recompute_cross_repo_ticket_coupling()
            self.assertFalse(svc.graph_store.has_file_activity("api-svc"))
            svc.sync_repository("api-svc", force=False)
            self.assertTrue(svc.graph_store.has_file_activity("api-svc"))
            self.assertTrue(
                any(
                    c["repo_id"] == "web-ui"
                    for c in svc.graph_store.get_co_changed_files("api-svc", "src/checkout.py")
                )
            )

            # 3. Symbol inspection parity on stdio & HTTP
            req_sym = {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "get_symbol_definition",
                    "arguments": {"symbol_name": "process_checkout"},
                },
            }
            stdio_sym = mcp.handle_request(req_sym)
            _, http_sym, _ = _invoke_handler(handler_cls, "POST", "/mcp", req_sym)
            self.assertEqual(stdio_sym, http_sym)
            sym_data = json.loads(stdio_sym["result"]["content"][0]["text"])
            sym_co_paths = {(c["repo_id"], c["file_path"]) for c in sym_data["co_changed_files"]}
            self.assertIn(("web-ui", "src/CheckoutPage.tsx"), sym_co_paths)

            svc.shutdown()

            # 4. Run scripts/benchmark_from_git.py as a standalone CLI subprocess
            env = os.environ.copy()
            env["EMBEDDING_PROVIDER"] = "subword"
            script_path = Path(__file__).resolve().parent.parent / "scripts" / "benchmark_from_git.py"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(script_path),
                    "--data-dir",
                    str(data_dir),
                    "--samples",
                    "10",
                    "--top-k",
                    "8",
                    "--seed",
                    "42",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            cli_json = json.loads(proc.stdout)
            self.assertTrue(cli_json["passed"])
            self.assertEqual(cli_json["sample_count"], 2)
            self.assertIn("api-svc", cli_json["per_repo"])
            self.assertIn("web-ui", cli_json["per_repo"])


if __name__ == "__main__":
    unittest.main()
