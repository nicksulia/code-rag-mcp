"""Repository management and ingestion facade.

Coordinates repository catalog persistence, checked Git operations, SSH key
profiles, project configuration transfer, relations, and file scanning.
"""

import contextlib
import contextvars
import functools
import hashlib as hashlib
import logging
import os
import sqlite3
import subprocess
from collections.abc import Generator
from pathlib import Path
from typing import Any

from ..models.schema import (
    RepoDependency as RepoDependency,
)
from ..models.schema import (
    RepoGroup as RepoGroup,
)
from ..models.schema import (
    Repository,
    RepoSourceType,
    RepoStatus,
)
from .errors import (
    _OPERATION_ERRORS as _OPERATION_ERRORS,
)
from .errors import (
    _OPERATION_PHASES as _OPERATION_PHASES,
)
from .errors import (
    DependencyCycleError as DependencyCycleError,
)
from .errors import (
    DuplicateGroupError as DuplicateGroupError,
)
from .errors import (
    GitOperationError as GitOperationError,
)
from .errors import (
    RelationError as RelationError,
)
from .errors import (
    RepositoryOperationError,
    safe_operation_error,
)
from .errors import (
    SelfDependencyError as SelfDependencyError,
)
from .errors import (
    TransferConflictError as TransferConflictError,
)
from .errors import (
    TransferValidationError as TransferValidationError,
)
from .errors import (
    UnknownGroupError as UnknownGroupError,
)
from .errors import (
    UnknownRepositoryError as UnknownRepositoryError,
)
from .errors import (
    validate_sync_options as validate_sync_options,
)
from .file_scanner import (
    _HEX_COMMIT_RE as _HEX_COMMIT_RE,
)
from .file_scanner import (
    _TICKET_ID_RE as _TICKET_ID_RE,
)
from .file_scanner import (
    ALLOWED_GITHUB_SUBDIRS as ALLOWED_GITHUB_SUBDIRS,
)
from .file_scanner import (
    ALLOWED_HIDDEN_DIRS as ALLOWED_HIDDEN_DIRS,
)
from .file_scanner import (
    DEFAULT_IGNORED_DIRS as DEFAULT_IGNORED_DIRS,
)
from .file_scanner import (
    DEFAULT_IGNORED_EXTENSIONS as DEFAULT_IGNORED_EXTENSIONS,
)
from .file_scanner import (
    MAX_FILE_SIZE_BYTES as MAX_FILE_SIZE_BYTES,
)
from .file_scanner import (
    FileScanner,
)
from .file_scanner import (
    _is_registered_protected_path as _is_registered_protected_path,
)
from .file_scanner import (
    _is_tracked_entry_deleted as _is_tracked_entry_deleted,
)
from .file_scanner import (
    parse_gitignore_patterns as parse_gitignore_patterns,
)
from .git_ops import (
    GitCheckoutManager,
)
from .git_ops import (
    _classify_git_diagnostic as _classify_git_diagnostic,
)
from .git_ops import (
    _parse_git_diff_name_status as _parse_git_diff_name_status,
)
from .git_ops import (
    run_git as _git_run,
)
from .git_ops import (
    run_local_git_readonly as _run_local_git_readonly,
)
from .project_transfer import (
    PROJECT_FILE_LIMIT as PROJECT_FILE_LIMIT,
)
from .project_transfer import (
    PROJECT_REQUEST_LIMIT as PROJECT_REQUEST_LIMIT,
)
from .project_transfer import (
    REPOSITORY_FIELDS as REPOSITORY_FIELDS,
)
from .project_transfer import (
    CatalogConfiguration as CatalogConfiguration,
)
from .project_transfer import (
    DependencyAdditions as DependencyAdditions,
)
from .project_transfer import (
    DependencyConfig as DependencyConfig,
)
from .project_transfer import (
    GroupAdditions as GroupAdditions,
)
from .project_transfer import (
    GroupConfig as GroupConfig,
)
from .project_transfer import (
    MembershipAdditions as MembershipAdditions,
)
from .project_transfer import (
    MembershipEntry as MembershipEntry,
)
from .project_transfer import (
    ProjectDocument as ProjectDocument,
)
from .project_transfer import (
    ProjectTransferStore,
    TransferSummary,
)
from .project_transfer import (
    RepositoryAdditions as RepositoryAdditions,
)
from .project_transfer import (
    RepositoryConfig as RepositoryConfig,
)
from .project_transfer import (
    TransferAdditions as TransferAdditions,
)
from .project_transfer import (
    TransferConflict as TransferConflict,
)
from .project_transfer import (
    TransferWarning as TransferWarning,
)
from .project_transfer import (
    _transfer_id as _transfer_id,
)
from .project_transfer import (
    _transfer_object as _transfer_object,
)
from .project_transfer import (
    _transfer_text as _transfer_text,
)
from .project_transfer import (
    _validate_configuration_relations as _validate_configuration_relations,
)
from .project_transfer import (
    _validate_git_address as _validate_git_address,
)
from .project_transfer import (
    normalize_project_document as normalize_project_document,
)
from .project_transfer import (
    validate_dependency_graph as validate_dependency_graph,
)
from .relations import RepoRelationStore
from .ssh_keys import (
    SSHAssignment,
    SSHKeyProfile,
    SSHKeyStore,
    is_ssh_remote,
    persist_ssh_binding,
    resolve_assignment_key_id,
)
from .ssh_keys import (
    validate_ssh_name as validate_ssh_name,
)
from .ssh_support import (
    GitContext,
    Identity,
    ProtectedFiles,
    run_checked,
)
from .ssh_support import (
    SSHError as SSHError,
)
from .ssh_support import (
    file_identity as file_identity,
)
from .ssh_support import (
    has_controls as has_controls,
)
from .ssh_support import (
    inspect_private_key as inspect_private_key,
)

