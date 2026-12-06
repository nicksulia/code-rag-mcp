"""Machine-local OpenSSH key profile catalog and repository binding helpers."""

import contextlib
import sqlite3
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict

from ..models.schema import Repository, RepoSourceType
from .errors import RepositoryOperationError, TransferValidationError
from .project_transfer import _validate_git_address
from .ssh_support import (
    ProtectedFiles,
    SSHError,
    file_identity,
    has_controls,
    inspect_private_key,
)


class SSHAssignment(TypedDict):
    """None means clear; an absent update object preserves the binding."""

    ssh_key_id: str | None


class SSHKeyProfile(TypedDict):
    """Machine-local SSH private key metadata and bound repository IDs."""

    key_id: str
    name: str
    private_key_path: str
    fingerprint: str
    algorithm: str
    repo_ids: list[str]


def validate_ssh_name(name: Any) -> str:
    """Validate and normalize a human-readable SSH profile name."""
    if not isinstance(name, str) or has_controls(name):
        raise RepositoryOperationError("ssh_key_invalid", "ssh_validation")
    name = name.strip()
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise RepositoryOperationError("ssh_key_invalid", "ssh_validation") from None
    if not 1 <= len(name) <= 80:
        raise RepositoryOperationError("ssh_key_invalid", "ssh_validation")
    return name


def is_ssh_remote(address: str) -> bool:
    """Return True when address is a credential-free SSH or scp-style Git remote."""
    try:
        _validate_git_address(address, "url_or_path")
    except (TransferValidationError, ValueError):
        return False
    return address.startswith("ssh://") or "://" not in address


def _validate_ssh_binding_target(
    conn: sqlite3.Connection, repo: Repository, key_id: str
) -> None:
    if repo.source_type != RepoSourceType.GIT or not is_ssh_remote(repo.url_or_path):
        raise RepositoryOperationError("ssh_assignment_invalid", "save_configuration")
    if (
        conn.execute(
            "SELECT 1 FROM ssh_key_profiles WHERE key_id = ?", (key_id,)
        ).fetchone()
        is None
    ):
        raise RepositoryOperationError("ssh_key_not_found", "save_configuration")


def resolve_assignment_key_id(
    conn: sqlite3.Connection,
    repo: Repository,
    assignment: SSHAssignment | None,
) -> str | None:
    """Resolve and validate the target SSH key profile ID for a repository save."""
    current = conn.execute(
        "SELECT key_id FROM repo_ssh_keys WHERE repo_id = ?",
        (repo.repo_id,),
    ).fetchone()
    key_id = current[0] if current else None
    if assignment is not None:
        if not isinstance(assignment, dict) or set(assignment) != {"ssh_key_id"}:
            raise RepositoryOperationError(
                "ssh_assignment_invalid", "save_configuration"
            )
        key_id = assignment["ssh_key_id"]
        if key_id is not None and (not isinstance(key_id, str) or not key_id):
            raise RepositoryOperationError(
                "ssh_assignment_invalid", "save_configuration"
            )
    if key_id is not None:
        _validate_ssh_binding_target(conn, repo, key_id)
    return key_id


def persist_ssh_binding(
    conn: sqlite3.Connection,
    repo: Repository,
    key_id: str | None,
    update_binding: bool,
) -> tuple[str, str] | None:
    """Persist repository SSH key binding changes and fetch identity metadata."""
    if update_binding:
        conn.execute("DELETE FROM repo_ssh_keys WHERE repo_id = ?", (repo.repo_id,))
        if key_id is not None:
            conn.execute(
                "INSERT INTO repo_ssh_keys (repo_id, key_id) VALUES (?, ?)",
                (repo.repo_id, key_id),
            )
    repo.ssh_key_id = key_id
    if not key_id:
        return None
    row = conn.execute(
        "SELECT private_key_path, fingerprint FROM ssh_key_profiles WHERE key_id = ?",
        (key_id,),
    ).fetchone()
    return (row[0], row[1]) if row else None


