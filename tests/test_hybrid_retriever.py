"""
Unit tests for HybridRetriever and Reciprocal Rank Fusion.
"""

import unittest
import shutil
from pathlib import Path
from unittest.mock import MagicMock
from src.indexer.vector_store import VectorStore
from src.indexer.lexical_store import BM25LexicalStore
from src.indexer.graph_store import GraphStore
from src.retriever.hybrid_retriever import HybridRetriever
from src.models.schema import CodeChunk, ChunkType


class TestHybridRetriever(unittest.TestCase):
    def setUp(self):
        self.test_dir = Path("./test_data_retriever")
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir)

        self.vec_store = VectorStore(data_dir=str(self.test_dir))
        self.lex_store = BM25LexicalStore(data_dir=str(self.test_dir))
        self.graph_store = GraphStore(data_dir=str(self.test_dir))
        self.retriever = HybridRetriever(
            self.vec_store, self.lex_store, self.graph_store
        )

    def tearDown(self):
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir)

    def test_rrf_retrieval(self):
        chunks = [
            CodeChunk(
                chunk_id="chunk_1",
                repo_id="repo-a",
                file_path="src/auth.py",
                language="python",
                start_line=1,
                end_line=20,
                raw_content="def authenticate_user(token: str): pass",
                enriched_content="// repo-a src/auth.py\ndef authenticate_user(token: str): pass",
                symbol_name="authenticate_user",
                chunk_type=ChunkType.FUNCTION,
            ),
            CodeChunk(
                chunk_id="chunk_2",
                repo_id="repo-b",
                file_path="src/billing.py",
                language="python",
                start_line=1,
                end_line=20,
                raw_content="def process_payment(amount: float): pass",
                enriched_content="// repo-b src/billing.py\ndef process_payment(amount: float): pass",
                symbol_name="process_payment",
                chunk_type=ChunkType.FUNCTION,
            ),
        ]

        self.vec_store.add_chunks(chunks)
        self.lex_store.add_chunks(chunks)

        # Query auth
        results = self.retriever.search("authenticate_user token")
        self.assertTrue(len(results) > 0)
        self.assertEqual(results[0].chunk.chunk_id, "chunk_1")

        # Query billing
        b_results = self.retriever.search("process payment charge")
        self.assertTrue(len(b_results) > 0)
        self.assertEqual(b_results[0].chunk.chunk_id, "chunk_2")


def _make_chunk(chunk_id, file_path, symbol_name=None):
    return CodeChunk(
        chunk_id=chunk_id,
        repo_id="repo-a",
        file_path=file_path,
        language="python",
        start_line=1,
        end_line=10,
        raw_content=f"# {symbol_name or chunk_id}",
        enriched_content=f"# {symbol_name or chunk_id}",
        symbol_name=symbol_name,
        chunk_type=ChunkType.FUNCTION,
    )


def _mock_retriever(dense_results, sparse_results, **kwargs):
    """HybridRetriever over stubbed dense/sparse arms.

    dense_results: list of CodeChunk (rank = list position).
    sparse_results: list of CodeChunk (rank = list position).
    """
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
    # Equal arm weights so "rank 1 in dense" == "rank 1 in sparse".
    kwargs.setdefault("dense_weight", 1.0)
    kwargs.setdefault("sparse_weight", 1.0)
    return HybridRetriever(vec_store, lex_store, graph_store, **kwargs)


