"""Runtime wiring, data-directory helpers, and dense index lifecycle manager."""

import contextlib
import logging
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

from ..indexer.embeddings import (
    DEFAULT_OLLAMA_EMBEDDING_MODEL,
    DEFAULT_OMLX_EMBEDDING_MODEL,
    EmbeddingFactory,
)
from ..indexer.graph_store import GraphStore
from ..indexer.index_meta import IndexProvenanceStore
from ..indexer.lexical_store import BM25LexicalStore
from ..indexer.lifecycle import EmbeddingLifecycle, KeepAlivePolicy
from ..indexer.vector_store import VectorStore
from ..ingestion.repo_manager import RepoManager
from ..instance_lock import acquire_instance_lock
from ..parser.langchain_chunker import LangChainCodeChunker
from ..parser.symbol_extractor import SymbolExtractor
from ..retriever.hybrid_retriever import HybridRetriever
from ..retriever.session_state import RetrievalSessionStore

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
logger = logging.getLogger("rag.service")

_LEGACY_V1_ARTIFACT_GROUPS = (
    (
        "vectors_v2.db",
        frozenset({"chunks_meta", "chunk_vectors"}),
        ("vectors.db", "vectors.db-wal", "vectors.db-shm"),
    ),
    (
        "bm25f_v2.db",
        frozenset({"chunks_fts", "fts_chunk_map"}),
        ("lexical.db", "lexical.db-wal", "lexical.db-shm"),
    ),
)


_PROVIDER_SPECS = {
    "ollama": (
        "OLLAMA_EMBEDDING_MODEL",
        DEFAULT_OLLAMA_EMBEDDING_MODEL,
        ("OLLAMA_HOST",),
    ),
    "omlx": (
        "OMLX_EMBEDDING_MODEL",
        DEFAULT_OMLX_EMBEDDING_MODEL,
        ("OMLX_HOST", "OMLX_BASE_URL"),
    ),
}


class ReindexInProgressError(RuntimeError):
    """Raised when a request arrives while the dense index is being rebuilt."""


def resolve_data_dir(data_dir: str | None = None) -> str:
    """Resolve the active data directory path from arguments, env, or defaults."""
    if data_dir is not None and str(data_dir) not in ("./data", ""):
        return str(Path(data_dir).resolve())
    env_dir = os.environ.get("RAG_DATA_DIR")
    if env_dir:
        return str(Path(env_dir).resolve())
    if DEFAULT_DATA_DIR.exists():
        return str(DEFAULT_DATA_DIR.resolve())
    return str(Path("./data").resolve())


def _is_contained_regular_file(path: Path, data_root: Path) -> bool:
    """Return True if *path* is a regular file strictly contained inside *data_root*."""
    try:
        if path.is_symlink():
            resolved = path.resolve(strict=True)
            resolved.relative_to(data_root)
            return resolved.is_file()
        return path.is_file()
    except (OSError, ValueError, RuntimeError):
        return False


def _inspect_legacy_candidate(
    candidate: Path, data_root: Path
) -> dict[str, Any] | None:
    """Return legacy artifact metadata when *candidate* is a contained regular file."""
    if not _is_contained_regular_file(candidate, data_root):
        return None
    try:
        stat_info = candidate.lstat() if candidate.is_symlink() else candidate.stat()
        size_bytes = int(stat_info.st_size)
    except OSError:
        return None
    return {"path": str(candidate), "name": candidate.name, "size_bytes": size_bytes}


def _is_valid_v2_anchor(
    anchor_path: Path, data_root: Path, required_tables: frozenset[str]
) -> bool:
    """Verify *anchor_path* is a healthy v2 SQLite DB with expected schema tables."""
    if not _is_contained_regular_file(anchor_path, data_root):
        return False
    try:
        resolved = anchor_path.resolve(strict=True)
        if resolved.stat().st_size <= 0:
            return False
        uri = f"{resolved.as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as conn:
            check_row = conn.execute("PRAGMA quick_check(1)").fetchone()
            if not check_row or check_row[0] != "ok":
                return False
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
            tables = {row[0] for row in rows}
            return required_tables.issubset(tables)
    except (sqlite3.Error, OSError, ValueError) as exc:
        logger.warning(
            "Skipping legacy v1 cleanup for '%s': v2 anchor pre-check failed (%s)",
            anchor_path.name,
            exc,
        )
        return False