class SSHKeyStore:
    """SQLite catalog of machine-local OpenSSH key profile references."""

    def __init__(
        self,
        connect_fn: Callable[[], sqlite3.Connection],
        repos_dir: Path,
        require_management_fn: Callable[[], None] | None = None,
        get_repo_fn: Callable[[str], Repository | None] | None = None,
        **callbacks: Any,
    ) -> None:
        get_repo_root_fn = callbacks.pop("get_repo_root_fn", None)
        if callbacks:
            unexpected = ", ".join(sorted(callbacks))
            raise TypeError(f"Unexpected keyword argument(s): {unexpected}")
        self._connect = connect_fn
        self.repos_dir = repos_dir
        self._require_management = require_management_fn
        self._get_repo = get_repo_fn
        self._get_repo_root = get_repo_root_fn

    def _check_management(self) -> None:
        if self._require_management is not None:
            self._require_management()

    def has_ssh_keys(self) -> bool:
        """Return True when at least one SSH key profile is registered."""
        with contextlib.closing(self._connect()) as conn:
            return (
                conn.execute("SELECT 1 FROM ssh_key_profiles LIMIT 1").fetchone()
                is not None
            )

    def list_ssh_keys(self) -> list[SSHKeyProfile]:
        """List machine-local profile metadata, never part of project transfer."""
        self._check_management()
        with contextlib.closing(self._connect()) as conn:
            return [
                self._ssh_profile(conn, row)
                for row in conn.execute(
                    "SELECT key_id, name, private_key_path, fingerprint, algorithm "
                    "FROM ssh_key_profiles ORDER BY name, key_id"
                )
            ]

    def _reject_supplied_indexed_paths(
        self, path: Path, indexed_paths: list[tuple[str, str]] | None
    ) -> None:
        if not indexed_paths or self._get_repo is None or self._get_repo_root is None:
            return
        identity = file_identity(path)
        for rid, rel_path in indexed_paths:
            repo = self._get_repo(rid)
            if repo is None:
                continue
            candidate = self._get_repo_root(repo) / rel_path
            if candidate.resolve() == path or file_identity(candidate) == identity:
                raise RepositoryOperationError("ssh_key_indexed", "ssh_validation")

    def register_ssh_key(
        self,
        name: str,
        private_key_path: str,
        indexed_paths: list[tuple[str, str]] | None = None,
    ) -> SSHKeyProfile:
        """Validate and register an external OpenSSH private key reference."""
        self._check_management()
        name = validate_ssh_name(name)
        try:
            path, fingerprint, algorithm = inspect_private_key(private_key_path)
        except SSHError as error:
            raise RepositoryOperationError(error.code, "ssh_validation") from None
        key_id = uuid.uuid4().hex
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._reject_indexed_key(conn, path)
            self._reject_supplied_indexed_paths(path, indexed_paths)
            try:
                conn.execute(
                    "INSERT INTO ssh_key_profiles VALUES (?, ?, ?, ?, ?, ?)",
                    (key_id, name, str(path), fingerprint, algorithm, time.time()),
                )
            except sqlite3.IntegrityError:
                raise RepositoryOperationError(
                    "ssh_key_conflict", "ssh_catalog"
                ) from None
        return self.get_ssh_key(key_id)

    def _reject_indexed_key(self, conn: sqlite3.Connection, path: Path) -> None:
        protection = ProtectedFiles([str(path)])
        for rid, source, address, rel_path in conn.execute(
            "SELECT r.repo_id, r.source_type, r.url_or_path, h.file_path "
            "FROM repositories r JOIN file_hashes h ON r.repo_id = h.repo_id"
        ):
            root = Path(address) if source == "local" else self.repos_dir / rid
            candidate = root / rel_path
            # Compare identity, not markers: other private files do not make
            # this candidate already indexed.
            if (
                candidate.resolve() == path
                or file_identity(candidate) in protection.identities
            ):
                raise RepositoryOperationError("ssh_key_indexed", "ssh_validation")

    def protected_files(self) -> ProtectedFiles:
        """Return protected file matcher covering all registered SSH key paths."""
        with contextlib.closing(self._connect()) as conn:
            return ProtectedFiles(
                path
                for (path,) in conn.execute(
                    "SELECT private_key_path FROM ssh_key_profiles"
                )
            )

    @staticmethod
    def _ssh_profile(conn: sqlite3.Connection, row: tuple[Any, ...]) -> SSHKeyProfile:
        return SSHKeyProfile(
            key_id=row[0],
            name=row[1],
            private_key_path=row[2],
            fingerprint=row[3],
            algorithm=row[4],
            repo_ids=[
                rid
                for (rid,) in conn.execute(
                    "SELECT repo_id FROM repo_ssh_keys WHERE key_id = ? ORDER BY repo_id",
                    (row[0],),
                )
            ],
        )

    def get_ssh_key(self, key_id: str) -> SSHKeyProfile:
        """Fetch an SSH key profile and its bound repository IDs."""
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT key_id, name, private_key_path, fingerprint, algorithm "
                "FROM ssh_key_profiles WHERE key_id = ?",
                (key_id,),
            ).fetchone()
            if row is None:
                raise RepositoryOperationError("ssh_key_not_found", "ssh_catalog")
            return self._ssh_profile(conn, row)

    def rename_ssh_key(self, key_id: str, name: str) -> SSHKeyProfile:
        """Rename an existing SSH key profile."""
        self._check_management()
        name = validate_ssh_name(name)
        with contextlib.closing(self._connect()) as conn, conn:
            if not conn.execute(
                "UPDATE ssh_key_profiles SET name = ? WHERE key_id = ?",
                (name, key_id),
            ).rowcount:
                raise RepositoryOperationError("ssh_key_not_found", "ssh_catalog")
        return self.get_ssh_key(key_id)

    def delete_ssh_key(self, key_id: str) -> None:
        """Remove an unused reference only; never unlink user files."""
        self._check_management()
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if (
                conn.execute(
                    "SELECT 1 FROM ssh_key_profiles WHERE key_id = ?", (key_id,)
                ).fetchone()
                is None
            ):
                raise RepositoryOperationError("ssh_key_not_found", "ssh_catalog")
            repo_ids = [
                rid
                for (rid,) in conn.execute(
                    "SELECT repo_id FROM repo_ssh_keys WHERE key_id = ? ORDER BY repo_id",
                    (key_id,),
                )
            ]
            if repo_ids:
                raise RepositoryOperationError(
                    "ssh_key_in_use", "ssh_catalog", repo_ids=repo_ids
                )
            conn.execute("DELETE FROM ssh_key_profiles WHERE key_id = ?", (key_id,))
