"""
Unit tests for SQLite FTS5-backed BM25LexicalStore.
"""

import contextlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from src.indexer.lexical_store import BM25LexicalStore, FIELD_WEIGHTS
from src.models.schema import ChunkType, CodeChunk


def _chunk(
    chunk_id: str,
    repo_id: str = "repo-a",
    file_path: str = "src/app.py",
    symbol_name: str = "fn",
    raw_content: str = "def fn(): pass",
    docstring: str = "",
) -> CodeChunk:
    return CodeChunk(
        chunk_id=chunk_id,
        repo_id=repo_id,
        file_path=file_path,
        language="python",
        start_line=1,
        end_line=5,
        raw_content=raw_content,
        enriched_content=raw_content,
        symbol_name=symbol_name,
        chunk_type=ChunkType.FUNCTION,
        docstring=docstring,
    )


class TestFTS5LexicalStore(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = BM25LexicalStore(data_dir=self.temp.name)

    def _query_db(self, sql: str, params=()):
        with contextlib.closing(sqlite3.connect(str(self.store.db_path))) as conn:
            return conn.execute(sql, params).fetchall()

    def test_schema_wal_and_content_storing_snapshot(self):
        with contextlib.closing(sqlite3.connect(str(self.store.db_path))) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            fts_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='chunks_fts'"
            ).fetchone()[0]

        self.assertEqual(mode.lower(), "wal")
        self.assertIn("chunks_fts", tables)
        self.assertIn("fts_chunk_map", tables)
        self.assertIn("idx_fts_chunk_map_repo", indexes)
        self.assertNotIn("bm25f_index", tables)
        self.assertNotIn("chunk_field_lengths", tables)
        self.assertIn("unicode61 tokenchars '_'", fts_sql)

        self.store.add_chunks(
            [
                _chunk(
                    "c1",
                    symbol_name="create_catalog",
                    raw_content="def create_catalog():\n    return True",
                )
            ]
        )
        # Re-initializing on existing FTS5 DB is idempotent and preserves data
        BM25LexicalStore(data_dir=self.temp.name)
        rows = self._query_db('SELECT * FROM "chunks_fts"')
        self.assertEqual(len(rows), 1)

        # Snake-case preservation via tokenchars '_'
        hits = self.store.search_bm25('"create_catalog"')
        self.assertEqual([cid for cid, _, _ in hits], ["c1"])

    def test_phrase_search_requires_consecutive_tokens(self):
        self.store.add_chunks(
            [
                _chunk(
                    "c_adj",
                    file_path="src/auth.py",
                    symbol_name="auth_flow",
                    raw_content="def auth_flow():\n    # error handling middleware\n    pass",
                ),
                _chunk(
                    "c_non_adj",
                    file_path="src/other.py",
                    symbol_name="other_flow",
                    raw_content="def other_flow():\n    # error recovery and handling\n    pass",
                ),
            ]
        )
        hits = self.store.search_bm25('"error handling"')
        self.assertEqual([cid for cid, _, _ in hits], ["c_adj"])
        self.assertEqual(hits[0][2], ["error", "handling"])

    def test_special_chars_unbalanced_quotes_and_fts5_operators_sanitize_safely(self):
        self.store.add_chunks(
            [
                _chunk(
                    "c_cpp",
                    file_path="src/vec.cpp",
                    symbol_name="std_vector_helper",
                    raw_content="std::vector<int> build(int count) { return {}; }",
                ),
                _chunk(
                    "c_ops",
                    file_path="src/logic.py",
                    symbol_name="boolean_logic",
                    raw_content="def boolean_logic():\n    # supports and or not near operators\n    return True",
                ),
            ]
        )

        # Punctuation and operators should never raise sqlite3.OperationalError
        for empty_query in ("", "   ", '""', "::()/-*^", '"::()/-"'):
            self.assertEqual(self.store.search_bm25(empty_query), [])

        cpp_hits = self.store.search_bm25("std::vector(int)")
        self.assertEqual(cpp_hits[0][0], "c_cpp")

        unbalanced_hits = self.store.search_bm25('"boolean logic')
        self.assertEqual(unbalanced_hits[0][0], "c_ops")

        op_hits = self.store.search_bm25("AND OR NOT NEAR")
        self.assertEqual(op_hits[0][0], "c_ops")

        path_punct_hits = self.store.search_bm25("src/vec.cpp -missing *")
        self.assertEqual(path_punct_hits[0][0], "c_cpp")

    def test_chunk_replacement_and_large_batched_deletions(self):
        # Replacement removes prior FTS5 row without leaving orphans
        self.store.add_chunks(
            [_chunk("dup_1", symbol_name="legacy_alpha", raw_content="def legacy_alpha(): pass")]
        )
        self.store.add_chunks(
            [
                _chunk("dup_1", symbol_name="intermediate_gamma", raw_content="def intermediate_gamma(): pass"),
                _chunk("dup_1", symbol_name="modern_beta", raw_content="def modern_beta(): pass"),
            ]
        )
        self.assertEqual(self.store.search_bm25("legacy_alpha"), [])
        self.assertEqual(self.store.search_bm25("intermediate_gamma"), [])
        self.assertEqual([cid for cid, _, _ in self.store.search_bm25("modern_beta")], ["dup_1"])
        self.assertEqual(self._query_db("SELECT COUNT(*) FROM chunks_fts")[0][0], 1)
        self.assertEqual(self._query_db("SELECT COUNT(*) FROM fts_chunk_map")[0][0], 1)

        # Batched deletion > 500 chunk IDs (e.g., 1,250 chunks total, delete 650 by file, then repo)
        bulk_chunks = [
            _chunk(
                f"bulk_{i}",
                repo_id="bulk-repo",
                file_path=f"src/mod_{i % 10}.py",
                symbol_name=f"fn_{i}",
                raw_content=f"def fn_{i}(): return {i}",
            )
            for i in range(1250)
        ]
        self.store.add_chunks(bulk_chunks)
        self.assertEqual(self._query_db("SELECT COUNT(*) FROM chunks_fts")[0][0], 1251)

        to_delete = [f"bulk_{i}" for i in range(650)]
        self.store.delete_file_chunks("bulk-repo", to_delete)
        self.assertEqual(self._query_db("SELECT COUNT(*) FROM chunks_fts")[0][0], 601)
        self.assertEqual(self._query_db("SELECT COUNT(*) FROM fts_chunk_map")[0][0], 601)
        self.assertEqual(self.store.search_bm25('"fn_10"'), [])
        self.assertEqual([cid for cid, _, _ in self.store.search_bm25('"fn_900"')], ["bulk_900"])

        self.store.delete_repo_chunks("bulk-repo")
        self.assertEqual(self._query_db("SELECT COUNT(*) FROM chunks_fts")[0][0], 1)
        self.assertEqual(self._query_db("SELECT COUNT(*) FROM fts_chunk_map")[0][0], 1)

    def test_field_weights_override_and_repo_filtering(self):
        self.assertEqual(FIELD_WEIGHTS["symbol"], 4.5)
        self.assertEqual(FIELD_WEIGHTS["path"], 3.0)

        # One chunk matches "deployment" in body/docstring, another matches in file path
        self.store.add_chunks(
            [
                _chunk(
                    "c_doc_match",
                    repo_id="repo-a",
                    file_path="src/helpers.py",
                    symbol_name="helper",
                    docstring="Helps with deployment orchestration",
                    raw_content="def helper(): return 'deployment'",
                ),
                _chunk(
                    "c_path_match",
                    repo_id="repo-b",
                    file_path="deploy/deployment/k8s.yaml",
                    symbol_name="manifest",
                    raw_content="kind: Service\nmetadata:\n  name: web",
                ),
                _chunk(
                    "c_sym_match",
                    repo_id="repo-a",
                    file_path="src/runner.py",
                    symbol_name="deployment",
                    raw_content="def deployment(): pass",
                ),
            ]
        )

        # Default weights prioritize symbol (4.5) over path (3.0)
        default_hits = self.store.search_bm25("deployment")
        self.assertEqual(default_hits[0][0], "c_sym_match")

        # Elevating path weight above symbol weight reverses top rank
        path_boosted_hits = self.store.search_bm25(
            "deployment", field_weights={"path": 20.0}
        )
        self.assertEqual(path_boosted_hits[0][0], "c_path_match")

        # Repo filtering restricts matches to selected repos
        repo_a_hits = self.store.search_bm25("deployment", repo_ids=["repo-a"])
        self.assertEqual(
            {cid for cid, _, _ in repo_a_hits},
            {"c_sym_match", "c_doc_match"},
        )
        self.assertEqual(self.store.search_bm25("deployment", limit=1).__len__(), 1)
        self.assertEqual(self.store.search_bm25("deployment", limit=0), [])


if __name__ == "__main__":
    unittest.main()