def find_legacy_v1_artifacts(data_dir: str) -> list[dict[str, Any]]:
    """Identify orphaned legacy v1 SQLite database artifacts inside *data_dir*."""
    data_root = Path(data_dir).resolve()
    if not data_root.exists() or not data_root.is_dir():
        return []
    candidates: list[dict[str, Any]] = []
    for anchor_name, required_tables, legacy_names in _LEGACY_V1_ARTIFACT_GROUPS:
        if not _is_valid_v2_anchor(data_root / anchor_name, data_root, required_tables):
            continue
        for legacy_name in legacy_names:
            entry = _inspect_legacy_candidate(data_root / legacy_name, data_root)
            if entry is not None:
                candidates.append(entry)
    return candidates


def cleanup_legacy_artifacts(data_dir: str, dry_run: bool = False) -> dict[str, Any]:
    """Detect and optionally delete orphaned legacy v1 SQLite artifacts."""
    candidates = find_legacy_v1_artifacts(data_dir)
    removed: list[dict[str, Any]] = []
    reclaimed = 0
    if dry_run:
        reclaimed = sum(int(c["size_bytes"]) for c in candidates)
    else:
        for item in candidates:
            try:
                Path(item["path"]).unlink()
                removed.append(item)
                reclaimed += int(item["size_bytes"])
            except OSError as exc:
                logger.warning(
                    "Could not remove legacy v1 artifact '%s': %s", item["path"], exc
                )
    return {
        "dry_run": dry_run,
        "candidates": candidates,
        "removed": removed,
        "reclaimed_bytes": reclaimed,
    }


def _first_nonempty(*values: Any) -> str | None:
    """Return the first non-empty stripped string from *values*."""
    for value in values:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
    return None


