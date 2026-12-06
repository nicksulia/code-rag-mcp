"""
Unit tests for RetrievalSessionStore (LRU/TTL/content-hash invalidation) and MMR selection.
"""

import json
import tempfile
import unittest
from pathlib import Path

from src.models.schema import ChunkType, CodeChunk, SearchResult
from src.retriever.session_state import RetrievalSessionStore, mmr_select
from src.service import MultiRepoRAGService


def _make_result(chunk_id: str, score: float, raw: str = "def fn(): pass", file_path: str = "src/a.py") -> SearchResult:
    return SearchResult(
        chunk=CodeChunk(
            chunk_id=chunk_id,
            repo_id="repo-a",
            file_path=file_path,
            language="python",
            start_line=1,
            end_line=5,
            raw_content=raw,
            enriched_content=raw,
            symbol_name=f"sym_{chunk_id}",
            chunk_type=ChunkType.FUNCTION,
        ),
        score=score,
    )


class TestSessionStateAndMMR(unittest.TestCase):
    def test_session_store_lru_eviction_at_128(self):
        now = [1000.0]
        store = RetrievalSessionStore(max_sessions=128, ttl_seconds=1800.0, clock=lambda: now[0])

        for i in range(128):
            store.mark_seen(f"s_{i}", [("c1", "code_v1")])
        self.assertEqual(len(store), 128)

        # Touch s_0 so s_1 becomes least-recently-used
        self.assertTrue(store.is_seen("s_0", "c1", "code_v1"))

        # Inserting s_128 evicts s_1 while retaining s_0
        store.mark_seen("s_128", [("c1", "code_v1")])
        self.assertEqual(len(store), 128)
        self.assertTrue(store.is_seen("s_0", "c1", "code_v1"))
        self.assertFalse(store.is_seen("s_1", "c1", "code_v1"))
        self.assertTrue(store.is_seen("s_128", "c1", "code_v1"))

    def test_session_store_ttl_expiration_and_content_hash_invalidation(self):
        now = [100.0]
        store = RetrievalSessionStore(max_sessions=128, ttl_seconds=1800.0, clock=lambda: now[0])

        store.mark_seen("sess-a", [("c1", "def f(): return 1")])
        self.assertTrue(store.is_seen("sess-a", "c1", "def f(): return 1"))

        # Modified chunk content invalidates seen status immediately
        self.assertFalse(store.is_seen("sess-a", "c1", "def f(): return 2"))

        # Advance 1801 seconds -> session expires
        now[0] += 1801.0
        self.assertFalse(store.is_seen("sess-a", "c1", "def f(): return 1"))
        self.assertEqual(len(store), 0)

    def test_mmr_select_diversifies_near_duplicates_and_falls_back_when_vectors_absent(self):
        r1 = _make_result("c1", 0.90, file_path="src/auth_a.py")
        r2 = _make_result("c2", 0.89, file_path="src/auth_dup.py")
        r3 = _make_result("c3", 0.80, file_path="src/tokens.py")

        vectors = {
            "c1": (1.0, 0.0, 0.0),
            "c2": (0.99, 0.14, 0.0),  # near-duplicate of c1
            "c3": (0.0, 1.0, 0.0),    # orthogonal distinct chunk
        }
        selected = mmr_select([r1, r2, r3], vectors, top_k=2, lambda_param=0.75)
        self.assertEqual([r.chunk.chunk_id for r in selected], ["c1", "c3"])

        # Missing vectors gracefully preserve baseline relevance order
        fallback = mmr_select([r1, r2, r3], {}, top_k=2, lambda_param=0.75)
        self.assertEqual([r.chunk.chunk_id for r in fallback], ["c1", "c2"])

    def test_service_search_baseline_parity_session_backfill_mmr_and_budget(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            repo_dir = Path(tmp_dir) / "repo"
            repo_dir.mkdir()
            for idx in range(5):
                (repo_dir / f"mod_{idx}.py").write_text(
                    f"def process_invoice_{idx}(invoice_id: str):\n"
                    f"    # invoice payment processing step {idx}\n"
                    f"    return f'invoice:{{invoice_id}}:{idx}'\n",
                    encoding="utf-8",
                )

            svc = MultiRepoRAGService(
                data_dir=str(data_dir),
                embedding_provider="subword",
                allow_multi_instance=True,
            )
            self.addCleanup(svc.shutdown)
            svc.add_repository("billing", "Billing", "local", str(repo_dir), auto_sync=True)

            # Baseline parity: omitting optional params calls retriever once with top_k=2
            seen_pools = []
            orig_search = svc.retriever.search

            def spy_search(*args, **kwargs):
                seen_pools.append(kwargs.get("top_k"))
                return orig_search(*args, **kwargs)

            svc.retriever.search = spy_search
            base_res = svc.search("invoice payment", top_k=2)
            self.assertEqual(seen_pools, [2])
            self.assertEqual(len(base_res), 2)
            self.assertFalse(any(r.already_seen_in_session for r in base_res))
            d0 = base_res[0].to_dict()
            self.assertNotIn("enriched_content", d0["chunk"])
            self.assertIn("raw_content", d0["chunk"])
            # CodeChunk.to_dict() retains enriched_content untouched
            self.assertIn("enriched_content", base_res[0].chunk.to_dict())

            # Session call 1: top_k=2 -> delivers 2 unseen full chunks
            s_res_1 = svc.search("invoice payment", top_k=2, session_id="sess-1")
            self.assertEqual(len(s_res_1), 2)
            first_ids = [r.chunk.chunk_id for r in s_res_1]
            self.assertFalse(any(r.already_seen_in_session for r in s_res_1))

            # Session call 2 with top_k=3: previously delivered hits are compact stubs, remaining slot backfilled
            s_res_2 = svc.search("invoice payment", top_k=3, session_id="sess-1")
            self.assertEqual(len(s_res_2), 3)
            stubs = [r for r in s_res_2 if r.already_seen_in_session]
            fresh = [r for r in s_res_2 if not r.already_seen_in_session]
            self.assertGreaterEqual(len(stubs), 1)
            self.assertGreaterEqual(len(fresh), 1)
            self.assertTrue(all(r.chunk.chunk_id not in first_ids for r in fresh))

            stub_dict = stubs[0].to_dict()
            self.assertTrue(stub_dict["already_seen_in_session"])
            self.assertNotIn("raw_content", stub_dict["chunk"])
            self.assertIn("symbol_name", stub_dict["chunk"])

            # Edit function body in first_ids[0] and re-sync -> invalidated so next search serves full chunk again
            edited_file = repo_dir / Path(s_res_1[0].chunk.file_path)
            edited_file.write_text(
                edited_file.read_text(encoding="utf-8").replace(
                    "# invoice payment processing step",
                    "# modified invoice payment processing step",
                ),
                encoding="utf-8",
            )
            svc.sync_repository("billing")
            s_res_3 = svc.search("invoice payment", top_k=5, session_id="sess-1")
            refreshed = [
                r for r in s_res_3 if r.chunk.file_path == s_res_1[0].chunk.file_path
            ]
            self.assertEqual(len(refreshed), 1)
            self.assertFalse(refreshed[0].already_seen_in_session)

            # Diversify + token_budget bounds output cleanly
            div_res = svc.search("invoice payment", top_k=4, diversify=True, token_budget=250)
            self.assertGreaterEqual(len(div_res), 1)
            serialized = json.dumps([r.to_dict() for r in div_res], separators=(",", ":"))
            self.assertLessEqual(len(serialized), 250 * 4)