logger = logging.getLogger("rag.repository")

_SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS repositories (repo_id TEXT PRIMARY KEY, name TEXT NOT NULL, source_type TEXT NOT NULL, url_or_path TEXT NOT NULL, branch TEXT, commit_hash TEXT, total_files INTEGER DEFAULT 0, total_chunks INTEGER DEFAULT 0, total_symbols INTEGER DEFAULT 0, status TEXT NOT NULL, last_synced_at REAL, error_message TEXT);"
    "CREATE TABLE IF NOT EXISTS file_hashes (repo_id TEXT NOT NULL, file_path TEXT NOT NULL, sha256 TEXT NOT NULL, last_modified REAL, size_bytes INTEGER, PRIMARY KEY (repo_id, file_path));"
    "CREATE TABLE IF NOT EXISTS repo_groups (name TEXT PRIMARY KEY, created_at REAL);"
    "CREATE TABLE IF NOT EXISTS repo_group_members (group_name TEXT NOT NULL, repo_id TEXT NOT NULL, PRIMARY KEY (group_name, repo_id));"
    "CREATE TABLE IF NOT EXISTS repo_dependencies (repo_id TEXT NOT NULL, depends_on_repo_id TEXT NOT NULL, created_at REAL, PRIMARY KEY (repo_id, depends_on_repo_id));"
    "CREATE TABLE IF NOT EXISTS ssh_key_profiles (key_id TEXT PRIMARY KEY, name TEXT NOT NULL, private_key_path TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL UNIQUE, algorithm TEXT NOT NULL, created_at REAL NOT NULL);"
    "CREATE TABLE IF NOT EXISTS repo_ssh_keys (repo_id TEXT PRIMARY KEY REFERENCES repositories(repo_id) ON DELETE CASCADE, key_id TEXT NOT NULL REFERENCES ssh_key_profiles(key_id) ON DELETE RESTRICT);"
)


def _run_git(
    arguments: list[str],
    phase: str,
    cwd: Path | None = None,
    repo_id: str | None = None,
    context: GitContext | None = None,
) -> subprocess.CompletedProcess[Any]:
    """Run checked noninteractive Git using the module-level runner seam."""
    return _git_run(arguments, phase, cwd, repo_id, context, run_checked_fn=run_checked)


def _manager_operation(method: Any) -> Any:
    @functools.wraps(method)
    def operation(self: "RepoManager", *args: Any, **kwargs: Any) -> Any:
        with self.git_operation():
            return method(self, *args, **kwargs)

    return operation


def _apply_repo_updates(
    repo: Repository, url_or_path: str | None, branch: str | None, name: str | None
) -> tuple[bool, bool]:
    if name:
        repo.name = name.strip()
    url_changed = bool(url_or_path and url_or_path.strip() != repo.url_or_path)
    if url_changed and url_or_path is not None:
        repo.url_or_path = url_or_path.strip()
    branch_changed = bool(branch and branch.strip() != repo.branch)
    if branch_changed and branch is not None:
        repo.branch = branch.strip()
    return url_changed, branch_changed


_SAVE_FIELDS = (
    ("repo_id", "name", "source_type", "url_or_path", "branch")
    + ("commit_hash", "total_files", "total_chunks", "total_symbols")
    + ("status", "last_synced_at", "error_message")
)
_REPO_SELECT = "SELECT r.*, k.key_id FROM repositories r LEFT JOIN repo_ssh_keys k ON r.repo_id = k.repo_id"