def _resolve_embedding_options(
    provider: str, options: dict[str, Any]
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Resolve provider-isolated embedding model, host, and keyword options."""
    clean_model = _first_nonempty(options.get("embedding_model"))
    spec = _PROVIDER_SPECS.get(provider)
    if spec is None:
        return clean_model, None, {}
    model_env, default_model, host_envs = spec
    model = clean_model or _first_nonempty(os.environ.get(model_env)) or default_model
    host_arg = options.get("ollama_host" if provider == "ollama" else "omlx_host")
    host = _first_nonempty(host_arg, *(os.environ.get(n) for n in host_envs))
    api_key = options.get("omlx_api_key")
    kwargs = {"api_key": api_key} if provider == "omlx" and api_key is not None else {}
    return model, host, kwargs


def _resolve_provider_names(options: dict[str, Any]) -> tuple[str, str]:
    """Resolve normalized embedding and reranker provider identifiers."""
    env = os.environ.get
    emb = (
        _first_nonempty(options.get("embedding_provider"), env("EMBEDDING_PROVIDER"))
        or "ollama"
    ).lower()
    fallback_rerank = "omlx" if emb == "omlx" else "ollama"
    rerank = (
        _first_nonempty(options.get("reranker_provider"), env("RERANKER_PROVIDER"))
        or fallback_rerank
    ).lower()
    return emb, rerank


def _create_embedding_runtime(
    options: dict[str, Any], emb_provider: str, prov: IndexProvenanceStore
) -> tuple[Any, EmbeddingLifecycle]:
    """Instantiate embedding engine, lifecycle policy, and known-dim hook."""
    model, host, engine_kwargs = _resolve_embedding_options(emb_provider, options)
    engine = EmbeddingFactory.create(
        provider=emb_provider, model=model, host=host, **engine_kwargs
    )
    lifecycle = EmbeddingLifecycle(
        engine=engine, policy=KeepAlivePolicy.parse(options.get("keep_alive"))
    )
    set_dim = getattr(engine, "set_dimension_provider", None)
    if callable(set_dim):
        set_dim(lambda name: prov.known_dimension(emb_provider, name))
    return engine, lifecycle


def build_runtime_components(
    data_dir: str = "./data", **options: Any
) -> dict[str, Any]:
    """Wire stores, embedding lifecycle, and hybrid retriever from *options*."""
    resolved = resolve_data_dir(data_dir)
    emb_provider, rerank_provider = _resolve_provider_names(options)
    prov = IndexProvenanceStore(resolved)
    engine, lifecycle = _create_embedding_runtime(options, emb_provider, prov)
    vs = VectorStore(
        data_dir=resolved,
        embedding_engine=engine,
        dimension_provider=lambda: prov.known_dimension(
            emb_provider, getattr(engine, "model", None)
        ),
    )
    ls, gs = BM25LexicalStore(data_dir=resolved), GraphStore(data_dir=resolved)
    retriever = HybridRetriever(
        vector_store=vs,
        lexical_store=ls,
        graph_store=gs,
        reranker=options.get("reranker"),
        reranker_enabled=options.get("reranker_enabled"),
        reranker_provider=rerank_provider,
        embedding_provider=emb_provider,
        omlx_host=options.get("omlx_host"),
        omlx_api_key=options.get("omlx_api_key"),
    )
    lock = acquire_instance_lock(
        resolved, allow_multi_instance=bool(options.get("allow_multi_instance", False))
    )
    return {
        "data_dir": resolved,
        "instance_lock": lock,
        "repo_manager": RepoManager(data_dir=resolved),
        "chunker": LangChainCodeChunker(),
        "symbol_extractor": SymbolExtractor(),
        "embedding_provider": emb_provider,
        "embedding_engine": engine,
        "embedding_lifecycle": lifecycle,
        "provenance": prov,
        "vector_store": vs,
        "lexical_store": ls,
        "graph_store": gs,
        "reranker_provider": rerank_provider,
        "retriever": retriever,
        "session_store": RetrievalSessionStore(max_sessions=128, ttl_seconds=1800.0),
    }


class DenseIndexManager:
    """Coordinates dense index provenance, stale re-embedding, and VRAM release."""

    def __init__(self, service: Any) -> None:
        self._service = service
        self._reindex_lock = threading.Lock()
        self._reindexing = False

    @property
    def is_reindexing(self) -> bool:
        """Return True while a dense index rebuild is running."""
        return self._reindexing

    def embedding_runtime_state(self) -> dict[str, Any]:
        """Return residency state together with dense index provenance."""
        svc = self._service
        state = svc.embedding_lifecycle.state()
        state["provider"] = svc.embedding_provider
        state["reranker_provider"] = svc.reranker_provider
        state["index_provenance"] = svc.provenance.all()
        return state

    def record_provenance(self, repo_id: str, dimension: int | None = None) -> None:
        """Persist current embedding provider, model, and dimension for *repo_id*."""
        svc, dim = self._service, dimension
        if dim is None:
            with contextlib.suppress(Exception):
                dim = svc.embedding_engine.dimension
        svc.provenance.record(
            repo_id=repo_id,
            provider=svc.embedding_provider,
            model=svc.embedding_model_name,
            dimension=dim,
        )

    def get_stale_repo_ids(self) -> list[str]:
        """Return repositories whose stored vectors mismatch the active model."""
        svc = self._service
        prov, mod = svc.embedding_provider, svc.embedding_model_name
        known_dim = svc.provenance.known_dimension(prov, mod)
        stale: list[str] = []
        for repo_id in svc.vector_store.list_indexed_repo_ids():
            entry = svc.provenance.get(repo_id)
            if entry is None and known_dim:
                svc._record_provenance(repo_id, dimension=known_dim)
                continue
            if (
                entry is None
                or entry.get("provider") != prov
                or entry.get("model") != mod
            ):
                stale.append(repo_id)
        return stale

    def reindex_stale_repos(self, progress_callback: Any = None) -> dict[str, Any]:
        """Re-embed every repository whose dense vectors came from another model."""
        svc = self._service
        stale = svc.get_stale_repo_ids()
        if not stale:
            return {"reindexed": [], "status": "current"}
        if not self._reindex_lock.acquire(blocking=False):
            raise ReindexInProgressError(
                "Dense index rebuild is already in progress for this instance."
            )
        self._reindexing = True
        rebuilt: list[str] = []
        try:
            logger.info(
                "Embedding model '%s': re-embedding %d repo(s).",
                svc.embedding_model_name,
                len(stale),
            )
            with svc.embedding_session("reindex"):
                for repo_id in stale:
                    res = svc.vector_store.reembed_repo(
                        repo_id, progress_callback=progress_callback
                    )
                    svc._record_provenance(repo_id, dimension=res.get("dimension"))
                    rebuilt.append(repo_id)
        finally:
            self._reindexing = False
            self._reindex_lock.release()
        return {"reindexed": rebuilt, "status": "rebuilt"}

    def ensure_dense_index_current(self, progress_callback: Any = None) -> None:
        """Ensure queries never score against vectors from another model."""
        if self._reindexing:
            raise ReindexInProgressError(
                "Dense index is being rebuilt for the new embedding model. Please retry shortly."
            )
        if self._service.get_stale_repo_ids():
            self._service.reindex_stale_repos(progress_callback=progress_callback)

    def unload_models(self, force: bool = False) -> dict[str, Any]:
        """Release embedding models unless an active operation holds the session."""
        lifecycle = self._service.embedding_lifecycle
        if lifecycle.is_busy and not force:
            return {
                "embedding_unloaded": False,
                "busy": True,
                "active_operations": lifecycle.active_operations,
            }
        return {
            "embedding_unloaded": lifecycle.release(reason="manual", force=force),
            "busy": False,
        }
