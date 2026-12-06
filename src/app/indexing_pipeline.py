"""Repository synchronization and multi-store indexing pipeline."""

import hashlib
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..ingestion.repo_manager import (
    RepositoryOperationError,
    safe_operation_error,
    validate_sync_options,
)
from ..models.schema import CodeChunk, Repository, RepoSourceType, RepoStatus
from ..retriever.context_packager import build_contextual_prefix

logger = logging.getLogger("rag.service")


@dataclass(frozen=True)
class _ScanDelta:
    added_files: list[str]
    modified_files: dict[str, Any]
    deleted_files: list[str]


@dataclass(frozen=True)
class _IndexedBatch:
    chunks: list[CodeChunk]
    symbols: list[Any]
    edges: list[Any]
    file_hashes: dict[str, tuple[str, float, int]]


@dataclass(frozen=True)
class _SyncContext:
    delta: _ScanDelta
    force: bool
    local_only: bool
    previous_commit: str | None
    start_time: float


def _prepare_repo_checkout(
    service: Any,
    repo: Repository,
    local_only: bool,
    progress_callback: Any,
) -> tuple[Path, str | None]:
    """Prepare checkout state, persist INDEXING status, and return root/commit."""
    repo_manager = service.repo_manager
    if repo.source_type == RepoSourceType.GIT:
        if progress_callback:
            progress_callback(0, 1, "Checking git repository status...", "git")
        if not local_only:
            repo_manager.clone_or_pull_git_repo(repo)
        commit = repo_manager.inspect_existing_checkout(repo)
    else:
        commit = repo_manager.get_current_git_commit(
            repo_manager.get_repo_root_path(repo), repo.repo_id
        )

    repo.status = RepoStatus.INDEXING
    repo_manager.save_repo(repo)
    root_path = repo_manager.get_repo_root_path(repo)
    previous_commit = repo.commit_hash
    if commit:
        repo.commit_hash = commit
    return root_path, previous_commit


def _remove_deleted_files(
    service: Any,
    repo_id: str,
    deleted_files: list[str],
    modified_files: dict[str, Any],
) -> None:
    """Purge stale vector, lexical, and graph records for removed or modified files."""
    vector_store = service.vector_store
    lexical_store = service.lexical_store
    graph_store = service.graph_store
    for rel_path in [*deleted_files, *modified_files]:
        chunk_ids = vector_store.delete_file_chunks(repo_id, rel_path)
        if chunk_ids:
            lexical_store.delete_file_chunks(repo_id, chunk_ids)
        graph_store.delete_file_data(repo_id, rel_path)


def _extract_file_artifacts(
    service: Any,
    repo_id: str,
    full_path: Path,
    rel_file: str,
) -> tuple[list[CodeChunk], list[Any], list[Any], tuple[str, float, int]]:
    """Read, chunk, extract symbols, and compute raw file hash metadata."""
    file_bytes = full_path.read_bytes()
    content = (
        file_bytes.decode("utf-8", errors="ignore")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )
    chunks = service.chunker.chunk_file(repo_id, rel_file, content)
    lang = service.chunker.detect_language(rel_file)
    syms, edges = service.symbol_extractor.extract_symbols_and_edges(
        repo_id, rel_file, content, lang
    )
    for chunk in chunks:
        prefix = build_contextual_prefix(chunk, file_symbols=syms, file_edges=edges)
        chunk.enriched_content = f"{prefix}\n{chunk.raw_content}"

    stat = full_path.stat()
    sha = hashlib.sha256(file_bytes).hexdigest()
    return chunks, syms, edges, (sha, stat.st_mtime, stat.st_size)


def _persist_indexed_artifacts(
    service: Any,
    repo_id: str,
    delta: _ScanDelta,
    batch: _IndexedBatch,
) -> None:
    """Write chunks, symbols, centrality, and file hashes across stores."""
    if batch.chunks:
        service.vector_store.add_chunks(batch.chunks)
        service.lexical_store.add_chunks(batch.chunks)
    if batch.symbols or batch.edges:
        service.graph_store.add_symbols_and_edges(batch.symbols, batch.edges)
    if batch.symbols or batch.edges or delta.deleted_files or delta.modified_files:
        service.graph_store.recompute_centrality()
    service.repo_manager.commit_file_hashes(
        repo_id, batch.file_hashes, delta.deleted_files
    )


def _index_changed_files(
    service: Any,
    repo: Repository,
    root_path: Path,
    delta: _ScanDelta,
    progress_callback: Any,
) -> None:
    """Parse added/modified files and persist resulting chunks, symbols, and hashes."""
    files_to_process = delta.added_files + list(delta.modified_files.keys())
    all_chunks: list[CodeChunk] = []
    all_symbols: list[Any] = []
    all_edges: list[Any] = []
    current_hashes: dict[str, tuple[str, float, int]] = {}
    total_files = len(files_to_process)
    protected_files = service.repo_manager.protected_files()

    for idx, rel_file in enumerate(files_to_process, start=1):
        if progress_callback:
            progress_callback(idx, total_files, rel_file, "chunk_and_embed")

        full_path = root_path / rel_file
        if not full_path.exists() or protected_files.contains(full_path):
            continue

        try:
            chunks, syms, edges, file_hash = _extract_file_artifacts(
                service, repo.repo_id, full_path, rel_file
            )
        except Exception as error:
            raise safe_operation_error(error, repo.repo_id, "index") from None

        all_chunks.extend(chunks)
        all_symbols.extend(syms)
        all_edges.extend(edges)
        current_hashes[rel_file] = file_hash

    if progress_callback:
        progress_callback(
            total_files,
            total_files,
            f"Persisting {len(all_chunks)} chunks to vector index...",
            "index",
        )

    batch = _IndexedBatch(
        chunks=all_chunks,
        symbols=all_symbols,
        edges=all_edges,
        file_hashes=current_hashes,
    )
    _persist_indexed_artifacts(service, repo.repo_id, delta, batch)