def _row_to_repository(r: tuple[Any, ...]) -> Repository:
    return Repository(
        r[0],
        r[1],
        RepoSourceType(r[2]),
        r[3],
        r[4],
        r[5],
        r[6],
        r[7],
        r[8],
        RepoStatus(r[9]),
        r[10],
        r[11],
        r[12],
    )


class RepoManager:
    """Facade managing repository catalog state and ingestion collaborators."""

    def __init__(self, data_dir: str = "./data") -> None:
        self.data_dir = Path(data_dir)
        self.repos_dir = self.data_dir / "repos"
        self.repos_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "catalog.db"
        self.ssh_network_allowed = True
        self._git_operation: contextvars.ContextVar[GitContext | None] = (
            contextvars.ContextVar("git_operation", default=None)
        )
        self.relations = RepoRelationStore(self.db_path)
        self.ssh_keys = SSHKeyStore(
            lambda: self._connect(),
            self.repos_dir,
            lambda: self.require_ssh_management(),
            lambda rid: self.get_repo(rid),
            get_repo_root_fn=lambda r: self.get_repo_root_path(r),
        )
        self.transfer = ProjectTransferStore(self.db_path)
        self.scanner = FileScanner(
            self.db_path,
            lambda r: self.get_repo_root_path(r),
            lambda: self.protected_files(),
            lambda root, args: _run_local_git_readonly(root, args),
        )
        self.git_ops = GitCheckoutManager(
            self.repos_dir,
            lambda args, phase, repo, cwd=None: self._git(args, phase, repo, cwd),
            lambda *a, **kw: _run_git(*a, **kw),
            lambda r: self.get_repo_root_path(r),
            clone_or_pull_fn=lambda r: self.clone_or_pull_git_repo(r),
            get_commit_fn=lambda root, rid=None: self.get_current_git_commit(root, rid),
        )
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_db(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript(_SCHEMA_SQL)

    @contextlib.contextmanager
    def git_operation(
        self, repo: Repository | None = None
    ) -> Generator[GitContext, None, None]:
        """Scope a ContextVar GitContext across nested repository operations."""
        current = self._git_operation.get()
        if current is not None:
            yield current
            return
        current = GitContext(ssh_allowed=self.ssh_network_allowed)
        if repo is not None:
            self._capture_identity(current, repo)
        token = self._git_operation.set(current)
        try:
            yield current
        finally:
            self._git_operation.reset(token)

    def _capture_identity(self, context: GitContext, repo: Repository) -> None:
        if context.captured:
            return
        context.repo_id = repo.repo_id
        if repo.ssh_key_id is not None:
            profile = self.get_ssh_key(repo.ssh_key_id)
            context.identity = Identity(
                profile["private_key_path"], profile["fingerprint"]
            )
        context.captured = True

    def _git(
        self,
        arguments: list[str],
        phase: str,
        repo: Repository,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[Any]:
        current = self._git_operation.get()
        if current is None:
            with self.git_operation(repo):
                return self._git(arguments, phase, repo, cwd)
        self._capture_identity(current, repo)
        if not current.ssh_allowed and (
            current.identity is not None or is_ssh_remote(repo.url_or_path)
        ):
            raise RepositoryOperationError(
                "ssh_http_forbidden", "http_policy", repo.repo_id
            )
        return _run_git(arguments, phase, cwd, repo.repo_id, current)

    def require_ssh_management(self) -> None:
        if not self.ssh_network_allowed:
            raise RepositoryOperationError("ssh_http_forbidden", "http_policy")

    def has_ssh_keys(self) -> bool:
        return self.ssh_keys.has_ssh_keys()

    def list_ssh_keys(self) -> list[SSHKeyProfile]:
        return self.ssh_keys.list_ssh_keys()

    def register_ssh_key(
        self,
        name: str,
        private_key_path: str,
        indexed_paths: list[tuple[str, str]] | None = None,
    ) -> SSHKeyProfile:
        return self.ssh_keys.register_ssh_key(name, private_key_path, indexed_paths)

    def protected_files(self) -> ProtectedFiles:
        return self.ssh_keys.protected_files()

    def get_ssh_key(self, key_id: str) -> SSHKeyProfile:
        return self.ssh_keys.get_ssh_key(key_id)

    def rename_ssh_key(self, key_id: str, name: str) -> SSHKeyProfile:
        return self.ssh_keys.rename_ssh_key(key_id, name)

    def delete_ssh_key(self, key_id: str) -> None:
        self.ssh_keys.delete_ssh_key(key_id)

    def save_configuration(
        self, repo: Repository, assignment: SSHAssignment | None = None
    ) -> None:
        """Atomically save metadata and an explicit machine-local binding change."""
        if assignment is not None:
            self.require_ssh_management()
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            key_id = resolve_assignment_key_id(conn, repo, assignment)
            self._save_repo(conn, repo)
            selected = persist_ssh_binding(conn, repo, key_id, assignment is not None)
        if (op := self._git_operation.get()) is not None:
            op.repo_id, op.captured = repo.repo_id, True
            op.identity = Identity(*selected) if selected else None

    def export_projects(self) -> bytes:
        return self.transfer.export_projects()

    def preview_project_import(self, value: Any) -> TransferSummary:
        return self.transfer.preview_project_import(value)

    def import_projects(self, value: Any) -> TransferSummary:
        return self.transfer.import_projects(value)

    def register_repo(
        self,
        repo_id: str,
        name: str,
        source_type: str,
        url_or_path: str,
        branch: str = "main",
        assignment: SSHAssignment | None = None,
    ) -> Repository:
        clean = (
            os.path.abspath(os.path.expanduser(url_or_path))
            if source_type == "local"
            else url_or_path
        )
        repo = Repository(repo_id, name, RepoSourceType(source_type), clean, branch)
        self.save_configuration(repo, assignment)
        return repo

    def save_repo(self, repo: Repository) -> None:
        """UPSERT runtime metadata without deleting machine-local associations."""
        with contextlib.closing(self._connect()) as conn, conn:
            self._save_repo(conn, repo)

    @staticmethod
    def _save_repo(conn: sqlite3.Connection, repo: Repository) -> None:
        data = repo.to_dict()
        conn.execute(
            "INSERT INTO repositories (repo_id, name, source_type, url_or_path, branch, commit_hash, total_files, total_chunks, total_symbols, status, last_synced_at, error_message) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(repo_id) DO UPDATE SET name=excluded.name, source_type=excluded.source_type, url_or_path=excluded.url_or_path, branch=excluded.branch, commit_hash=excluded.commit_hash, total_files=excluded.total_files, total_chunks=excluded.total_chunks, total_symbols=excluded.total_symbols, status=excluded.status, last_synced_at=excluded.last_synced_at, error_message=excluded.error_message",
            tuple(data[k] for k in _SAVE_FIELDS),
        )

    def get_repo(self, repo_id: str) -> Repository | None:
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            row = conn.execute(
                f"{_REPO_SELECT} WHERE r.repo_id = ?", (repo_id,)
            ).fetchone()
            return _row_to_repository(row) if row else None

    def list_repos(self) -> list[Repository]:
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            rows = conn.execute(f"{_REPO_SELECT} ORDER BY r.name ASC").fetchall()
            return [_row_to_repository(row) for row in rows]

    @_manager_operation
    def update_repo(
        self,
        repo_id: str,
        url_or_path: str | None = None,
        branch: str | None = None,
        name: str | None = None,
        assignment: SSHAssignment | None = None,
    ) -> Repository:
        """Save desired configuration, then perform checked Git updates."""
        repo = self.get_repo(repo_id)
        if not repo:
            raise RepositoryOperationError(
                "repository_not_found", repo_id=repo_id, config_saved=False
            )
        url_changed, branch_changed = _apply_repo_updates(
            repo, url_or_path, branch, name
        )
        try:
            self.save_configuration(repo, assignment)
        except Exception as error:
            raise safe_operation_error(
                error, repo_id, "save_configuration", False
            ) from None
        try:
            if repo.source_type == RepoSourceType.GIT and (
                url_changed or branch_changed
            ):
                self.switch_git_branch_or_url(
                    repo,
                    new_url=repo.url_or_path if url_changed else None,
                    new_branch=repo.branch if branch_changed else None,
                )
        except Exception as error:
            safe = safe_operation_error(error, repo_id, "index", True)
            repo.status, repo.error_message = RepoStatus.ERROR, str(safe)
            try:
                self.save_repo(repo)
            except Exception as save_error:
                raise safe_operation_error(
                    save_error, repo_id, "save_configuration", True
                ) from None
            raise safe from None
        return repo

    @_manager_operation
    def switch_git_branch_or_url(
        self,
        repo: Repository,
        new_url: str | None = None,
        new_branch: str | None = None,
    ) -> tuple[bool, str | None]:
        return self.git_ops.switch_branch_or_url(repo, new_url, new_branch)

    def delete_repo(self, repo_id: str) -> bool:
        with contextlib.closing(self._connect()) as conn, conn:
            for sql, p in (
                ("DELETE FROM repo_group_members WHERE repo_id = ?", (repo_id,)),
                (
                    "DELETE FROM repo_dependencies WHERE repo_id = ? OR depends_on_repo_id = ?",
                    (repo_id, repo_id),
                ),
                ("DELETE FROM file_hashes WHERE repo_id = ?", (repo_id,)),
            ):
                conn.execute(sql, p)
            deleted = (
                conn.execute(
                    "DELETE FROM repositories WHERE repo_id = ?", (repo_id,)
                ).rowcount
                > 0
            )
            conn.commit()
            return deleted

    def create_group(self, name: str, repo_ids: list[str] | None = None) -> RepoGroup:
        return self.relations.create_group(name, repo_ids)

    def delete_group(self, name: str) -> bool:
        return self.relations.delete_group(name)

    def add_repos_to_group(self, name: str, repo_ids: list[str]) -> RepoGroup:
        return self.relations.add_repos_to_group(name, repo_ids)

    def remove_repo_from_group(self, name: str, repo_id: str) -> bool:
        return self.relations.remove_repo_from_group(name, repo_id)

    def list_groups(self) -> list[RepoGroup]:
        return self.relations.list_groups()

    def get_group(self, name: str) -> RepoGroup | None:
        return self.relations.get_group(name)

    def get_group_members(self, name: str) -> list[str]:
        return self.relations.get_group_members(name)

    def add_dependency(self, repo_id: str, depends_on_repo_id: str) -> RepoDependency:
        return self.relations.add_dependency(repo_id, depends_on_repo_id)

    def remove_dependency(self, repo_id: str, depends_on_repo_id: str) -> bool:
        return self.relations.remove_dependency(repo_id, depends_on_repo_id)

    def get_dependencies(self, repo_id: str) -> list[str]:
        return self.relations.get_dependencies(repo_id)

    def get_dependents(self, repo_id: str) -> list[str]:
        return self.relations.get_dependents(repo_id)

    def get_repo_relations(self, repo_id: str) -> dict[str, Any]:
        return self.relations.get_repo_relations(repo_id)

    def get_repo_root_path(self, repo: Repository) -> Path:
        if repo.source_type == RepoSourceType.LOCAL:
            return Path(repo.url_or_path)
        return self.data_dir / "repos" / repo.repo_id

    @_manager_operation
    def clone_or_pull_git_repo(self, repo: Repository) -> tuple[bool, str | None]:
        return self.git_ops.clone_or_pull(repo)

    def get_current_git_commit(
        self, repo_root: Path, repo_id: str | None = None
    ) -> str | None:
        return self.git_ops.get_current_commit(repo_root, repo_id)

    def inspect_existing_checkout(self, repo: Repository) -> str:
        return self.git_ops.inspect_existing_checkout(repo)

    def is_path_ignored(self, rel_path: str, gitignore_patterns: list[str]) -> bool:
        return self.scanner.is_path_ignored(rel_path, gitignore_patterns)

    def scan_repository_files(
        self, repo: Repository, force: bool = False, previous_commit: str | None = None
    ) -> tuple[list[str], dict[str, str], list[str]]:
        return self.scanner.scan_repository_files(
            repo, force=force, previous_commit=previous_commit
        )

    def commit_file_hashes(
        self,
        repo_id: str,
        current_file_hashes: dict[str, tuple[str, float, int]],
        deleted_files: list[str],
    ) -> None:
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.executemany(
                "DELETE FROM file_hashes WHERE repo_id = ? AND file_path = ?",
                [(repo_id, p) for p in deleted_files],
            )
            rows = [
                (repo_id, p, s, m, sz) for p, (s, m, sz) in current_file_hashes.items()
            ]
            conn.executemany(
                "INSERT OR REPLACE INTO file_hashes (repo_id, file_path, sha256, last_modified, size_bytes) VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()

    def get_all_indexed_files(self, repo_id: str) -> list[str]:
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            rows = conn.execute(
                "SELECT file_path FROM file_hashes WHERE repo_id = ?", (repo_id,)
            ).fetchall()
            return [r[0] for r in rows]

    def mine_git_co_changes(
        self, repo: Repository, max_commits: int = 500, max_files_per_commit: int = 25
    ) -> dict[str, list[dict[str, Any]]]:
        return self.scanner.mine_git_co_changes(
            repo, max_commits=max_commits, max_files_per_commit=max_files_per_commit
        )
