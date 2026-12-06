"""
Unit tests for binary-quantized vector storage (float16 + 1-bit sign Hamming),
two-table SQLite schema, lazy Hamming cache, two-stage search, and chunks_v2 migration.
"""

import contextlib
import json
import math
import os
import random
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from src.indexer.embeddings import AdvancedSubwordNeuralEngine, BaseEmbeddingEngine
from src.indexer.vector_store import (
    VectorStore,
    bits_to_int,
    cosine_similarity,
    pack_f16,
    pack_sign_bits,
    unpack_f16,
)
from src.models.schema import ChunkType, CodeChunk


class FixedMapEmbeddingEngine(BaseEmbeddingEngine):
    """Deterministic test engine returning caller-controlled vectors."""

    def __init__(self, dim: int, vectors_by_marker=None, default_vec=None):
        self._dim = dim
        self.vectors_by_marker = vectors_by_marker or {}
        self.default_vec = default_vec if default_vec is not None else [0.1] * dim
        self.dimension_reads = 0
        self.encode_calls = 0

    @property
    def dimension(self) -> int:
        self.dimension_reads += 1
        return self._dim

    def encode_text(self, text: str, field_type: str = "general"):
        self.encode_calls += 1
        for marker, vec in self.vectors_by_marker.items():
            if marker in text:
                return list(vec)
        return list(self.default_vec)


def _make_chunk(
    chunk_id: str,
    repo_id: str = "repo-a",
    file_path: str = "src/app.py",
    symbol_name: str = "handler",
    raw_content: str = "def handler():\n    return 1",
) -> CodeChunk:
    return CodeChunk(
        chunk_id=chunk_id,
        repo_id=repo_id,
        file_path=file_path,
        language="python",
        start_line=1,
        end_line=5,
        raw_content=raw_content,
        enriched_content=f"// {repo_id} {file_path}\n{raw_content}",
        symbol_name=symbol_name,
        chunk_type=ChunkType.FUNCTION,
        parent_symbol=None,
        imports=["os", "sys"],
        docstring=f"Docstring for {symbol_name}",
    )


