"""
Unit tests for MultiRepoRAGService provider isolation, multi-backend reranker wiring,
provenance switching, orphaned legacy v1 artifact cleanup, and dead ast_chunker removal.
"""

import importlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.indexer.embeddings import (
    AdvancedSubwordNeuralEngine,
    DEFAULT_OLLAMA_EMBEDDING_MODEL,
    DEFAULT_OMLX_EMBEDDING_MODEL,
    OMLXEmbeddingEngine,
    OllamaEmbeddingEngine,
    UnslothEmbeddingEngine,
)
from src.indexer.lexical_store import BM25LexicalStore
from src.indexer.vector_store import VectorStore
from src.models.schema import ChunkType, CodeChunk
from src.parser import ASTChunker, LangChainCodeChunker
from src.retriever.reranker import (
    OMLXCrossEncoderReranker,
    OllamaCrossEncoderReranker,
    OnnxCpuCrossEncoderReranker,
)
from src.service import (
    PROJECT_ROOT,
    MultiRepoRAGService,
    find_legacy_v1_artifacts,
)


def _sample_chunk(repo_id: str, chunk_id: str = "c1") -> CodeChunk:
    return CodeChunk(
        chunk_id=chunk_id,
        repo_id=repo_id,
        file_path="src/app.py",
        language="python",
        start_line=1,
        end_line=2,
        raw_content="def run():\n    return 1",
        enriched_content="def run():\n    return 1",
        symbol_name="run",
        chunk_type=ChunkType.FUNCTION,
        parent_symbol=None,
        imports=[],
        docstring=None,
    )


