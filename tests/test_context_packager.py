"""
Unit tests for deterministic contextual breadcrumbs, Personalized PageRank repo maps,
and contiguous-chunk folding / token-budget packaging.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from src.indexer.graph_store import GraphStore
from src.indexer.vector_store import VectorStore
from src.models.schema import CallEdge, ChunkType, CodeChunk, SearchResult, Symbol
from src.service import MultiRepoRAGService
from src.retriever.context_packager import (
    build_contextual_prefix,
    compute_ppr_repo_map,
    fold_and_budget_results,
)


def _make_chunk(
    chunk_id: str,
    repo_id: str = "auth-svc",
    file_path: str = "src/auth.py",
    start_line: int = 1,
    end_line: int = 5,
    raw_content: str = "def fn():\n    return 1",
    symbol_name: str = "fn",
    parent_symbol: str = None,
    imports=None,
    docstring: str = None,
) -> CodeChunk:
    return CodeChunk(
        chunk_id=chunk_id,
        repo_id=repo_id,
        file_path=file_path,
        language="python",
        start_line=start_line,
        end_line=end_line,
        raw_content=raw_content,
        enriched_content=raw_content,
        symbol_name=symbol_name,
        chunk_type=ChunkType.METHOD if parent_symbol else ChunkType.FUNCTION,
        parent_symbol=parent_symbol,
        imports=imports or [],
        docstring=docstring,
    )


class TestContextPackager(unittest.TestCase):
    def test_build_contextual_prefix_deterministic_breadcrumbs_and_neighbors(self):
        chunk = _make_chunk(
            "c1",
            repo_id="auth-svc",
            file_path="src/auth/jwt.py",
            start_line=10,
            end_line=22,
            symbol_name="verify_token",
            parent_symbol="AuthService",
            imports=["jwt", "datetime", "os"],
            docstring="Verify signed JWT claims.",
        )
        syms = [
            Symbol("s1", "auth-svc", "AuthService", "class", "src/auth/jwt.py", 5),
            Symbol("s2", "auth-svc", "verify_token", "method", "src/auth/jwt.py", 10, parent_symbol="AuthService"),
            Symbol("s3", "auth-svc", "issue_token", "method", "src/auth/jwt.py", 25, parent_symbol="AuthService"),
        ]
        edges = [
            CallEdge("e1", "auth-svc", "src/auth/jwt.py", "verify_token", None, None, "decode_jwt", "CALLS", 15),
            CallEdge("e2", "auth-svc", "src/routes.py", "login_route", None, None, "verify_token", "CALLS", 8),
        ]

        p1 = build_contextual_prefix(chunk, file_symbols=syms, file_edges=edges)
        p2 = build_contextual_prefix(chunk, file_symbols=syms, file_edges=edges)
        self.assertEqual(p1, p2)
        self.assertIn("// [Context] Repository: auth-svc | File: src/auth/jwt.py | Language: python", p1)
        self.assertIn("// Scope: AuthService -> verify_token (method)", p1)
        self.assertIn("// Top Imports: jwt, datetime, os", p1)
        self.assertIn("// Doc: Verify signed JWT claims.", p1)
        self.assertIn("// Neighbors: decode_jwt, login_route, issue_token", p1)

    def test_compute_ppr_repo_map_seed_propagation_empty_and_budget(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            gs = GraphStore(data_dir=tmp_dir)

            # Empty graph fallback
            empty_map = compute_ppr_repo_map(gs, query="anything", token_budget=500)
            self.assertEqual(empty_map["repo_map"], "")
            self.assertEqual(empty_map["total_symbols"], 0)
            self.assertEqual(empty_map["estimated_tokens"], 0)
            self.assertFalse(empty_map["seeded"])

            # Populate two clusters: auth cluster (jwt -> decode_jwt -> check_sig) and unrelated billing cluster
            syms = [
                Symbol("r1:a:verify_jwt", "auth", "verify_jwt", "function", "src/jwt.py", 10, "def verify_jwt(tok)"),
                Symbol("r1:a:decode_claims", "auth", "decode_claims", "function", "src/claims.py", 5, "def decode_claims(tok)"),
                Symbol("r1:a:check_hmac", "auth", "check_hmac", "function", "src/crypto.py", 3, "def check_hmac(sig)"),
                Symbol("r2:b:render_invoice", "billing", "render_invoice", "function", "src/pdf.py", 1, "def render_invoice(id)"),
                Symbol("r2:b:format_currency", "billing", "format_currency", "function", "src/money.py", 1, "def format_currency(cents)"),
            ]
            edges = [
                CallEdge("e1", "auth", "src/jwt.py", "verify_jwt", None, None, "decode_claims", "CALLS", 12),
                CallEdge("e2", "auth", "src/claims.py", "decode_claims", None, None, "check_hmac", "CALLS", 8),
            ]
            gs.add_symbols_and_edges(syms, edges)

            # Seeded PPR prioritizes auth cluster and respects tight token_budget
            seeded_map = compute_ppr_repo_map(gs, query="verify_jwt", token_budget=60)
            self.assertTrue(seeded_map["seeded"])
            self.assertLessEqual(seeded_map["estimated_tokens"], 60)
            self.assertLessEqual(len(seeded_map["repo_map"]), 240)
            self.assertIn("verify_jwt", seeded_map["repo_map"])

            full_seeded = compute_ppr_repo_map(gs, query="jwt", repo_ids=["auth"], token_budget=2000)
            self.assertEqual(full_seeded["repos"], ["auth"])
            self.assertIn("decode_claims", full_seeded["repo_map"])
            self.assertIn("check_hmac", full_seeded["repo_map"])
            self.assertNotIn("render_invoice", full_seeded["repo_map"])

            # Unseeded / non-matching query falls back to architectural priors
            unseeded_map = compute_ppr_repo_map(gs, query="nonexistent_xyz_term", token_budget=1000)
            self.assertFalse(unseeded_map["seeded"])
            self.assertGreater(unseeded_map["included_symbols"], 0)
            self.assertIn("verify_jwt", unseeded_map["repo_map"])

    def test_fold_and_budget_results_merges_contiguous_chunks_and_caps_budget(self):
        c1 = _make_chunk(
            "c1",
            file_path="src/orders.py",
            start_line=10,
            end_line=13,
            raw_content="line10\nline11\nline12\nline13",
            symbol_name="create_order",
        )
        # Overlapping at lines 12-13, extending to 15
        c2 = _make_chunk(
            "c2",
            file_path="src/orders.py",
            start_line=12,
            end_line=15,
            raw_content="line12\nline13\nline14\nline15",
            symbol_name="create_order",
        )
        # Disjoint later chunk in another file with large body
        c3 = _make_chunk(
            "c3",
            file_path="src/other.py",
            start_line=1,
            end_line=40,
            raw_content="\n".join(f"row_{i} = {i}" for i in range(40)),
            symbol_name="big_fn",
        )
        results = [
            SearchResult(chunk=c1, score=0.9, matched_terms=["order"]),
            SearchResult(chunk=c3, score=0.7, matched_terms=["row"]),
            SearchResult(chunk=c2, score=0.85, matched_terms=["create"]),
        ]

        folded = fold_and_budget_results(results, token_budget=None)
        self.assertEqual(len(folded), 2)
        self.assertEqual(folded[0].chunk.start_line, 10)
        self.assertEqual(folded[0].chunk.end_line, 15)
        self.assertEqual(
            folded[0].chunk.raw_content,
            "line10\nline11\nline12\nline13\nline14\nline15",
        )
        self.assertEqual(folded[0].matched_terms, ["order", "create"])

        # Token budget caps serialized payload size
        budgeted = fold_and_budget_results(results, token_budget=180)
        payload_chars = len(json.dumps([r.to_dict() for r in budgeted], separators=(",", ":")))
        self.assertLessEqual(payload_chars, 180 * 4)
        self.assertGreaterEqual(len(budgeted), 1)

    def test_vector_store_prefix_and_service_sync_reembed_and_repo_map(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            vec_dir = Path(tmp_dir) / "vec"
            recorded = []
            mock_engine = MagicMock()
            mock_engine.dimension = 4

            def _fake_encode(text, field_type="general"):
                recorded.append((field_type, text))
                return [0.5, 0.5, 0.5, 0.5]

            mock_engine.encode_text.side_effect = _fake_encode
            store = VectorStore(data_dir=str(vec_dir), embedding_engine=mock_engine)
            self.addCleanup(store.close)

            raw = "def settle(invoice_id):\n    return mark_paid(invoice_id)"
            chunk = _make_chunk("c_pref", raw_content=raw, symbol_name="settle")
            prefix = build_contextual_prefix(
                chunk,
                file_edges=[
                    CallEdge("e1", "auth-svc", "src/auth.py", "settle", None, None, "mark_paid", "CALLS", 2)
                ],
            )
            chunk.enriched_content = f"{prefix}\n{raw}"

            store.add_chunks([chunk])
            body_initial = [t for ft, t in recorded if ft == "body"][0]
            self.assertIn("// Neighbors: mark_paid", body_initial)
            self.assertTrue(body_initial.endswith(raw))

            recorded.clear()
            store.reembed_repo("auth-svc")
            body_reembed = [t for ft, t in recorded if ft == "body"][0]
            self.assertEqual(body_initial, body_reembed)

            # Service sync + get_repo_map isolation
            data_dir = Path(tmp_dir) / "svc_data"
            repo_dir = Path(tmp_dir) / "repo_a"
            repo_dir.mkdir()
            (repo_dir / "billing.py").write_text(
                "def validate_card(card):\n    return len(card) > 0\n\n"
                "def charge_customer(card):\n    return validate_card(card)\n",
                encoding="utf-8",
            )

            svc = MultiRepoRAGService(
                data_dir=str(data_dir),
                embedding_provider="subword",
                allow_multi_instance=True,
            )
            self.addCleanup(svc.shutdown)
            svc.add_repository("billing", "Billing", "local", str(repo_dir), auto_sync=True)

            # Stored chunk in chunks_meta carries contextual neighbor prefix
            stored = svc.vector_store.get_chunk(
                svc.vector_store.list_indexed_files() and svc.retriever.lexical_store.search_bm25("charge_customer")[0][0]
            )
            self.assertIsNotNone(stored)
            self.assertIn("// Neighbors: validate_card", stored.enriched_content)

            # get_repo_map works without entering embedding_session
            session_calls = []
            orig_session = svc.embedding_session
            svc.embedding_session = lambda *a, **kw: session_calls.append(a) or orig_session(*a, **kw)
            rm = svc.get_repo_map(query="charge_customer", repo_ids=["billing"], token_budget=500)
            self.assertEqual(session_calls, [])
            self.assertIn("charge_customer", rm["repo_map"])
            self.assertIn("validate_card", rm["repo_map"])
            self.assertLessEqual(rm["estimated_tokens"], 500)

            empty_scope = svc.get_repo_map(query="charge", repo_ids=["nonexistent"], token_budget=500)
            self.assertEqual(empty_scope["repo_map"], "")
