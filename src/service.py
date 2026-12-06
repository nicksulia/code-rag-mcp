"""Unified Multi-Repository Code RAG Service facade."""

import functools
import logging
from enum import Enum
from pathlib import Path
from typing import Any

from .app.indexing_pipeline import persist_sync_failure, run_sync_pipeline
from .app.runtime_factory import (
    DEFAULT_DATA_DIR,
    PROJECT_ROOT,
    DenseIndexManager,
    ReindexInProgressError,
    build_runtime_components,
    cleanup_legacy_artifacts,
    find_legacy_v1_artifacts,
    resolve_data_dir,
)
from .app.scope_resolver import (
    resolve_operation_repository,
    resolve_repo_ids,
    resolve_scope,
)
from .app.search_orchestrator import (
    SearchOptions,
    build_repo_map,
    build_symbol_info,
    execute_search,
)
from .ingestion.repo_manager import (
    SSHAssignment,
    SSHKeyProfile,
    TransferSummary,
    safe_operation_error,
    validate_sync_options,
)
from .models.schema import Repository, ResolvedScope, SearchResult
from .retriever.reranker import BaseReranker

__all__ = [
    "DEFAULT_DATA_DIR",
    "PROJECT_ROOT",
    "MultiRepoRAGService",
    "ReindexInProgressError",
    "find_legacy_v1_artifacts",
    "resolve_data_dir",
]

logger = logging.getLogger("rag.service")