class TestClassPenaltyDemotion(unittest.TestCase):
    def test_equally_ranked_source_outranks_test(self):
        source = _make_chunk("src_chunk", "src/catalog.py", "create_catalog")
        test = _make_chunk("test_chunk", "tests/test_catalog.py", "test_create_catalog")
        # Equal base RRF: source is dense rank 1, test is sparse rank 1.
        retriever = _mock_retriever([source], [test])
        results = retriever.search("create catalog", top_k=8)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].chunk.chunk_id, "src_chunk")
        self.assertEqual(results[1].chunk.chunk_id, "test_chunk")
        self.assertAlmostEqual(
            results[1].score, round(results[0].score * 0.65, 6), places=5
        )

    def test_example_symbol_in_test_file_is_not_demoted(self):
        source = _make_chunk("src_chunk", "src/catalog.go", "CreateCatalog")
        example = _make_chunk(
            "example_chunk", "catalog_test.go", "ExampleCreateCatalog"
        )
        # Equal base RRF for both; Example* must keep the source penalty (1.0).
        retriever = _mock_retriever([source], [example])
        results = retriever.search("create catalog", top_k=8)
        self.assertEqual(len(results), 2)
        scores = {r.chunk.chunk_id: r.score for r in results}
        self.assertAlmostEqual(scores["src_chunk"], scores["example_chunk"], places=6)

    def test_dominant_test_chunk_still_appears(self):
        # Test chunk dominates both arms (rank 1 in each); source chunks are
        # far down the dense list only. Soft demotion must not filter it out.
        test = _make_chunk("test_chunk", "tests/test_catalog.py", "test_create_catalog")
        sources = [
            _make_chunk(f"src_{i}", f"src/module_{i}.py", f"helper_{i}")
            for i in range(10)
        ]
        retriever = _mock_retriever([test] + sources, [test])
        results = retriever.search("create catalog", top_k=8)
        result_ids = [r.chunk.chunk_id for r in results]
        self.assertIn("test_chunk", result_ids)


class TestCalibratedFusionAndCandidatePool(unittest.TestCase):
    def test_exact_vs_token_boundary_and_short_symbol_suppression(self):
        # Short generic symbols (`get`, `id`) receive zero boost in multi-word queries
        c_short = _make_chunk("c_get", "src/a.py", "get")
        c_id = _make_chunk("c_id", "src/b.py", "id")
        c_other = _make_chunk("c_other", "src/c.py", "unrelated")

        retriever = _mock_retriever([c_short, c_id, c_other], [])
        # Equal dense rank? No, give them equal RRF by placing each at rank 1 in separate runs,
        # or test exact score formula directly for rank 1.
        r_short = _mock_retriever([c_short], []).search("get user id", top_k=5)
        r_none = _mock_retriever([c_other], []).search("get user id", top_k=5)
        self.assertEqual(r_short[0].score, r_none[0].score)

        r_id = _mock_retriever([c_id], []).search("get user id", top_k=5)
        self.assertEqual(r_id[0].score, r_none[0].score)

        # Exact stripped case-insensitive query receives +0.010
        c_camel = _make_chunk("c_camel", "src/profile.py", "getUserProfile")
        r_exact = _mock_retriever([c_camel], []).search("  GETUSERPROFILE  ", top_k=5)
        r_exact_base = _mock_retriever([c_other], []).search("  GETUSERPROFILE  ", top_k=5)
        self.assertAlmostEqual(r_exact[0].score, round(r_exact_base[0].score + 0.010, 6), places=6)

        # Whole-word token match for compound/long symbol receives +0.008 (using per-query baseline)
        for symbol, query in (
            ("create_catalog", "how does create_catalog work"),
            ("CreateCatalog", "where is CreateCatalog defined"),
            ("authenticate", "how to authenticate users"),
        ):
            c_sym = _make_chunk(f"c_{symbol}", "src/sym.py", symbol)
            r_match = _mock_retriever([c_sym], []).search(query, top_k=5)
            r_base = _mock_retriever([c_other], []).search(query, top_k=5)
            self.assertAlmostEqual(
                r_match[0].score, round(r_base[0].score + 0.008, 6), places=6
            )

    def test_centrality_is_clamped_within_tiebreaker_range(self):
        c_src = _make_chunk("c_src", "src/core.py", "core_handler")
        c_base = _make_chunk("c_base", "src/base.py", "plain_handler")

        retriever_high = _mock_retriever([c_src], [])
        retriever_high.graph_store.get_symbol_centrality.return_value = 0.08
        res_high = retriever_high.search("something unrelated", top_k=5)

        retriever_neg = _mock_retriever([c_base], [])
        retriever_neg.graph_store.get_symbol_centrality.return_value = -0.25
        res_neg = retriever_neg.search("something unrelated", top_k=5)

        base_rrf = 1.0 / 61.0
        self.assertAlmostEqual(res_high[0].score, round(base_rrf + 0.006, 6), places=6)
        self.assertAlmostEqual(res_neg[0].score, round(base_rrf, 6), places=6)

    def test_candidate_pool_widening_and_deep_source_surfaces_past_rank_24(self):
        # 28 test chunks followed by a source chunk at rank 29 in both arms
        tests = [
            _make_chunk(f"t_{i}", f"tests/test_mod_{i}.py", f"test_fn_{i}")
            for i in range(28)
        ]
        deep_source = _make_chunk("src_deep", "src/deep_service.py", "deep_service")
        arm_list = tests + [deep_source]

        retriever = _mock_retriever(arm_list, arm_list)
        results = retriever.search("service handler", top_k=8)

        # Verify candidate limit requested max(60, 8 * 8) = 64 per arm
        retriever.vector_store.search_vector.assert_called_once()
        self.assertEqual(retriever.vector_store.search_vector.call_args.kwargs["limit"], 64)
        retriever.lexical_store.search_bm25.assert_called_once()
        self.assertEqual(retriever.lexical_store.search_bm25.call_args.kwargs["limit"], 64)

        # Verify deep source (rank 29, penalty 1.0: 2/(60+29)=0.02247) outranks rank 1 test (penalty 0.65: 2/61*0.65=0.02131)
        self.assertEqual(results[0].chunk.chunk_id, "src_deep")

        # Also check proportional scaling for top_k = 12 -> limit = 96, and floor 60 for top_k = 5
        retriever_12 = _mock_retriever([], [])
        retriever_12.search("q", top_k=12)
        self.assertEqual(retriever_12.vector_store.search_vector.call_args.kwargs["limit"], 96)
        self.assertEqual(retriever_12.lexical_store.search_bm25.call_args.kwargs["limit"], 96)

        retriever_5 = _mock_retriever([], [])
        retriever_5.search("q", top_k=5)
        self.assertEqual(retriever_5.vector_store.search_vector.call_args.kwargs["limit"], 60)
        self.assertEqual(retriever_5.lexical_store.search_bm25.call_args.kwargs["limit"], 60)

    def test_top_k_int_slicing_validation(self):
        chunks = [_make_chunk(f"s_{i}", f"src/m_{i}.py", f"fn_{i}") for i in range(12)]
        retriever = _mock_retriever(chunks, [])

        # String top_k must slice cleanly using validated top_k_int
        res_str = retriever.search("fn", top_k="2")
        self.assertEqual(len(res_str), 2)

        # Non-positive top_k defaults to 8
        res_zero = retriever.search("fn", top_k=0)
        self.assertEqual(len(res_zero), 8)
        res_neg = retriever.search("fn", top_k=-3)
        self.assertEqual(len(res_neg), 8)


