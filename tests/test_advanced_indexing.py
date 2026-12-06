"""
Unit tests for Advanced Multi-Vector & BM25F Indexing Engine.
"""

import math
import sqlite3
import tempfile
import unittest
import shutil
from pathlib import Path
from unittest.mock import MagicMock
from src.models.schema import CodeChunk, ChunkType, CallEdge
from src.indexer.embeddings import AdvancedSubwordNeuralEngine, EmbeddingFactory
from src.indexer.vector_store import VectorStore, cosine_similarity
from src.indexer.lexical_store import BM25LexicalStore, FIELD_WEIGHTS, FIELD_B_PARAMS
from src.indexer.graph_store import GraphStore
from src.retriever.hybrid_retriever import HybridRetriever


class TestAdvancedIndexing(unittest.TestCase):
    def setUp(self):
        self.test_dir = Path("./test_data_adv_index")
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir)

        self.embedding_engine = AdvancedSubwordNeuralEngine(dim=384)
        self.vec_store = VectorStore(
            data_dir=str(self.test_dir), embedding_engine=self.embedding_engine
        )
        self.bm25f_store = BM25LexicalStore(data_dir=str(self.test_dir))
        self.graph_store = GraphStore(data_dir=str(self.test_dir))
        self.retriever = HybridRetriever(
            self.vec_store, self.bm25f_store, self.graph_store
        )

    def tearDown(self):
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir)

    def test_advanced_subword_neural_engine(self):
        self.assertEqual(self.embedding_engine.dimension, 384)
        vec1 = self.embedding_engine.encode_text(
            "def authenticate_jwt_token(user_id: str)", field_type="signature"
        )
        vec2 = self.embedding_engine.encode_text(
            "jwt authentication user token verification", field_type="general"
        )
        vec3 = self.embedding_engine.encode_text(
            "database sql migration create table", field_type="general"
        )

        self.assertEqual(len(vec1), 384)
        self.assertEqual(len(vec2), 384)

        # Dot product / cosine similarity
        from src.indexer.vector_store import cosine_similarity

        sim_related = cosine_similarity(vec1, vec2)
        sim_unrelated = cosine_similarity(vec1, vec3)

        self.assertGreater(sim_related, sim_unrelated)

    def test_dual_vector_retrieval(self):
        chunk1 = CodeChunk(
            chunk_id="c_jwt",
            repo_id="auth-svc",
            file_path="src/jwt.py",
            language="python",
            start_line=1,
            end_line=15,
            raw_content="def issue_token(user: str): return 'token'",
            enriched_content="// auth-svc src/jwt.py\ndef issue_token(user: str): return 'token'",
            symbol_name="issue_token",
            chunk_type=ChunkType.FUNCTION,
            docstring="Generates cryptographic JWT token for user authentication",
        )
        self.vec_store.add_chunks([chunk1])

        # Search for conceptual intent matching docstring/signature
        results = self.vec_store.search_vector(
            "cryptographic user authentication token"
        )
        self.assertTrue(len(results) > 0)
        self.assertEqual(results[0][0].chunk_id, "c_jwt")

    def test_bm25f_field_weighting(self):
        # Chunk A has "billing" in symbol name
        chunk_a = CodeChunk(
            chunk_id="chunk_symbol_match",
            repo_id="repo-1",
            file_path="src/billing.py",
            language="python",
            start_line=1,
            end_line=10,
            raw_content="def billing_engine(): pass",
            enriched_content="def billing_engine(): pass",
            symbol_name="billing_engine",
            chunk_type=ChunkType.FUNCTION,
        )
        # Chunk B has "billing" only inside a generic comment in code body
        chunk_b = CodeChunk(
            chunk_id="chunk_body_match",
            repo_id="repo-2",
            file_path="src/misc.py",
            language="python",
            start_line=1,
            end_line=10,
            raw_content="def setup_queue(): # this is related to billing sometimes\n pass",
            enriched_content="def setup_queue(): # this is related to billing sometimes\n pass",
            symbol_name="setup_queue",
            chunk_type=ChunkType.FUNCTION,
        )

        self.bm25f_store.add_chunks([chunk_a, chunk_b])

        results = self.bm25f_store.search_bm25("billing")
        self.assertTrue(len(results) >= 2)
        # Symbol match must outrank body comment match due to BM25F field weighting
        self.assertEqual(results[0][0], "chunk_symbol_match")
        self.assertGreater(results[0][1], results[1][1])

    def test_graph_centrality_boosting(self):
        # Symbol with high in-degree / cross-repo calls
        edge1 = CallEdge(
            edge_id="e1",
            source_repo="frontend-app",
            source_file="src/client.ts",
            source_symbol="login",
            target_repo="auth-service",
            target_file="src/routes.py",
            target_symbol="authenticate_user",
            edge_type="CROSS_REPO_API",
            line_number=10,
        )
        edge2 = CallEdge(
            edge_id="e2",
            source_repo="mobile-app",
            source_file="src/auth.dart",
            source_symbol="login",
            target_repo="auth-service",
            target_file="src/routes.py",
            target_symbol="authenticate_user",
            edge_type="CROSS_REPO_API",
            line_number=25,
        )
        self.graph_store.add_symbols_and_edges([], [edge1, edge2])

        centrality = self.graph_store.get_symbol_centrality(
            "authenticate_user", owning_repo="auth-service"
        )
        self.assertGreater(centrality, 0.0)

        # Unused symbol
        unused_centrality = self.graph_store.get_symbol_centrality(
            "unused_helper_func", owning_repo="auth-service"
        )
        self.assertEqual(unused_centrality, 0.0)

        # Edge-only fallback must NOT match substring on short symbol names
        self.graph_store.add_symbols_and_edges(
            [],
            [
                CallEdge(
                    edge_id="e_profile",
                    source_repo="frontend-app",
                    source_file="src/client.ts",
                    source_symbol="load",
                    target_repo="auth-service",
                    target_file="src/routes.py",
                    target_symbol="get_user_profile",
                    edge_type="CALLS",
                    line_number=15,
                )
            ],
        )
        self.assertEqual(
            self.graph_store.get_symbol_centrality("get", owning_repo="auth-service"),
            0.0,
        )
        expected_auth = min(0.006, math.log(1.0 + 2) * 0.0015 * 1.6)
        self.assertAlmostEqual(centrality, expected_auth, places=6)

    def test_case_preserving_tokenization_lexical_and_subword(self):
        tokens = self.bm25f_store.tokenize_code("getUserProfile HTTPServer OAuth2Client")
        self.assertEqual(
            tokens,
            [
                "getuserprofile",
                "get",
                "user",
                "profile",
                "httpserver",
                "http",
                "server",
                "oauth2client",
                "o",
                "auth",
                "2",
                "client",
            ],
        )

        camel_chunk = CodeChunk(
            chunk_id="c_camel",
            repo_id="user-svc",
            file_path="src/profile.ts",
            language="typescript",
            start_line=1,
            end_line=10,
            raw_content="export function getUserProfile(userId: string) { return {}; }",
            enriched_content="export function getUserProfile(userId: string) { return {}; }",
            symbol_name="getUserProfile",
            chunk_type=ChunkType.FUNCTION,
        )
        other_chunk = CodeChunk(
            chunk_id="c_other",
            repo_id="db-svc",
            file_path="src/migrate.py",
            language="python",
            start_line=1,
            end_line=10,
            raw_content="def run_schema_migration(): pass",
            enriched_content="def run_schema_migration(): pass",
            symbol_name="run_schema_migration",
            chunk_type=ChunkType.FUNCTION,
        )
        self.bm25f_store.add_chunks([camel_chunk, other_chunk])
        lex_hits = self.bm25f_store.search_bm25("user profile")
        self.assertTrue(len(lex_hits) >= 1)
        self.assertEqual(lex_hits[0][0], "c_camel")

        # Offline subword neural engine aligns camelCase & acronym embeddings with space-separated queries
        v_camel = self.embedding_engine.encode_text("getUserProfile", field_type="signature")
        v_rel = self.embedding_engine.encode_text("user profile", field_type="general")
        v_unrel = self.embedding_engine.encode_text("sql database table migration", field_type="general")
        self.assertGreater(cosine_similarity(v_camel, v_rel), cosine_similarity(v_camel, v_unrel))

        v_http = self.embedding_engine.encode_text("HTTPServer", field_type="signature")
        v_http_q = self.embedding_engine.encode_text("http server", field_type="general")
        self.assertGreater(cosine_similarity(v_http, v_http_q), cosine_similarity(v_http, v_unrel))

    def test_bm25f_path_field_and_legacy_db_migration(self):
        self.assertEqual(FIELD_WEIGHTS["symbol"], 4.5)
        self.assertEqual(FIELD_WEIGHTS["path"], 3.0)
        self.assertEqual(FIELD_B_PARAMS["path"], 0.5)

        chunk_path = CodeChunk(
            chunk_id="c_payments_path",
            repo_id="payments-gateway",
            file_path="src/stripe/webhook_handler.py",
            language="python",
            start_line=1,
            end_line=5,
            raw_content="def handle_event(payload): return True",
            enriched_content="def handle_event(payload): return True",
            symbol_name="handle_event",
            chunk_type=ChunkType.FUNCTION,
        )
        chunk_body = CodeChunk(
            chunk_id="c_misc_body",
            repo_id="misc-tools",
            file_path="src/utils.py",
            language="python",
            start_line=1,
            end_line=5,
            raw_content="def helper(): # stripe mentioned once in comment\n    return False",
            enriched_content="def helper(): # stripe mentioned once in comment\n    return False",
            symbol_name="helper",
            chunk_type=ChunkType.FUNCTION,
        )
        self.bm25f_store.add_chunks([chunk_path, chunk_body])
        hits = self.bm25f_store.search_bm25("payments stripe webhook")
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0][0], "c_payments_path")

        # Legacy bm25f_v2.db migration drops legacy tables and initializes FTS5 schema in WAL mode
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "bm25f_v2.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("""
                CREATE TABLE chunk_field_lengths (
                    chunk_id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    len_symbol INTEGER NOT NULL,
                    len_signature INTEGER NOT NULL,
                    len_docstring INTEGER NOT NULL,
                    len_body INTEGER NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE bm25f_index (
                    token TEXT NOT NULL,
                    chunk_id TEXT NOT NULL,
                    repo_id TEXT NOT NULL,
                    tf_symbol INTEGER DEFAULT 0,
                    tf_signature INTEGER DEFAULT 0,
                    tf_docstring INTEGER DEFAULT 0,
                    tf_body INTEGER DEFAULT 0,
                    PRIMARY KEY (token, chunk_id)
                )
            """)
            conn.execute(
                "INSERT INTO chunk_field_lengths VALUES ('legacy_1', 'legacy-repo', 1, 2, 0, 3)"
            )
            conn.execute(
                "INSERT INTO bm25f_index VALUES ('legacy', 'legacy_1', 'legacy-repo', 1, 1, 0, 1)"
            )
            conn.commit()
            conn.close()

            BM25LexicalStore(data_dir=tmp_dir)
            # Re-init a second time to verify idempotency
            migrated_store_2 = BM25LexicalStore(data_dir=tmp_dir)

            conn = sqlite3.connect(str(db_path))
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            conn.close()

            self.assertEqual(mode.lower(), "wal")
            self.assertNotIn("chunk_field_lengths", tables)
            self.assertNotIn("bm25f_index", tables)
            self.assertIn("chunks_fts", tables)
            self.assertIn("fts_chunk_map", tables)

            # Empty migrated FTS5 store executes queries safely and supports new chunks
            self.assertEqual(migrated_store_2.search_bm25("legacy"), [])
            migrated_store_2.add_chunks(
                [
                    CodeChunk(
                        chunk_id="new_1",
                        repo_id="legacy-repo",
                        file_path="src/legacy.py",
                        language="python",
                        start_line=1,
                        end_line=2,
                        raw_content="def legacy_handler(): pass",
                        enriched_content="def legacy_handler(): pass",
                        symbol_name="legacy_handler",
                        chunk_type=ChunkType.FUNCTION,
                    )
                ]
            )
            migrated_hits = migrated_store_2.search_bm25("legacy")
            self.assertEqual(len(migrated_hits), 1)
            self.assertEqual(migrated_hits[0][0], "new_1")

    def test_vector_store_signature_and_body_path_metadata(self):
        chunk = CodeChunk(
            chunk_id="c_vec_meta",
            repo_id="billing-svc",
            file_path="src/invoices/generator.py",
            language="python",
            start_line=1,
            end_line=5,
            raw_content="def build_invoice(order_id):\n    return {'id': order_id}",
            enriched_content="def build_invoice(order_id):\n    return {'id': order_id}",
            symbol_name="build_invoice",
            chunk_type=ChunkType.FUNCTION,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            recorded = []
            mock_engine = MagicMock()
            mock_engine.dimension = 4

            def _fake_encode(text, field_type="general"):
                recorded.append((field_type, text))
                return [0.5, 0.5, 0.5, 0.5]

            mock_engine.encode_text.side_effect = _fake_encode
            store = VectorStore(data_dir=tmp_dir, embedding_engine=mock_engine)

            store.add_chunks([chunk])
            self.assertEqual(len(recorded), 2)
            sig_call = [t for ft, t in recorded if ft == "signature"][0]
            body_call = [t for ft, t in recorded if ft == "body"][0]
            self.assertIn("repo: billing-svc", sig_call)
            self.assertIn("file: src/invoices/generator.py", sig_call)
            self.assertEqual(
                body_call,
                "repo: billing-svc | file: src/invoices/generator.py\n" + chunk.raw_content,
            )

            recorded.clear()
            store.reembed_repo("billing-svc")
            self.assertEqual(len(recorded), 2)
            re_sig = [t for ft, t in recorded if ft == "signature"][0]
            re_body = [t for ft, t in recorded if ft == "body"][0]
            self.assertIn("repo: billing-svc", re_sig)
            self.assertIn("file: src/invoices/generator.py", re_sig)
            self.assertEqual(
                re_body,
                "repo: billing-svc | file: src/invoices/generator.py\n" + chunk.raw_content,
            )


if __name__ == "__main__":
    unittest.main()