class TestVectorStoreQuantizedPhase1(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="test_vec_quant_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp_dir, ignore_errors=True))

    def test_float16_accuracy_and_clamping(self):
        rng = random.Random(42)
        for dim in (4, 10, 384):
            raw_a = [rng.uniform(-5.0, 5.0) for _ in range(dim)]
            raw_b = [rng.uniform(-5.0, 5.0) for _ in range(dim)]
            norm_a = math.sqrt(math.sumprod(raw_a, raw_a))
            norm_b = math.sqrt(math.sumprod(raw_b, raw_b))
            unit_a = [x / norm_a for x in raw_a]
            unit_b = [x / norm_b for x in raw_b]
            expected_cos = max(0.0, min(1.0, math.sumprod(unit_a, unit_b)))

            q_a = unpack_f16(pack_f16(raw_a))
            q_b = unpack_f16(pack_f16(raw_b))
            got_cos = cosine_similarity(q_a, q_b)
            self.assertLess(abs(got_cos - expected_cos), 1e-2)

        # Extreme values and zero vectors must pack/unpack safely without overflow
        huge = [1e10, -1e10, 0.0, 1e-12]
        packed_huge = pack_f16(huge)
        unpacked_huge = unpack_f16(packed_huge)
        self.assertEqual(len(unpacked_huge), 4)
        self.assertTrue(all(abs(v) <= 65504.0 for v in unpacked_huge))

        zero_packed = pack_f16([0.0, 0.0, 0.0, 0.0])
        self.assertEqual(unpack_f16(zero_packed), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(pack_f16([]), b"")
        self.assertEqual(unpack_f16(b""), ())

    def test_sign_bit_hamming_counts(self):
        v1 = [1.0, -0.5, 0.0, -2.0, 0.3, -0.1, 0.7, 0.9, 1.0, -1.0]
        v2 = [0.2, 0.5, -0.1, -0.2, 0.3, 0.4, -0.7, 0.9, -1.0, -1.0]
        # Mismatches at indices: 1 (- vs +), 2 (0.0>=0 vs -), 5 (- vs +), 6 (+ vs -), 8 (+ vs -) -> 5 mismatches
        b1 = pack_sign_bits(v1)
        b2 = pack_sign_bits(v2)
        self.assertEqual(len(b1), 2)  # ceil(10 / 8)
        self.assertEqual(len(b2), 2)
        i1 = bits_to_int(b1)
        i2 = bits_to_int(b2)
        self.assertEqual((i1 ^ i2).bit_count(), 5)
        self.assertEqual((i1 ^ i1).bit_count(), 0)
        self.assertEqual(bits_to_int(b""), 0)
        self.assertEqual(pack_sign_bits([]), b"")

    def test_schema_and_atomic_crud_and_body_vectors(self):
        engine = AdvancedSubwordNeuralEngine(dim=384)
        store = VectorStore(data_dir=self.tmp_dir, embedding_engine=engine)
        self.addCleanup(store.close)

        with contextlib.closing(sqlite3.connect(str(store.db_path))) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        self.assertIn("chunks_meta", tables)
        self.assertIn("chunk_vectors", tables)
        self.assertNotIn("chunks_v2", tables)

        chunks = [
            _make_chunk("c1", repo_id="repo-a", file_path="a.py", symbol_name="fn_a"),
            _make_chunk("c2", repo_id="repo-a", file_path="b.py", symbol_name="fn_b"),
            _make_chunk("c3", repo_id="repo-b", file_path="c.py", symbol_name="fn_c"),
        ]
        store.add_chunks(chunks)
        self.assertEqual(store.count_chunks(), 3)
        self.assertEqual(store.count_chunks("repo-a"), 2)
        self.assertEqual(sorted(store.list_indexed_repo_ids()), ["repo-a", "repo-b"])
        self.assertEqual(
            sorted(store.list_indexed_files()),
            [("repo-a", "a.py"), ("repo-a", "b.py"), ("repo-b", "c.py")],
        )

        body_vecs = store.get_body_vectors(["c1", "c1", "c3", "missing"])
        self.assertEqual(set(body_vecs.keys()), {"c1", "c3"})
        self.assertEqual(len(body_vecs["c1"]), 384)
        self.assertEqual(store.get_body_vectors([]), {})

        # Atomic delete_file_chunks removes from both tables
        deleted_ids = store.delete_file_chunks("repo-a", "a.py")
        self.assertEqual(deleted_ids, ["c1"])
        self.assertIsNone(store.get_chunk("c1"))
        self.assertEqual(store.get_body_vectors(["c1"]), {})
        self.assertEqual(store.count_chunks("repo-a"), 1)

        # Atomic delete_repo_chunks removes remaining repo-a rows from both tables
        store.delete_repo_chunks("repo-a")
        self.assertEqual(store.count_chunks("repo-a"), 0)
        self.assertEqual(store.list_indexed_repo_ids(), ["repo-b"])
        with contextlib.closing(sqlite3.connect(str(store.db_path))) as conn:
            meta_cnt = conn.execute("SELECT COUNT(*) FROM chunks_meta").fetchone()[0]
            vec_cnt = conn.execute("SELECT COUNT(*) FROM chunk_vectors").fetchone()[0]
        self.assertEqual((meta_cnt, vec_cnt), (1, 1))

    def test_get_body_vectors_over_sql_in_batch_boundary(self):
        engine = FixedMapEmbeddingEngine(dim=4, default_vec=[1.0, 0.0, 0.0, 0.0])
        store = VectorStore(data_dir=self.tmp_dir, embedding_engine=engine)
        self.addCleanup(store.close)

        chunks = [_make_chunk(f"c_{i}", file_path=f"f_{i}.py") for i in range(550)]
        store.add_chunks(chunks)
        vecs = store.get_body_vectors([c.chunk_id for c in chunks])
        self.assertEqual(len(vecs), 550)
        self.assertEqual(vecs["c_549"], (1.0, 0.0, 0.0, 0.0))

    def test_storage_footprint_reduction_over_5x_on_384d(self):
        rng = random.Random(123)
        dim = 384
        # Build 200 distinct 384-d dual vectors to measure pure vector payload footprint
        vectors = [
            (
                [rng.uniform(-1.0, 1.0) for _ in range(dim)],
                [rng.uniform(-1.0, 1.0) for _ in range(dim)],
            )
            for _ in range(200)
        ]

        json_db = Path(self.tmp_dir) / "json_vectors.db"
        quant_db = Path(self.tmp_dir) / "quant_vectors.db"

        with contextlib.closing(sqlite3.connect(str(json_db))) as conn:
            conn.execute(
                "CREATE TABLE legacy_vecs (chunk_id TEXT PRIMARY KEY, sig_json TEXT NOT NULL, body_json TEXT NOT NULL)"
            )
            conn.executemany(
                "INSERT INTO legacy_vecs VALUES (?, ?, ?)",
                [
                    (f"c_{i}", json.dumps(sig), json.dumps(body))
                    for i, (sig, body) in enumerate(vectors)
                ],
            )
            conn.commit()
            conn.execute("VACUUM")

        with contextlib.closing(sqlite3.connect(str(quant_db))) as conn:
            conn.execute(
                """
                CREATE TABLE chunk_vectors (
                    chunk_id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    sig_f16 BLOB NOT NULL,
                    body_f16 BLOB NOT NULL,
                    sig_bits BLOB NOT NULL,
                    body_bits BLOB NOT NULL
                )
                """
            )
            conn.executemany(
                "INSERT INTO chunk_vectors VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        f"c_{i}",
                        "repo-a",
                        dim,
                        pack_f16(sig),
                        pack_f16(body),
                        pack_sign_bits(sig),
                        pack_sign_bits(body),
                    )
                    for i, (sig, body) in enumerate(vectors)
                ],
            )
            conn.commit()
            conn.execute("VACUUM")

        ratio = os.path.getsize(json_db) / os.path.getsize(quant_db)
        self.assertGreater(ratio, 5.0)

        # Also verify end-to-end VectorStore vectors_v2.db vs monolithic chunks_v2 JSON DB
        e2e_engine = FixedMapEmbeddingEngine(dim=dim)
        vec_map = {f"sym_{i}": (vectors[i][0], vectors[i][1]) for i in range(200)}

        def _encode_map(text, field_type="general"):
            for i in range(200):
                if f"sym_{i}(" in text or f"symbol: sym_{i}\n" in text:
                    return vec_map[f"sym_{i}"][0 if field_type == "signature" else 1]
            return [0.1] * dim

        e2e_engine.encode_text = _encode_map
        quant_dir = tempfile.mkdtemp(prefix="test_vec_quant_db_")
        self.addCleanup(lambda: shutil.rmtree(quant_dir, ignore_errors=True))
        store = VectorStore(data_dir=quant_dir, embedding_engine=e2e_engine)
        self.addCleanup(store.close)
        chunks = [
            _make_chunk(
                f"c_{i}",
                file_path=f"src/mod_{i}.py",
                symbol_name=f"sym_{i}",
                raw_content=f"def sym_{i}():\n    return {i}",
            )
            for i in range(200)
        ]
        store.add_chunks(chunks)
        with contextlib.closing(sqlite3.connect(str(store.db_path))) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        legacy_full_db = Path(self.tmp_dir) / "legacy_full_v2.db"
        with contextlib.closing(sqlite3.connect(str(legacy_full_db))) as conn:
            conn.execute(
                """
                CREATE TABLE chunks_v2 (
                    chunk_id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    language TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    raw_content TEXT NOT NULL,
                    enriched_content TEXT NOT NULL,
                    symbol_name TEXT,
                    chunk_type TEXT NOT NULL,
                    parent_symbol TEXT,
                    imports_json TEXT,
                    docstring TEXT,
                    sig_embedding_json TEXT NOT NULL,
                    body_embedding_json TEXT NOT NULL
                )
                """
            )
            conn.executemany(
                "INSERT INTO chunks_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        ch.chunk_id,
                        ch.repo_id,
                        ch.file_path,
                        ch.language,
                        ch.start_line,
                        ch.end_line,
                        ch.raw_content,
                        ch.enriched_content,
                        ch.symbol_name,
                        ch.chunk_type.value,
                        ch.parent_symbol,
                        json.dumps(ch.imports),
                        ch.docstring,
                        json.dumps(vec_map[ch.symbol_name][0]),
                        json.dumps(vec_map[ch.symbol_name][1]),
                    )
                    for ch in chunks
                ],
            )
            conn.commit()
            conn.execute("VACUUM")

        full_ratio = os.path.getsize(legacy_full_db) / os.path.getsize(store.db_path)
        self.assertGreater(full_ratio, 5.0)