def _repository_operation(method: Any) -> Any:
    """Serialize repository-mutating calls under RepoManager.git_operation()."""

    @functools.wraps(method)
    def operation(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self.repo_manager.git_operation():
            return method(self, *args, **kwargs)

    return operation


class MultiRepoRAGService:
    """Facade coordinating repository lifecycle, indexing, and hybrid search."""

    def __init__(
        self,
        data_dir: str = "./data",
        embedding_provider: str | None = None,
        embedding_model: str | None = None,
        ollama_host: str | None = None,
        keep_alive: Any = None,
        allow_multi_instance: bool = False,
        reranker: BaseReranker | None = None,
        reranker_enabled: bool | None = None,
        omlx_host: str | None = None,
        omlx_api_key: str | None = None,
        reranker_provider: str | None = None,
    ) -> None:
        c = build_runtime_components(
            data_dir=data_dir,
            embedding_provider=embedding_provider,
            embedding_model=embedding_model,
            ollama_host=ollama_host,
            keep_alive=keep_alive,
            allow_multi_instance=allow_multi_instance,
            reranker=reranker,
            reranker_enabled=reranker_enabled,
            omlx_host=omlx_host,
            omlx_api_key=omlx_api_key,
            reranker_provider=reranker_provider,
        )
        self.data_dir = c["data_dir"]
        self.instance_lock = c["instance_lock"]
        self.repo_manager = c["repo_manager"]
        self.chunker = c["chunker"]
        self.symbol_extractor = c["symbol_extractor"]
        self.embedding_provider = c["embedding_provider"]
        self.embedding_engine = c["embedding_engine"]
        self.embedding_lifecycle = c["embedding_lifecycle"]
        self.provenance = c["provenance"]
        self.vector_store = c["vector_store"]
        self.lexical_store = c["lexical_store"]
        self.graph_store = c["graph_store"]
        self.reranker_provider = c["reranker_provider"]
        self.retriever = c["retriever"]
        self.session_store = c["session_store"]
        self._dense_index = DenseIndexManager(self)
        self._run_startup_cleanup()

    def _run_startup_cleanup(self) -> None:
        """Delete orphaned legacy v1 artifacts on startup without failing init."""
        try:
            cleanup = self.cleanup_legacy_artifacts(dry_run=False)
            reclaimed = cleanup.get("reclaimed_bytes", 0)
            if reclaimed > 0:
                removed = cleanup.get("removed", [])
                names = ", ".join(item["name"] for item in removed)
                logger.info(
                    "Reclaimed %d bytes from %d orphaned legacy v1 artifact(s): %s",
                    reclaimed,
                    len(removed),
                    names,
                )
        except Exception as exc:
            logger.warning("Legacy v1 artifact cleanup skipped due to error: %s", exc)

    def _dense_manager(self) -> DenseIndexManager:
        """Return the active DenseIndexManager, creating one lazily if needed."""
        mgr = getattr(self, "_dense_index", None)
        if mgr is None:
            mgr = DenseIndexManager(self)
            self._dense_index = mgr
        return mgr

    def cleanup_legacy_artifacts(self, dry_run: bool = False) -> dict[str, Any]:
        """Detect and optionally delete orphaned legacy v1 SQLite artifacts."""
        return cleanup_legacy_artifacts(self.data_dir, dry_run=dry_run)

    @property
    def embedding_model_name(self) -> str | None:
        """Return the configured embedding model name, if any."""
        return getattr(self.embedding_engine, "model", None)

    def embedding_session(self, reason: str = "embedding") -> Any:
        """Context manager keeping the embedding model resident for one operation."""
        return self.embedding_lifecycle.session(reason)

    def embedding_runtime_state(self) -> dict[str, Any]:
        """Return current residency state plus dense index provenance."""
        return self._dense_manager().embedding_runtime_state()

    def _record_provenance(self, repo_id: str, dimension: int | None = None) -> None:
        self._dense_manager().record_provenance(repo_id, dimension=dimension)

    def get_stale_repo_ids(self) -> list[str]:
        """Return repository IDs whose vectors mismatch the active embedding model."""
        return self._dense_manager().get_stale_repo_ids()

    @property
    def is_reindexing(self) -> bool:
        """Return True while a dense index rebuild is in progress."""
        return self._dense_manager().is_reindexing

    def reindex_stale_repos(self, progress_callback: Any = None) -> dict[str, Any]:
        """Re-embed repositories whose dense vectors came from another model."""
        return self._dense_manager().reindex_stale_repos(
            progress_callback=progress_callback
        )

    def ensure_dense_index_current(self, progress_callback: Any = None) -> None:
        """Guarantee queries never score against vectors from another model."""
        self._dense_manager().ensure_dense_index_current(
            progress_callback=progress_callback
        )

    def shutdown(self) -> None:
        """Release embedding models, pending timers, vector store, and instance lock."""
        self.embedding_lifecycle.shutdown(release=True)
        vector_store = getattr(self, "vector_store", None)
        close_fn = getattr(vector_store, "close", None)
        if callable(close_fn):
            close_fn()
        if self.instance_lock is not None:
            self.instance_lock.release()

    def export_projects(self) -> bytes:
        """Export registered repositories, groups, and dependencies as JSON bytes."""
        return self.repo_manager.export_projects()

    def preview_project_import(self, document: Any) -> TransferSummary:
        """Preview repository, group, and dependency additions from *document*."""
        return self.repo_manager.preview_project_import(document)

    def import_projects(self, document: Any) -> TransferSummary:
        """Import repositories, groups, and dependencies from *document*."""
        return self.repo_manager.import_projects(document)

    def register_ssh_key(self, name: str, private_key_path: str) -> SSHKeyProfile:
        """Register an SSH key profile after verifying management prerequisites."""
        self.repo_manager.require_ssh_management()
        return self.repo_manager.register_ssh_key(
            name, private_key_path, indexed_paths=self.vector_store.list_indexed_files()
        )

    @_repository_operation
    def add_repository(
        self,
        repo_id: str,
        name: str,
        source_type: str,
        url_or_path: str,
        branch: str = "main",
        auto_sync: bool = True,
        assignment: SSHAssignment | None = None,
    ) -> Repository:
        """Save registration before optional sync; failures report config_saved."""
        try:
            repo = self.repo_manager.register_repo(
                repo_id=repo_id,
                name=name,
                source_type=source_type,
                url_or_path=url_or_path,
                branch=branch,
                assignment=assignment,
            )
        except Exception as error:
            raise safe_operation_error(
                error, repo_id, "save_configuration", False
            ) from None
        try:
            if auto_sync:
                self.sync_repository(repo_id)
            return self.repo_manager.get_repo(repo_id) or repo
        except Exception as error:
            raise safe_operation_error(error, repo.repo_id, "index", True) from None

    @_repository_operation
    def update_repository(
        self,
        repo_id: str,
        url_or_path: str | None = None,
        branch: str | None = None,
        name: str | None = None,
        auto_sync: bool = True,
        assignment: SSHAssignment | None = None,
    ) -> dict[str, Any]:
        """Save desired configuration and optionally index, with safe failures."""
        try:
            canonical_id = self._operation_repository(repo_id).repo_id
            updated_repo = self.repo_manager.update_repo(
                repo_id=canonical_id,
                url_or_path=url_or_path,
                branch=branch,
                name=name,
                assignment=assignment,
            )
        except Exception as error:
            safe = safe_operation_error(error, repo_id, "save_configuration")
            if safe.config_saved is None:
                safe.config_saved = False
            raise safe from None

        sync_result = None
        try:
            if auto_sync:
                sync_result = self.sync_repository(canonical_id, force=False)
                updated_repo = self.repo_manager.get_repo(canonical_id) or updated_repo
        except Exception as error:
            raise safe_operation_error(error, canonical_id, "index", True) from None
        return {"repo": updated_repo.to_dict(), "sync_result": sync_result}

    def _operation_repository(self, repo_id: str) -> Repository:
        return resolve_operation_repository(self.repo_manager, repo_id)

    def resolve_repo_ids(self, repo_inputs: list[str] | None) -> list[str] | None:
        """Resolve repository inputs (slugs, names, or URLs) to repo IDs."""
        return resolve_repo_ids(self.repo_manager, repo_inputs)

    def resolve_scope(
        self,
        repo_ids: list[str] | None = None,
        groups: list[str] | None = None,
        expand: str | Enum | None = "none",
        expand_depth: int = 1,
    ) -> ResolvedScope:
        """Resolve explicit repos, groups, and dependency edges into ResolvedScope."""
        return resolve_scope(
            self.repo_manager,
            repo_ids=repo_ids,
            groups=groups,
            expand=expand,
            expand_depth=expand_depth,
        )

    @_repository_operation
    def sync_repository(
        self,
        repo_id: str,
        force: bool = False,
        progress_callback: Any = None,
        local_only: bool = False,
    ) -> dict[str, Any]:
        """Index repository with optional force rescan or cached local checkout.

        Pre-index Git failures preserve indexed state and persist safe errors.
        Standalone failures omit config_saved and leave working trees intact.
        """
        validate_sync_options(force, local_only)
        canonical_id: str | None = None
        try:
            canonical_id = self._operation_repository(repo_id).repo_id
            with self.embedding_session(f"index:{canonical_id}"):
                result = self._sync_repository_impl(
                    repo_id=canonical_id,
                    force=force,
                    progress_callback=progress_callback,
                    local_only=local_only,
                )
                self._record_provenance(result["repo_id"])
                return result
        except Exception as error:
            raise persist_sync_failure(
                self.repo_manager, error, canonical_id, repo_id
            ) from None

    def _sync_repository_impl(
        self,
        repo_id: str,
        force: bool = False,
        progress_callback: Any = None,
        local_only: bool = False,
    ) -> dict[str, Any]:
        validate_sync_options(force=force, local_only=local_only)
        return run_sync_pipeline(
            self,
            repo_id=repo_id,
            force=force,
            progress_callback=progress_callback,
            local_only=local_only,
        )

    def delete_repository(self, repo_id: str) -> bool:
        """Delete a repository and remove its chunks, lexical index, and graph."""
        self.vector_store.delete_repo_chunks(repo_id)
        self.lexical_store.delete_repo_chunks(repo_id)
        self.graph_store.delete_repo_data(repo_id)
        self.graph_store.recompute_centrality()
        return self.repo_manager.delete_repo(repo_id)

    def list_repositories(self) -> list[Repository]:
        """Return all registered repositories."""
        return self.repo_manager.list_repos()

    def search(
        self,
        query: str,
        repo_ids: list[str] | None = None,
        groups: list[str] | None = None,
        expand: str | Enum | None = "none",
        expand_depth: int = 1,
        top_k: int = 8,
        session_id: str | None = None,
        diversify: bool = False,
        token_budget: int | None = None,
        rerank: bool | None = None,
    ) -> list[SearchResult]:
        """Execute hybrid retrieval with optional scope, session, MMR, and budget."""
        options = SearchOptions(
            repo_ids=repo_ids,
            groups=groups,
            expand=expand,
            expand_depth=expand_depth,
            top_k=top_k,
            session_id=session_id,
            diversify=diversify,
            token_budget=token_budget,
            rerank=rerank,
        )
        return execute_search(self, query, options)

    def get_symbol_info(
        self, symbol_name: str, repo_id: str | None = None
    ) -> dict[str, Any]:
        """Return symbol definitions, callers, callees, and co-changed files."""
        return build_symbol_info(self.graph_store, symbol_name, repo_id)

    def get_cross_repo_api_links(self) -> list[dict[str, Any]]:
        """Return cross-repository API contract edges."""
        return self.graph_store.get_cross_repo_api_links()

    def trace_cross_repo_impact(
        self, symbol_or_endpoint: str, depth: int = 2
    ) -> dict[str, Any]:
        """Trace cross-repository impact across calls and contracts cleanly."""
        return self.graph_store.trace_cross_repo_impact(
            symbol_or_endpoint=symbol_or_endpoint, depth=depth
        )

    def get_repo_map(
        self,
        query: str | None = None,
        repo_ids: list[str] | None = None,
        groups: list[str] | None = None,
        token_budget: int = 2000,
    ) -> dict[str, Any]:
        """Generate a query-seeded PPR repository map without embeddings."""
        return build_repo_map(
            self,
            query=query,
            repo_ids=repo_ids,
            groups=groups,
            token_budget=token_budget,
        )

    def get_file_content(self, repo_id: str, file_path: str) -> str | None:
        """Read a file inside *repo_id* while enforcing root containment."""
        repo = self.repo_manager.get_repo(repo_id)
        if not repo or Path(file_path).is_absolute():
            return None
        root = self.repo_manager.get_repo_root_path(repo)
        try:
            root_resolved = root.resolve()
            target = (root_resolved / file_path).resolve()
            target.relative_to(root_resolved)
        except (OSError, ValueError, RuntimeError):
            return None
        if (
            not target.exists()
            or not target.is_file()
            or self.repo_manager.protected_files().contains(target)
        ):
            return None
        with target.open(encoding="utf-8", errors="ignore") as handle:
            return handle.read()

    def unload_models(self, force: bool = False) -> dict[str, Any]:
        """Release embedding and LLM models from runtime memory when idle."""
        return self._dense_manager().unload_models(force=force)