class TestIntentAdaptiveHybridFusion(unittest.TestCase):
    def test_default_query_keeps_baseline_weights_and_omits_field_weights(self):
        c_dense = _make_chunk("c_dense", "src/a.py", "alpha")
        c_sparse = _make_chunk("c_sparse", "src/b.py", "beta")
        retriever = _mock_retriever([c_dense], [c_sparse], dense_weight=1.0, sparse_weight=0.85)
        results = retriever.search("create catalog", top_k=5)

        self.assertEqual(
            retriever.vector_store.search_vector.call_args.kwargs["sig_weight"], 0.6
        )
        self.assertNotIn(
            "field_weights", retriever.lexical_store.search_bm25.call_args.kwargs
        )
        scores = {r.chunk.chunk_id: r.score for r in results}
        self.assertAlmostEqual(scores["c_dense"], round(1.0 / 61.0, 6), places=6)
        self.assertAlmostEqual(scores["c_sparse"], round(0.85 / 61.0, 6), places=6)

    def test_exact_identifier_and_conceptual_adaptive_weights(self):
        c_dense = _make_chunk("c_dense", "src/a.py", "alpha")
        c_sparse = _make_chunk("c_sparse", "src/b.py", "beta")

        # EXACT_IDENTIFIER without path separators: sparse boosted, dense reduced, no field_weights
        ret_exact = _mock_retriever([c_dense], [c_sparse], dense_weight=1.0, sparse_weight=0.85)
        res_exact = ret_exact.search("authenticate_user", top_k=5)
        self.assertEqual(
            ret_exact.vector_store.search_vector.call_args.kwargs["sig_weight"], 0.75
        )
        self.assertNotIn(
            "field_weights", ret_exact.lexical_store.search_bm25.call_args.kwargs
        )
        self.assertEqual(res_exact[0].chunk.chunk_id, "c_sparse")
        scores_exact = {r.chunk.chunk_id: r.score for r in res_exact}
        self.assertAlmostEqual(scores_exact["c_sparse"], round((0.85 * 1.4) / 61.0, 6), places=6)
        self.assertAlmostEqual(scores_exact["c_dense"], round((1.0 * 0.75) / 61.0, 6), places=6)

        # EXACT_IDENTIFIER with file path forwards path field_weights=4.0
        ret_path = _mock_retriever([c_dense], [c_sparse])
        ret_path.search("src/auth/service.py", top_k=5)
        self.assertEqual(
            ret_path.lexical_store.search_bm25.call_args.kwargs["field_weights"],
            {"path": 4.0},
        )

        # CONCEPTUAL boosts dense weight and body weighting (sig_weight=0.45)
        ret_concept = _mock_retriever([c_dense], [c_sparse], dense_weight=1.0, sparse_weight=0.85)
        res_concept = ret_concept.search("how does authentication work", top_k=5)
        self.assertEqual(
            ret_concept.vector_store.search_vector.call_args.kwargs["sig_weight"], 0.45
        )
        self.assertNotIn(
            "field_weights", ret_concept.lexical_store.search_bm25.call_args.kwargs
        )
        self.assertEqual(res_concept[0].chunk.chunk_id, "c_dense")
        scores_concept = {r.chunk.chunk_id: r.score for r in res_concept}
        self.assertAlmostEqual(scores_concept["c_dense"], round((1.0 * 1.3) / 61.0, 6), places=6)
        self.assertAlmostEqual(scores_concept["c_sparse"], round((0.85 * 0.75) / 61.0, 6), places=6)

    def test_infra_schema_forwards_path_weight_and_sig_weight(self):
        c_dense = _make_chunk("c_dense", "src/a.py", "alpha")
        c_sparse = _make_chunk("c_sparse", "deploy/k8s.yaml", "manifest")
        retriever = _mock_retriever([c_dense], [c_sparse], dense_weight=1.0, sparse_weight=0.85)
        results = retriever.search("kubernetes deployment yaml", top_k=5)

        self.assertEqual(
            retriever.vector_store.search_vector.call_args.kwargs["sig_weight"], 0.4
        )
        self.assertEqual(
            retriever.lexical_store.search_bm25.call_args.kwargs["field_weights"],
            {"path": 4.5},
        )
        scores = {r.chunk.chunk_id: r.score for r in results}
        self.assertAlmostEqual(scores["c_sparse"], round((0.85 * 1.25) / 61.0, 6), places=6)
        self.assertAlmostEqual(scores["c_dense"], round((1.0 * 0.85) / 61.0, 6), places=6)

    def test_test_lookup_clears_test_and_fixture_demotion_while_keeping_noise_demoted(self):
        source = _make_chunk("src_chunk", "src/catalog.py", "catalog_impl")
        test = _make_chunk("test_chunk", "tests/test_catalog.py", "catalog_case")
        fixture = _make_chunk("fixture_chunk", "tests/fixtures/catalog.json", "catalog_data")
        noise = _make_chunk("noise_chunk", "tests/mocks/mock_catalog.py", "catalog_stub")

        scores = {}
        for chunk in (source, test, fixture, noise):
            retriever = _mock_retriever([chunk], [])
            res = retriever.search("tests for create catalog", top_k=5)
            self.assertEqual(
                retriever.lexical_store.search_bm25.call_args.kwargs["field_weights"],
                {"path": 4.0},
            )
            scores[chunk.chunk_id] = res[0].score

        self.assertAlmostEqual(scores["test_chunk"], scores["src_chunk"], places=6)
        self.assertAlmostEqual(scores["fixture_chunk"], scores["src_chunk"], places=6)
        self.assertAlmostEqual(
            scores["noise_chunk"], round(scores["src_chunk"] * 0.4, 6), places=6
        )

        # Even when noise is at rank 1, test and fixture remain undemoted and outrank it
        combined = _mock_retriever(
            [noise, test, fixture, source], [noise, test, fixture, source]
        ).search("pytest fixture for catalog", top_k=5)
        self.assertEqual(combined[-1].chunk.chunk_id, "noise_chunk")


if __name__ == "__main__":
    unittest.main()