def _mine_and_update_co_changes(
    service: Any,
    repo: Repository,
    context: _SyncContext,
) -> None:
    """Mine Git co-change history and ticket coupling when repository state changed."""
    delta = context.delta
    should_mine = (
        bool(delta.added_files or delta.modified_files or delta.deleted_files)
        or context.force
        or (context.previous_commit != repo.commit_hash)
        or not service.graph_store.has_file_activity(repo.repo_id)
    )
    if not should_mine:
        return

    try:
        mined = service.repo_manager.mine_git_co_changes(repo)
        if (
            mined.get("co_change_edges")
            or mined.get("file_activity")
            or mined.get("commit_tickets")
        ):
            service.graph_store.update_co_changes(
                repo_id=repo.repo_id,
                co_change_edges=mined.get("co_change_edges", []),
                file_activity=mined.get("file_activity", []),
                commit_tickets=mined.get("commit_tickets", []),
            )
            service.graph_store.recompute_cross_repo_ticket_coupling()
    except Exception as exc:
        logger.debug(
            "Skipping git co-change persistence for repo '%s': %s",
            repo.repo_id,
            type(exc).__name__,
        )


def _finalize_sync_metadata(
    service: Any,
    repo: Repository,
    context: _SyncContext,
) -> dict[str, Any]:
    """Update repository counters/status and assemble the sync result payload."""
    repo_id = repo.repo_id
    repo.total_files = len(service.repo_manager.get_all_indexed_files(repo_id))
    repo.total_chunks = service.vector_store.count_chunks(repo_id)
    repo.total_symbols = service.graph_store.count_symbols(repo_id)
    repo.status = RepoStatus.READY
    indexed_local = context.local_only and repo.source_type == RepoSourceType.GIT
    if not indexed_local:
        repo.last_synced_at = time.time()
    repo.error_message = None
    service.repo_manager.save_repo(repo)

    delta = context.delta
    elapsed = round(time.time() - context.start_time, 2)
    return {
        "repo_id": repo_id,
        "status": "indexed_local" if indexed_local else "synced",
        "added_files": len(delta.added_files),
        "modified_files": len(delta.modified_files),
        "deleted_files": len(delta.deleted_files),
        "total_chunks": repo.total_chunks,
        "total_symbols": repo.total_symbols,
        "embedding_dimension": service.embedding_engine.dimension,
        "elapsed_seconds": elapsed,
    }


def persist_sync_failure(
    repo_manager: Any,
    error: Exception,
    canonical_id: str | None,
    fallback_id: str,
) -> RepositoryOperationError:
    """Convert an unexpected sync exception to a safe error and record ERROR state."""
    safe = safe_operation_error(error, canonical_id or fallback_id, "index")
    safe.config_saved = None
    if canonical_id is not None:
        try:
            current = repo_manager.get_repo(canonical_id)
            if current is not None:
                current.status = RepoStatus.ERROR
                current.error_message = str(safe)
                repo_manager.save_repo(current)
        except Exception as save_error:
            return safe_operation_error(save_error, canonical_id, "save_configuration")
    return safe


def run_sync_pipeline(
    service: Any,
    repo_id: str,
    force: bool = False,
    progress_callback: Any = None,
    local_only: bool = False,
) -> dict[str, Any]:
    """Execute the full repository synchronization and indexing pipeline."""
    validate_sync_options(force, local_only)
    repo = service._operation_repository(repo_id)
    canonical_id = repo.repo_id

    if service.vector_store.count_chunks(canonical_id) == 0:
        force = True

    start_time = time.time()
    try:
        root_path, previous_commit = _prepare_repo_checkout(
            service, repo, local_only, progress_callback
        )
        if progress_callback:
            progress_callback(0, 1, "Scanning files and calculating hashes...", "scan")

        added, modified, deleted = service.repo_manager.scan_repository_files(
            repo, force=force, previous_commit=previous_commit
        )
        delta = _ScanDelta(
            added_files=added,
            modified_files=modified,
            deleted_files=deleted,
        )
        _remove_deleted_files(service, canonical_id, deleted, modified)
        _index_changed_files(service, repo, root_path, delta, progress_callback)

        context = _SyncContext(
            delta=delta,
            force=force,
            local_only=local_only,
            previous_commit=previous_commit,
            start_time=start_time,
        )
        _mine_and_update_co_changes(service, repo, context)
        return _finalize_sync_metadata(service, repo, context)
    except Exception as error:
        raise safe_operation_error(error, canonical_id, "index") from None