class TestServiceProviderIsolationAndRerankerWiring(unittest.TestCase):
    def _make_service(self, data_dir: str, **kwargs) -> MultiRepoRAGService:
        svc = MultiRepoRAGService(data_dir=data_dir, keep_alive="0", **kwargs)
        self.addCleanup(svc.shutdown)
        return svc

    def test_omlx_provider_defaults_ignore_ollama_env_and_wire_retriever(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {
                "OLLAMA_HOST": "http://127.0.0.1:11434",
                "OLLAMA_EMBEDDING_MODEL": "qwen3-embedding:8b",
                "OMLX_HOST": "http://127.0.0.1:8000",
                "OMLX_API_KEY": "secret-omlx-token",
            }
            with patch.dict(os.environ, env, clear=True), patch(
                "urllib.request.urlopen"
            ) as mock_urlopen:
                service = self._make_service(
                    tmpdir,
                    embedding_provider="omlx",
                    ollama_host="http://10.0.0.5:11434",
                )
                mock_urlopen.assert_not_called()

                self.assertEqual(service.embedding_provider, "omlx")
                self.assertIsInstance(service.embedding_engine, OMLXEmbeddingEngine)
                self.assertEqual(service.embedding_model_name, DEFAULT_OMLX_EMBEDDING_MODEL)
                self.assertEqual(
                    service.embedding_engine.base_url, "http://127.0.0.1:8000/v1"
                )
                self.assertEqual(service.embedding_engine.api_key, "secret-omlx-token")

                self.assertEqual(service.reranker_provider, "omlx")
                self.assertEqual(service.retriever.embedding_provider, "omlx")
                self.assertEqual(service.retriever.reranker_provider, "omlx")
                reranker = service.retriever._get_reranker()
                self.assertIsInstance(reranker, OMLXCrossEncoderReranker)
                self.assertEqual(reranker.base_url, "http://127.0.0.1:8000/v1")
                self.assertEqual(reranker.api_key, "secret-omlx-token")

                state = service.embedding_runtime_state()
                for key in (
                    "residency",
                    "active_operations",
                    "model",
                    "policy",
                    "last_load_seconds",
                    "release_pending",
                    "provider",
                    "index_provenance",
                ):
                    self.assertIn(key, state)
                self.assertEqual(state["provider"], "omlx")
                self.assertEqual(state["reranker_provider"], "omlx")
                self.assertEqual(state["model"], DEFAULT_OMLX_EMBEDDING_MODEL)

    def test_omlx_explicit_args_override_env_and_support_reranker_overrides(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {
                "OMLX_HOST": "http://127.0.0.1:8000",
                "OMLX_API_KEY": "env-secret",
                "OMLX_EMBEDDING_MODEL": "Qwen3-Embedding-4B",
            }
            with patch.dict(os.environ, env, clear=True):
                service = self._make_service(
                    tmpdir,
                    embedding_provider="omlx",
                    embedding_model="Qwen3-Embedding-8B",
                    omlx_host="http://127.0.0.1:8234/",
                    omlx_api_key="",
                    reranker_provider="onnx",
                )
                self.assertEqual(service.embedding_engine.model, "Qwen3-Embedding-8B")
                self.assertEqual(
                    service.embedding_engine.base_url, "http://127.0.0.1:8234/v1"
                )
                self.assertIsNone(service.embedding_engine.api_key)
                self.assertEqual(service.reranker_provider, "onnx")
                self.assertIsInstance(
                    service.retriever._get_reranker(), OnnxCpuCrossEncoderReranker
                )

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {}, clear=True):
                service = self._make_service(
                    tmpdir,
                    embedding_provider="omlx",
                    omlx_host="http://127.0.0.1:8999",
                    reranker_provider="ollama",
                )
                reranker = service.retriever._get_reranker()
                self.assertIsInstance(reranker, OllamaCrossEncoderReranker)
                self.assertEqual(reranker.host, "http://localhost:11434")

    def test_non_ollama_providers_do_not_inherit_ollama_defaults(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {
                "OLLAMA_HOST": "http://10.0.0.1:11434",
                "OLLAMA_EMBEDDING_MODEL": "qwen3-embedding:0.6b",
            }
            with patch.dict(os.environ, env, clear=True):
                unsloth_svc = self._make_service(
                    tmpdir,
                    embedding_provider="unsloth",
                    ollama_host="http://10.0.0.2:11434",
                )
                self.assertIsInstance(unsloth_svc.embedding_engine, UnslothEmbeddingEngine)
                self.assertEqual(
                    unsloth_svc.embedding_engine.base_url, "http://localhost:8000/v1"
                )
                self.assertEqual(unsloth_svc.embedding_engine.model, "qwen3-embedding:8b")

        with tempfile.TemporaryDirectory() as tmpdir:
            env = {
                "OMLX_HOST": "http://127.0.0.1:8000",
                "OMLX_EMBEDDING_MODEL": "Qwen3-Embedding-0.6B",
            }
            with patch.dict(os.environ, env, clear=True):
                ollama_svc = self._make_service(
                    tmpdir,
                    embedding_provider="ollama",
                    omlx_host="http://127.0.0.1:9999",
                )
                self.assertIsInstance(ollama_svc.embedding_engine, OllamaEmbeddingEngine)
                self.assertEqual(
                    ollama_svc.embedding_engine.model, DEFAULT_OLLAMA_EMBEDDING_MODEL
                )
                self.assertEqual(ollama_svc.embedding_engine.host, "http://localhost:11434")

    def test_offline_provider_operates_with_zero_http_calls(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            repo_dir = Path(tmpdir) / "sample-repo"
            repo_dir.mkdir(parents=True)
            (repo_dir / "auth.py").write_text(
                "def verify_offline_token(token: str) -> bool:\n"
                "    return token.startswith('ok_')\n",
                encoding="utf-8",
            )

            env = {
                "EMBEDDING_PROVIDER": "offline",
                "OLLAMA_HOST": "http://127.0.0.1:11434",
                "OMLX_HOST": "http://127.0.0.1:8000",
            }
            with patch.dict(os.environ, env, clear=True), patch(
                "urllib.request.urlopen",
                side_effect=AssertionError("offline provider must not make HTTP calls"),
            ):
                service = self._make_service(str(data_dir))
                self.assertEqual(service.embedding_provider, "offline")
                self.assertIsInstance(
                    service.embedding_engine, AdvancedSubwordNeuralEngine
                )
                self.assertEqual(service.embedding_engine.dimension, 384)
                self.assertIsNone(service.embedding_model_name)

                service.add_repository(
                    repo_id="sample-repo",
                    name="Sample Repo",
                    source_type="local",
                    url_or_path=str(repo_dir),
                    auto_sync=True,
                )
                prov = service.provenance.get("sample-repo")
                self.assertIsNotNone(prov)
                self.assertEqual(prov["provider"], "offline")
                self.assertIsNone(prov["model"])
                self.assertEqual(prov["dimension"], 384)

                results = service.search("verify_offline_token", repo_ids=["sample-repo"])
                self.assertTrue(results)
                self.assertEqual(results[0].chunk.symbol_name, "verify_offline_token")

    def test_provenance_switching_ollama_omlx_offline_triggers_stale(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {}, clear=True):
                svc_ollama = MultiRepoRAGService(
                    data_dir=tmpdir, embedding_provider="ollama", keep_alive="0"
                )
                try:
                    svc_ollama.vector_store.embedding_engine = (
                        AdvancedSubwordNeuralEngine(dim=384)
                    )
                    svc_ollama.vector_store.add_chunks([_sample_chunk("repo-a")])
                    svc_ollama.provenance.record(
                        "repo-a", "ollama", DEFAULT_OLLAMA_EMBEDDING_MODEL, 1024
                    )
                    self.assertEqual(svc_ollama.get_stale_repo_ids(), [])
                finally:
                    svc_ollama.shutdown()

                # Switching to omlx flags repo-a stale and does not inherit ollama dim
                svc_omlx = MultiRepoRAGService(
                    data_dir=tmpdir, embedding_provider="omlx", keep_alive="0"
                )
                try:
                    self.assertEqual(svc_omlx.get_stale_repo_ids(), ["repo-a"])
                    self.assertIsNone(
                        svc_omlx.provenance.known_dimension(
                            "omlx", DEFAULT_OMLX_EMBEDDING_MODEL
                        )
                    )
                    svc_omlx._record_provenance("repo-a", dimension=1024)
                    self.assertEqual(svc_omlx.get_stale_repo_ids(), [])
                finally:
                    svc_omlx.shutdown()

                # Switching to omlx with identical model string as ollama still differs by provider
                svc_omlx_same_model = MultiRepoRAGService(
                    data_dir=tmpdir,
                    embedding_provider="omlx",
                    embedding_model=DEFAULT_OLLAMA_EMBEDDING_MODEL,
                    keep_alive="0",
                )
                try:
                    self.assertEqual(
                        svc_omlx_same_model.get_stale_repo_ids(), ["repo-a"]
                    )
                finally:
                    svc_omlx_same_model.shutdown()

                # Switching from omlx to offline flags repo-a stale and records provider="offline", model=None
                svc_offline = MultiRepoRAGService(
                    data_dir=tmpdir, embedding_provider="offline", keep_alive="0"
                )
                try:
                    self.assertEqual(svc_offline.get_stale_repo_ids(), ["repo-a"])
                    svc_offline._record_provenance("repo-a")
                    entry = svc_offline.provenance.get("repo-a")
                    self.assertEqual(entry["provider"], "offline")
                    self.assertIsNone(entry["model"])
                    self.assertEqual(entry["dimension"], 384)
                    self.assertEqual(svc_offline.get_stale_repo_ids(), [])
                finally:
                    svc_offline.shutdown()

                # Switching back to omlx flags repo-a stale again
                svc_omlx_again = MultiRepoRAGService(
                    data_dir=tmpdir, embedding_provider="omlx", keep_alive="0"
                )
                try:
                    self.assertEqual(svc_omlx_again.get_stale_repo_ids(), ["repo-a"])
                finally:
                    svc_omlx_again.shutdown()


class TestLegacyV1ArtifactCleanup(unittest.TestCase):
    def _touch(self, path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def _create_valid_vectors_v2(self, data_dir: Path) -> None:
        VectorStore(data_dir=str(data_dir), embedding_engine=AdvancedSubwordNeuralEngine(dim=384))

    def _create_valid_bm25f_v2(self, data_dir: Path) -> None:
        BM25LexicalStore(data_dir=str(data_dir))

    def test_find_legacy_v1_artifacts_respects_v2_anchors(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            missing = root / "does-not-exist"
            self.assertEqual(find_legacy_v1_artifacts(str(missing)), [])

            for fname in (
                "vectors.db",
                "vectors.db-wal",
                "vectors.db-shm",
                "lexical.db",
                "lexical.db-wal",
                "lexical.db-shm",
                "catalog.db",
                "graph.db",
                "index_meta.json",
                ".rag-instance.lock",
            ):
                self._touch(root / fname, b"data-" + fname.encode("utf-8"))
            self._touch(root / "repos" / "r1" / "app.py", b"print('ok')\n")

            # Without v2 anchors -> nothing selected
            self.assertEqual(find_legacy_v1_artifacts(tmpdir), [])

            # Only valid vectors_v2.db present -> only vectors.db and its sidecars
            self._create_valid_vectors_v2(root)
            vec_only = find_legacy_v1_artifacts(tmpdir)
            self.assertEqual(
                {c["name"] for c in vec_only},
                {"vectors.db", "vectors.db-wal", "vectors.db-shm"},
            )

            # Both valid anchors present -> all 6 legacy files, zero active files
            self._create_valid_bm25f_v2(root)
            both = find_legacy_v1_artifacts(tmpdir)
            self.assertEqual(
                {c["name"] for c in both},
                {
                    "vectors.db",
                    "vectors.db-wal",
                    "vectors.db-shm",
                    "lexical.db",
                    "lexical.db-wal",
                    "lexical.db-shm",
                },
            )
            for entry in both:
                self.assertEqual(entry["size_bytes"], len(b"data-" + entry["name"].encode("utf-8")))
                self.assertTrue(Path(entry["path"]).is_absolute())

    def test_find_legacy_v1_artifacts_rejects_empty_corrupt_or_incomplete_v2_anchors(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self._touch(root / "vectors.db", b"legacy-vec")
            self._touch(root / "lexical.db", b"legacy-lex")

            # Empty (0-byte) files must not trigger cleanup
            self._touch(root / "vectors_v2.db", b"")
            self._touch(root / "bm25f_v2.db", b"")
            self.assertEqual(find_legacy_v1_artifacts(tmpdir), [])

            # Corrupt / non-SQLite bytes must not trigger cleanup
            self._touch(root / "vectors_v2.db", b"not-a-valid-sqlite-database")
            self._touch(root / "bm25f_v2.db", b"corrupt-bytes")
            self.assertEqual(find_legacy_v1_artifacts(tmpdir), [])

            # Valid SQLite DBs missing required v2 schema tables must not trigger cleanup
            (root / "vectors_v2.db").unlink()
            (root / "bm25f_v2.db").unlink()
            for name in ("vectors_v2.db", "bm25f_v2.db"):
                conn = sqlite3.connect(str(root / name))
                try:
                    conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
                    conn.commit()
                finally:
                    conn.close()
            self.assertEqual(find_legacy_v1_artifacts(tmpdir), [])

            # Partial schema (only chunks_meta, missing chunk_vectors) still rejected
            conn = sqlite3.connect(str(root / "vectors_v2.db"))
            try:
                conn.execute("CREATE TABLE chunks_meta (chunk_id TEXT PRIMARY KEY)")
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(find_legacy_v1_artifacts(tmpdir), [])

            # Once required tables exist, cleanup selects only that validated group
            conn = sqlite3.connect(str(root / "vectors_v2.db"))
            try:
                conn.execute("CREATE TABLE chunk_vectors (chunk_id TEXT PRIMARY KEY)")
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(
                [c["name"] for c in find_legacy_v1_artifacts(tmpdir)],
                ["vectors.db"],
            )

    def test_symlinks_escaping_data_dir_are_never_selected_or_removed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            data_dir = base / "data"
            outside_dir = base / "outside"
            data_dir.mkdir()
            outside_dir.mkdir()

            ext_vec = outside_dir / "ext_vectors.db"
            ext_lex = outside_dir / "ext_lexical.db"
            ext_vec.write_bytes(b"keep-vec")
            ext_lex.write_bytes(b"keep-lex")

            self._create_valid_vectors_v2(data_dir)
            self._create_valid_bm25f_v2(data_dir)
            self._touch(data_dir / "lexical.db-wal", b"wal-bytes")

            (data_dir / "vectors.db").symlink_to(ext_vec)
            (data_dir / "lexical.db").symlink_to(ext_lex)
            (data_dir / "vectors.db-wal").symlink_to(outside_dir / "missing.wal")

            candidates = find_legacy_v1_artifacts(str(data_dir))
            self.assertEqual([c["name"] for c in candidates], ["lexical.db-wal"])

            svc = MultiRepoRAGService(
                data_dir=str(data_dir), embedding_provider="offline", keep_alive="0"
            )
            try:
                self.assertFalse((data_dir / "lexical.db-wal").exists())
                self.assertTrue((data_dir / "vectors.db").is_symlink())
                self.assertTrue((data_dir / "lexical.db").is_symlink())
                self.assertTrue((data_dir / "vectors.db-wal").is_symlink())
                self.assertEqual(ext_vec.read_bytes(), b"keep-vec")
                self.assertEqual(ext_lex.read_bytes(), b"keep-lex")
            finally:
                svc.shutdown()

    def test_cleanup_dry_run_vs_execute_preserves_active_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            svc = MultiRepoRAGService(
                data_dir=tmpdir, embedding_provider="offline", keep_alive="0"
            )
            try:
                self._touch(root / "catalog.db", b"catalog")
                self._touch(root / "index_meta.json", b"{}")
                self._touch(root / "repos" / "r1" / "main.py", b"x = 1\n")

                legacy_payloads = {
                    "vectors.db": b"A" * 100,
                    "vectors.db-wal": b"B" * 25,
                    "vectors.db-shm": b"C" * 10,
                    "lexical.db": b"D" * 200,
                    "lexical.db-wal": b"E" * 30,
                    "lexical.db-shm": b"F" * 15,
                }
                for name, data in legacy_payloads.items():
                    self._touch(root / name, data)
                expected_bytes = sum(len(v) for v in legacy_payloads.values())

                dry = svc.cleanup_legacy_artifacts(dry_run=True)
                self.assertTrue(dry["dry_run"])
                self.assertEqual(dry["removed"], [])
                self.assertEqual(len(dry["candidates"]), 6)
                self.assertEqual(dry["reclaimed_bytes"], expected_bytes)
                for name in legacy_payloads:
                    self.assertTrue((root / name).exists())

                res = svc.cleanup_legacy_artifacts(dry_run=False)
                self.assertFalse(res["dry_run"])
                self.assertEqual(len(res["removed"]), 6)
                self.assertEqual(res["reclaimed_bytes"], expected_bytes)
                for name in legacy_payloads:
                    self.assertFalse((root / name).exists())

                for active in (
                    "vectors_v2.db",
                    "bm25f_v2.db",
                    "catalog.db",
                    "graph.db",
                    "index_meta.json",
                    ".rag-instance.lock",
                    "repos/r1/main.py",
                ):
                    self.assertTrue((root / active).exists(), f"Missing active file: {active}")
            finally:
                svc.shutdown()

    def test_service_init_auto_cleans_legacy_artifacts_and_survives_oserror(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self._touch(root / "vectors.db", b"old-vec")
            self._touch(root / "vectors.db-wal", b"old-vec-wal")
            self._touch(root / "lexical.db", b"old-lex")
            self._touch(root / "lexical.db-shm", b"old-lex-shm")
            conn = sqlite3.connect(str(root / "catalog.db"))
            try:
                conn.execute("CREATE TABLE sentinel (k TEXT)")
                conn.execute("INSERT INTO sentinel VALUES ('keep-catalog')")
                conn.commit()
            finally:
                conn.close()

            svc = MultiRepoRAGService(
                data_dir=tmpdir, embedding_provider="offline", keep_alive="0"
            )
            try:
                for removed_name in (
                    "vectors.db",
                    "vectors.db-wal",
                    "lexical.db",
                    "lexical.db-shm",
                ):
                    self.assertFalse((root / removed_name).exists())
                self.assertTrue((root / "vectors_v2.db").exists())
                self.assertTrue((root / "bm25f_v2.db").exists())
                verify_conn = sqlite3.connect(str(root / "catalog.db"))
                try:
                    row = verify_conn.execute("SELECT k FROM sentinel").fetchone()
                    self.assertEqual(row, ("keep-catalog",))
                finally:
                    verify_conn.close()

                # OSError during unlink is handled gracefully without crashing
                self._touch(root / "vectors.db", b"locked-vec")
                with patch.object(Path, "unlink", side_effect=PermissionError("locked")):
                    res = svc.cleanup_legacy_artifacts(dry_run=False)
                self.assertEqual(res["removed"], [])
                self.assertEqual(res["reclaimed_bytes"], 0)
                self.assertTrue((root / "vectors.db").exists())
            finally:
                svc.shutdown()


class TestLegacyAstChunkerRemoval(unittest.TestCase):
    def test_ast_chunker_module_deleted_and_compatibility_alias_preserved(self):
        self.assertFalse((PROJECT_ROOT / "src" / "parser" / "ast_chunker.py").exists())
        self.assertFalse((PROJECT_ROOT / "tests" / "test_ast_chunker.py").exists())

        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module("src.parser.ast_chunker")

        self.assertIs(ASTChunker, LangChainCodeChunker)
        chunks = ASTChunker().chunk_file(
            "compat-repo", "src/mod.py", "def compat():\n    return 'ok'\n"
        )
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].symbol_name, "compat")

        with tempfile.TemporaryDirectory() as tmpdir:
            svc = MultiRepoRAGService(
                data_dir=tmpdir, embedding_provider="offline", keep_alive="0"
            )
            try:
                self.assertFalse(hasattr(svc, "ast_chunker"))
            finally:
                svc.shutdown()


if __name__ == "__main__":
    unittest.main()