class TestVectorStoreQuantizedPhase2(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="test_vec_quant_p2_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp_dir, ignore_errors=True))

    def test_lazy_startup_no_cache_or_dimension_probe(self):
        engine = FixedMapEmbeddingEngine(dim=16)
        provider_calls = 0

        def provider():
            nonlocal provider_calls
            provider_calls += 1
            return 16

        store = VectorStore(
            data_dir=self.tmp_dir,
            embedding_engine=engine,
            dimension_provider=provider,
        )
        self.addCleanup(store.close)

        self.assertIsNone(store._hamming_entries)
        self.assertIsNone(store._cache_data_version)
        self.assertIsNone(store._cache_conn)
        self.assertEqual(engine.dimension_reads, 0)
        self.assertEqual(engine.encode_calls, 0)
        self.assertEqual(provider_calls, 0)

        # Populates cache lazily only on first search_vector
        self.assertEqual(store.search_vector("anything"), [])
        self.assertIsNotNone(store._hamming_entries)
        self.assertIsNotNone(store._cache_conn)

    def test_two_stage_hamming_recall_over_400_vectors_and_no_extra_meta_reads(self):
        rng = random.Random(77)
        dim = 64
        # Build >400 background vectors mostly pointing opposite/orthogonal to target query
        target_vec = [1.0 if i < 16 else -0.5 for i in range(dim)]
        near_vec = [1.0 if i < 15 else -0.5 for i in range(dim)]
        noise_vecs = {}
        for i in range(420):
            # Negatively or weakly correlated vectors
            v = [-1.0 if j < 16 else rng.uniform(-0.4, 0.4) for j in range(dim)]
            noise_vecs[f"noise_{i}"] = v

        class RecallEngine(BaseEmbeddingEngine):
            dimension = dim

            def encode_text(self, text: str, field_type: str = "general"):
                if "QUERY_TARGET" in text:
                    return list(target_vec)
                if "target_exact" in text:
                    return list(target_vec)
                if "target_near" in text:
                    return list(near_vec)
                for i in range(420):
                    key = f"noise_{i}"
                    if f"symbol: {key}\n" in text or f"def {key}(" in text:
                        return list(noise_vecs[key])
                return [0.0] * dim

        store = VectorStore(data_dir=self.tmp_dir, embedding_engine=RecallEngine())
        self.addCleanup(store.close)

        chunks = [
            _make_chunk(
                f"c_noise_{i}",
                file_path=f"src/n_{i}.py",
                symbol_name=f"noise_{i}",
                raw_content=f"def noise_{i}(): pass",
            )
            for i in range(420)
        ]
        chunks.append(
            _make_chunk(
                "c_target_near",
                file_path="src/near.py",
                symbol_name="target_near",
                raw_content="def target_near(): pass",
            )
        )
        chunks.append(
            _make_chunk(
                "c_target_exact",
                file_path="src/exact.py",
                symbol_name="target_exact",
                raw_content="def target_exact(): pass",
            )
        )
        store.add_chunks(chunks)

        # Corrupt a non-winning candidate's imports_json directly in chunks_meta:
        # Stage 2 must hydrate chunks_meta strictly for final limit=2 IDs, never touching noise rows.
        with contextlib.closing(sqlite3.connect(str(store.db_path))) as conn:
            conn.execute(
                "UPDATE chunks_meta SET imports_json = '{INVALID_JSON' WHERE chunk_id = 'c_noise_0'"
            )
            conn.commit()

        results = store.search_vector("QUERY_TARGET", limit=2)
        self.assertEqual([c.chunk_id for c, _ in results], ["c_target_exact", "c_target_near"])
        self.assertGreater(results[0][1], results[1][1])
        self.assertAlmostEqual(results[0][1], 1.0, places=2)

    def test_reembed_repo_dimension_4_to_8_invalidates_cache(self):
        old_engine = FixedMapEmbeddingEngine(dim=4, default_vec=[0.25, 0.25, 0.25, 0.25])
        store = VectorStore(data_dir=self.tmp_dir, embedding_engine=old_engine)
        self.addCleanup(store.close)

        store.add_chunks([_make_chunk("c1", repo_id="repo-a"), _make_chunk("c2", repo_id="repo-a")])
        res_4 = store.search_vector("query", limit=5)
        self.assertEqual(len(res_4), 2)
        self.assertAlmostEqual(res_4[0][1], 1.0, places=2)
        self.assertEqual(store._hamming_entries[0][2], 4)

        new_engine = FixedMapEmbeddingEngine(dim=8, default_vec=[0.75] * 8)
        store.embedding_engine = new_engine
        info = store.reembed_repo("repo-a")
        self.assertEqual(info["dimension"], 8)
        self.assertEqual(info["chunks"], 2)
        self.assertIsNone(store._hamming_entries)

        res_8 = store.search_vector("query", limit=5)
        self.assertEqual(len(res_8), 2)
        self.assertAlmostEqual(res_8[0][1], 1.0, places=2)
        self.assertEqual(store._hamming_entries[0][2], 8)

    def test_external_connection_data_version_invalidation(self):
        engine = FixedMapEmbeddingEngine(
            dim=4,
            vectors_by_marker={"MATCH": [1.0, 0.0, 0.0, 0.0]},
            default_vec=[0.0, 1.0, 0.0, 0.0],
        )
        store = VectorStore(data_dir=self.tmp_dir, embedding_engine=engine)
        self.addCleanup(store.close)

        store.add_chunks([_make_chunk("c_old", symbol_name="other")])
        # Populate lazy cache with initial state
        self.assertEqual(store.search_vector("MATCH", limit=5), [])
        initial_dv = store._cache_data_version

        # Simulate external process writing directly to vectors_v2.db
        ext_chunk = _make_chunk("c_external", symbol_name="external_match")
        with contextlib.closing(sqlite3.connect(str(store.db_path), timeout=30.0)) as ext_conn:
            ext_conn.execute("PRAGMA busy_timeout=30000;")
            ext_conn.execute(
                """
                INSERT INTO chunks_meta (
                    chunk_id, repo_id, file_path, language, start_line, end_line,
                    raw_content, enriched_content, symbol_name, chunk_type,
                    parent_symbol, imports_json, docstring
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ext_chunk.chunk_id,
                    ext_chunk.repo_id,
                    ext_chunk.file_path,
                    ext_chunk.language,
                    ext_chunk.start_line,
                    ext_chunk.end_line,
                    ext_chunk.raw_content,
                    ext_chunk.enriched_content,
                    ext_chunk.symbol_name,
                    ext_chunk.chunk_type.value,
                    ext_chunk.parent_symbol,
                    json.dumps(ext_chunk.imports),
                    ext_chunk.docstring,
                ),
            )
            match_vec = [1.0, 0.0, 0.0, 0.0]
            ext_conn.execute(
                "INSERT INTO chunk_vectors (chunk_id, repo_id, dim, sig_f16, body_f16, sig_bits, body_bits) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    ext_chunk.chunk_id,
                    ext_chunk.repo_id,
                    4,
                    pack_f16(match_vec),
                    pack_f16(match_vec),
                    pack_sign_bits(match_vec),
                    pack_sign_bits(match_vec),
                ),
            )
            ext_conn.commit()

        hits = store.search_vector("MATCH", limit=5)
        self.assertEqual([c.chunk_id for c, _ in hits], ["c_external"])
        self.assertNotEqual(store._cache_data_version, initial_dv)

    def test_concurrent_search_and_writes_are_thread_safe(self):
        engine = AdvancedSubwordNeuralEngine(dim=64)
        store = VectorStore(data_dir=self.tmp_dir, embedding_engine=engine)
        self.addCleanup(store.close)
        store.add_chunks(
            [_make_chunk(f"init_{i}", symbol_name=f"auth_token_{i}") for i in range(10)]
        )

        errors = []
        barrier = threading.Barrier(4)

        def reader():
            try:
                barrier.wait(timeout=5)
                for _ in range(10):
                    store.search_vector("auth token", limit=5)
            except Exception as exc:
                errors.append(exc)

        def writer():
            try:
                barrier.wait(timeout=5)
                for i in range(5):
                    store.add_chunks(
                        [_make_chunk(f"dyn_{i}", symbol_name=f"auth_token_dyn_{i}")]
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=reader) for _ in range(3)] + [
            threading.Thread(target=writer)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])

    def test_optional_numpy_dot_branch_with_mock(self):
        engine = FixedMapEmbeddingEngine(
            dim=4,
            vectors_by_marker={"MATCH": [1.0, 0.0, 0.0, 0.0]},
            default_vec=[1.0, 0.0, 0.0, 0.0],
        )
        store = VectorStore(data_dir=self.tmp_dir, embedding_engine=engine)
        self.addCleanup(store.close)
        store.add_chunks([_make_chunk("c1")])

        fake_np = type("FakeNP", (), {})()
        fake_np.float32 = "float32"

        class FakeArr:
            def __init__(self, vals):
                self.vals = vals

            def astype(self, dtype):
                return self

        fake_np.asarray = lambda seq, dtype=None: FakeArr(tuple(seq))
        fake_np.frombuffer = lambda blob, dtype=None: FakeArr(unpack_f16(blob))
        fake_np.dot = lambda a, b: math.sumprod(a.vals, b.vals)

        with patch("src.indexer.vector_store._np", fake_np):
            hits = store.search_vector("MATCH", limit=5)
        self.assertEqual(len(hits), 1)
        self.assertAlmostEqual(hits[0][1], 1.0, places=2)


class TestVectorStoreQuantizedPhase3(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="test_vec_quant_p3_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp_dir, ignore_errors=True))

    def _create_legacy_db(self, rows):
        db_path = Path(self.tmp_dir) / "vectors_v2.db"
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE chunks_v2 (
                    chunk_id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    language TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    raw_content TEXT NOT NULL,
                    enriched_content TEXT NOT NULL,
                    symbol_name TEXT,
                    chunk_type TEXT NOT NULL,
                    parent_symbol TEXT,
                    imports_json TEXT,
                    docstring TEXT,
                    sig_embedding_json TEXT NOT NULL,
                    body_embedding_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX idx_chunks_v2_repo ON chunks_v2(repo_id)"
            )
            conn.executemany(
                "INSERT INTO chunks_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return db_path

    def test_automatic_chunks_v2_migration_across_batch_boundary_and_vacuum(self):
        rng = random.Random(99)
        dim = 384
        target_vec = [1.0 if i < 64 else -0.5 for i in range(dim)]
        rows = []
        total_rows = 505  # crosses default batch_size=500 boundary
        for i in range(total_rows):
            if i == 503:
                sig_vec = list(target_vec)
                body_vec = list(target_vec)
            else:
                sig_vec = [rng.uniform(-1.0, 1.0) for _ in range(dim)]
                body_vec = [rng.uniform(-1.0, 1.0) for _ in range(dim)]
            rows.append(
                (
                    f"legacy_{i}",
                    "repo-legacy" if i % 2 == 0 else "repo-other",
                    f"src/file_{i}.py",
                    "python",
                    1,
                    10,
                    f"def fn_{i}():\n    return {i}",
                    f"// repo\ndef fn_{i}():\n    return {i}",
                    f"fn_{i}",
                    "function",
                    None,
                    json.dumps(["os"]),
                    f"Doc {i}",
                    json.dumps(sig_vec),
                    json.dumps(body_vec),
                )
            )

        db_path = self._create_legacy_db(rows)
        size_before = os.path.getsize(db_path)

        engine = FixedMapEmbeddingEngine(
            dim=dim,
            vectors_by_marker={"FIND_LEGACY_503": target_vec},
            default_vec=[0.0] * dim,
        )
        store = VectorStore(data_dir=self.tmp_dir, embedding_engine=engine)
        self.addCleanup(store.close)

        # Migration must never call embedding_engine.encode_text
        self.assertEqual(engine.encode_calls, 0)

        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            meta_count = conn.execute("SELECT COUNT(*) FROM chunks_meta").fetchone()[0]
            vec_count = conn.execute("SELECT COUNT(*) FROM chunk_vectors").fetchone()[0]

        size_after = os.path.getsize(db_path)
        self.assertNotIn("chunks_v2", tables)
        self.assertIn("chunks_meta", tables)
        self.assertIn("chunk_vectors", tables)
        self.assertEqual(meta_count, total_rows)
        self.assertEqual(vec_count, total_rows)
        self.assertLess(size_after, size_before / 4)

        self.assertEqual(store.count_chunks(), total_rows)
        chunk_503 = store.get_chunk("legacy_503")
        self.assertIsNotNone(chunk_503)
        self.assertEqual(chunk_503.symbol_name, "fn_503")
        self.assertEqual(sorted(store.list_indexed_repo_ids()), ["repo-legacy", "repo-other"])

        hits = store.search_vector("FIND_LEGACY_503", limit=3)
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0][0].chunk_id, "legacy_503")
        self.assertAlmostEqual(hits[0][1], 1.0, places=2)

    def test_explicit_multi_batch_migration_and_absent_noop(self):
        # Create fresh store first, then inject legacy chunks_v2 to exercise explicit batch_size=3
        engine = FixedMapEmbeddingEngine(dim=4, default_vec=[1.0, 0.0, 0.0, 0.0])
        store = VectorStore(data_dir=self.tmp_dir, embedding_engine=engine)
        self.addCleanup(store.close)

        # No-op when chunks_v2 is absent
        self.assertEqual(store.migrate_from_v2(batch_size=3), 0)

        with contextlib.closing(sqlite3.connect(str(store.db_path))) as conn:
            conn.execute(
                """
                CREATE TABLE chunks_v2 (
                    chunk_id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    language TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    raw_content TEXT NOT NULL,
                    enriched_content TEXT NOT NULL,
                    symbol_name TEXT,
                    chunk_type TEXT NOT NULL,
                    parent_symbol TEXT,
                    imports_json TEXT,
                    docstring TEXT,
                    sig_embedding_json TEXT NOT NULL,
                    body_embedding_json TEXT NOT NULL
                )
                """
            )
            legacy_rows = [
                (
                    f"m_{i}",
                    "repo-m",
                    f"src/m_{i}.py",
                    "python",
                    1,
                    2,
                    f"def m_{i}(): pass",
                    f"def m_{i}(): pass",
                    f"m_{i}",
                    "function",
                    None,
                    "[]",
                    None,
                    json.dumps([1.0, 0.0, 0.0, 0.0]),
                    json.dumps([1.0, 0.0, 0.0, 0.0]),
                )
                for i in range(7)
            ]
            conn.executemany(
                "INSERT INTO chunks_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                legacy_rows,
            )
            conn.commit()

        migrated = store.migrate_from_v2(batch_size=3)
        self.assertEqual(migrated, 7)
        self.assertEqual(store.count_chunks("repo-m"), 7)
        self.assertEqual(store.migrate_from_v2(batch_size=3), 0)

        # Re-initializing on already-migrated DB skips migrate_from_v2 entirely
        with patch.object(VectorStore, "migrate_from_v2", side_effect=AssertionError("must not run")) as _:
            reopened = VectorStore(data_dir=self.tmp_dir, embedding_engine=engine)
            reopened.close()

    def test_service_shutdown_closes_vector_store_cache_conn(self):
        from src.service import MultiRepoRAGService

        svc = MultiRepoRAGService(data_dir=self.tmp_dir, keep_alive="0")
        self.addCleanup(svc.shutdown)
        svc.vector_store.embedding_engine = FixedMapEmbeddingEngine(
            dim=4, default_vec=[1.0, 0.0, 0.0, 0.0]
        )
        svc.vector_store.add_chunks([_make_chunk("s1")])
        self.assertEqual(len(svc.vector_store.search_vector("q", limit=5)), 1)
        self.assertIsNotNone(svc.vector_store._cache_conn)
        svc.shutdown()
        self.assertIsNone(svc.vector_store._cache_conn)

    def test_search_vector_uses_encode_query_dual_and_supports_stub_and_magicmock(self):
        from unittest.mock import MagicMock
        from src.indexer.embeddings import OllamaEmbeddingEngine

        # 1. Real OllamaEmbeddingEngine uses encode_query_dual (1 HTTP batch + LRU cache hit)
        sent = []

        def fake_urlopen(req, timeout=30):
            payload = json.loads(req.data.decode("utf-8"))
            sent.append(payload)
            count = len(payload["input"]) if isinstance(payload["input"], list) else 1
            resp = MagicMock()
            resp.read.return_value = json.dumps(
                {"embeddings": [[0.5] * 8 for _ in range(count)]}
            ).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        ollama = OllamaEmbeddingEngine(model="qwen3-embedding:0.6b")
        ollama_dir = tempfile.mkdtemp(prefix="test_vec_ollama_")
        self.addCleanup(lambda: shutil.rmtree(ollama_dir, ignore_errors=True))
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            store = VectorStore(data_dir=ollama_dir, embedding_engine=ollama)
            self.addCleanup(store.close)
            store.add_chunks([_make_chunk("q1")])
            self.assertEqual(len(sent), 2)  # 1 sig batch + 1 body batch

            sent.clear()
            hits_1 = store.search_vector("find handler", limit=3)
            self.assertEqual(len(hits_1), 1)
            self.assertEqual(len(sent), 1)
            self.assertEqual(len(sent[0]["input"]), 2)
            self.assertIn("function signatures", sent[0]["input"][0])
            self.assertIn("implementations and logic", sent[0]["input"][1])

            hits_2 = store.search_vector("find handler", limit=3)
            self.assertEqual(len(hits_2), 1)
            self.assertEqual(len(sent), 1)  # LRU cache hit

        # 2. StubVectorEngine without encode_batch / encode_query_dual works cleanly
        class MinimalStub:
            dimension = 4

            def __init__(self):
                self.calls = 0

            def encode_text(self, text, field_type="general"):
                self.calls += 1
                return [0.5, 0.5, 0.5, 0.5]

        stub_dir = tempfile.mkdtemp(prefix="test_vec_stub_")
        self.addCleanup(lambda: shutil.rmtree(stub_dir, ignore_errors=True))
        stub = MinimalStub()
        stub_store = VectorStore(data_dir=stub_dir, embedding_engine=stub)
        self.addCleanup(stub_store.close)
        stub_store.add_chunks([_make_chunk("s1")])
        self.assertEqual(len(stub_store.search_vector("handler", limit=3)), 1)
        self.assertEqual(stub.calls, 4)

        # 3. Unrestricted MagicMock with only encode_text.side_effect works cleanly
        mock_dir = tempfile.mkdtemp(prefix="test_vec_mock_")
        self.addCleanup(lambda: shutil.rmtree(mock_dir, ignore_errors=True))
        mock_engine = MagicMock()
        mock_engine.dimension = 4
        mock_calls = []

        def fake_encode(text, field_type="general"):
            mock_calls.append(field_type)
            return [0.5, 0.5, 0.5, 0.5]

        mock_engine.encode_text.side_effect = fake_encode
        mock_store = VectorStore(data_dir=mock_dir, embedding_engine=mock_engine)
        self.addCleanup(mock_store.close)
        mock_store.add_chunks([_make_chunk("m1")])
        self.assertEqual(len(mock_store.search_vector("handler", limit=3)), 1)
        mock_store.reembed_repo("repo-a")
        self.assertEqual(mock_calls, ["signature", "body", "signature", "body", "signature", "body"])

    def test_add_chunks_and_reembed_batching_strict_and_dimension_guards(self):
        from unittest.mock import MagicMock
        from src.indexer.embeddings import OllamaEmbeddingEngine

        class BatchSpyEngine(BaseEmbeddingEngine):
            def __init__(self, dim=8):
                self._dim = dim
                self.batch_sizes = []
                self.strict_flags = []

            @property
            def dimension(self) -> int:
                return self._dim

            def encode_text(self, text: str, field_type: str = "general"):
                return [0.25] * self._dim

            def encode_batch(self, texts, field_type="general", strict=False):
                self.batch_sizes.append((field_type, len(texts)))
                self.strict_flags.append(strict)
                return [[0.25] * self._dim for _ in texts]

        spy = BatchSpyEngine(dim=8)
        store = VectorStore(data_dir=self.tmp_dir, embedding_engine=spy)
        self.addCleanup(store.close)

        chunks = [_make_chunk(f"b_{i}", repo_id="repo-a") for i in range(130)]
        store.add_chunks(chunks, batch_size=64)
        self.assertEqual(
            spy.batch_sizes,
            [
                ("signature", 64),
                ("body", 64),
                ("signature", 64),
                ("body", 64),
                ("signature", 2),
                ("body", 2),
            ],
        )
        self.assertEqual(store.count_chunks("repo-a"), 130)

        spy.batch_sizes.clear()
        res = store.reembed_repo("repo-a", batch_size=64)
        self.assertEqual(res["chunks"], 130)
        self.assertEqual(
            spy.batch_sizes,
            [
                ("signature", 64),
                ("body", 64),
                ("signature", 64),
                ("body", 64),
                ("signature", 2),
                ("body", 2),
            ],
        )

        # Mixed-dimension or empty vectors reject BEFORE SQLite commit
        class BrokenBatchEngine(BaseEmbeddingEngine):
            dimension = 8

            def __init__(self, mode):
                self.mode = mode
                self.calls = 0

            def encode_text(self, text: str, field_type: str = "general"):
                return [0.1] * 8

            def encode_batch(self, texts, field_type="general", strict=False):
                self.calls += 1
                if self.mode == "empty":
                    return [[] for _ in texts]
                if self.mode == "sig_body_mismatch":
                    dim = 8 if field_type == "signature" else 4
                    return [[0.1] * dim for _ in texts]
                if self.mode == "cross_batch_mismatch":
                    dim = 8 if self.calls <= 2 else 4
                    return [[0.1] * dim for _ in texts]
                return [[0.1] * 8 for _ in texts]

        for mode in ("empty", "sig_body_mismatch", "cross_batch_mismatch"):
            with self.subTest(mode=mode):
                bad_dir = tempfile.mkdtemp(prefix=f"test_vec_bad_{mode}_")
                self.addCleanup(lambda d=bad_dir: shutil.rmtree(d, ignore_errors=True))
                bad_store = VectorStore(data_dir=bad_dir, embedding_engine=BatchSpyEngine(dim=8))
                self.addCleanup(bad_store.close)
                bad_store.add_chunks(
                    [
                        _make_chunk("orig_0", repo_id="repo-bad"),
                        _make_chunk("orig_1", repo_id="repo-bad"),
                    ]
                )
                bad_store.embedding_engine = BrokenBatchEngine(mode)

                with self.assertRaises(RuntimeError):
                    bad_store.add_chunks(
                        [_make_chunk(f"new_{i}", repo_id="repo-bad") for i in range(4)],
                        batch_size=2,
                    )
                self.assertEqual(bad_store.count_chunks("repo-bad"), 2)
                self.assertIsNone(bad_store.get_chunk("new_0"))

                bad_store.embedding_engine = BrokenBatchEngine(mode)
                with self.assertRaises(RuntimeError):
                    bad_store.reembed_repo("repo-bad", batch_size=1)
                with contextlib.closing(sqlite3.connect(str(bad_store.db_path))) as conn:
                    dims = conn.execute(
                        "SELECT DISTINCT dim FROM chunk_vectors WHERE repo_id = 'repo-bad'"
                    ).fetchall()
                self.assertEqual(dims, [(8,)])

        # Scoped repo dimension check: repo-a at 2560 does not block repo-b at 1024,
        # while adding offline to repo-a raises RuntimeError via strict=True.
        scoped_dir = tempfile.mkdtemp(prefix="test_vec_scoped_")
        self.addCleanup(lambda: shutil.rmtree(scoped_dir, ignore_errors=True))
        prov_dim = {"val": None}
        ollama = OllamaEmbeddingEngine(model="qwen3-embedding:4b")
        scoped_store = VectorStore(
            data_dir=scoped_dir,
            embedding_engine=ollama,
            dimension_provider=lambda: prov_dim["val"],
        )
        self.addCleanup(scoped_store.close)

        def resp_2560(req, timeout=30):
            payload = json.loads(req.data.decode("utf-8"))
            resp = MagicMock()
            resp.read.return_value = json.dumps(
                {"embeddings": [[0.1] * 2560 for _ in payload["input"]]}
            ).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        with patch("urllib.request.urlopen", side_effect=resp_2560):
            scoped_store.add_chunks([_make_chunk("r_a_1", repo_id="repo-a")])

        # Fresh engine switched to 0.6b (1024) can index repo-b while repo-a still holds 2560
        ollama_new = OllamaEmbeddingEngine(model="qwen3-embedding:0.6b")
        scoped_store.embedding_engine = ollama_new

        def resp_1024(req, timeout=30):
            payload = json.loads(req.data.decode("utf-8"))
            resp = MagicMock()
            resp.read.return_value = json.dumps(
                {"embeddings": [[0.2] * 1024 for _ in payload["input"]]}
            ).encode("utf-8")
            ctx = MagicMock()
            ctx.__enter__.return_value = resp
            return ctx

        with patch("urllib.request.urlopen", side_effect=resp_1024):
            scoped_store.add_chunks([_make_chunk("r_b_1", repo_id="repo-b")])
        self.assertEqual(scoped_store.count_chunks("repo-b"), 1)

        # Fresh unprobed engine trying to add to repo-a (which has 2560) while offline must raise RuntimeError
        ollama_offline = OllamaEmbeddingEngine(model="qwen3-embedding:0.6b")
        scoped_store.embedding_engine = ollama_offline
        with patch("urllib.request.urlopen", side_effect=ConnectionRefusedError(61, "refused")):
            with self.assertRaises(RuntimeError):
                scoped_store.add_chunks([_make_chunk("r_a_2", repo_id="repo-a")])
        self.assertEqual(scoped_store.count_chunks("repo-a"), 1)



