"""Credential-safe repository, relation, and project transfer exceptions."""

import logging
import re
from typing import Any

logger = logging.getLogger("rag.repository")

_OPERATION_ERRORS: dict[str, tuple[int, str]] = {
    "git_authentication_failed": (
        500,
        "Git authentication failed. Configure unattended credentials or an unlocked SSH agent outside this operation, then retry.",
    ),
    "git_host_key_failed": (
        500,
        "Git host verification failed. Verify the host and configure trusted known hosts outside this operation, then retry.",
    ),
    "git_connection_failed": (
        500,
        "Git could not connect to the remote. Check network access and remote configuration, then retry.",
    ),
    "git_timeout": (
        504,
        "Git exceeded its execution deadline. Check connectivity and unattended authentication, then retry.",
    ),
    "git_unavailable": (
        503,
        "Git could not be started. Install Git and make it available to the server, then retry.",
    ),
    "git_command_failed": (
        500,
        "A required Git command failed. Check the checkout and remote configuration, then retry.",
    ),
    "checkout_unavailable": (
        400,
        "No usable existing Git checkout with a valid HEAD is available. Complete a remote sync before indexing locally.",
    ),
    "invalid_sync_options": (
        400,
        "Sync requires an object with only optional boolean force and local_only fields.",
    ),
    "repository_not_found": (
        404,
        "The requested repository is not registered. Check the repository catalog.",
    ),
    "repository_operation_failed": (
        500,
        "The repository operation failed. Check the catalog and server configuration before retrying.",
    ),
    "ssh_key_invalid": (
        400,
        "Use a valid name and an absolute server-side OpenSSH private-key path owned by the server account, readable only by its owner.",
    ),
    "ssh_key_not_found": (
        404,
        "The selected SSH key profile does not exist. Refresh the key catalog and select an existing profile.",
    ),
    "ssh_key_conflict": (
        409,
        "This private-key path or public fingerprint is already registered.",
    ),
    "ssh_key_in_use": (
        409,
        "The SSH key is assigned to repositories. Clear their assignments before removing the reference.",
    ),
    "ssh_assignment_invalid": (
        400,
        "Select an existing key only for a credential-free SSH Git remote. Explicitly clear the assignment when switching to another transport.",
    ),
    "ssh_key_indexed": (
        409,
        "The private file is already represented in an index. Remove its source/index entry before registration; registration does not clean up indexed secrets.",
    ),
    "ssh_key_changed": (
        409,
        "The referenced key identity has changed. Register a new profile and explicitly reassign the repository.",
    ),
    "ssh_key_unavailable": (
        400,
        "The referenced key is missing or insecure. Restore its ownership, owner-only permissions and OpenSSH format outside the application.",
    ),
    "ssh_tool_unavailable": (
        503,
        "Required OpenSSH tools are unavailable. Install ssh and ssh-keygen for the server account.",
    ),
    "ssh_key_timeout": (
        504,
        "SSH key inspection exceeded its deadline. Check the server-side file and OpenSSH installation.",
    ),
    "ssh_config_unsupported": (
        400,
        "The effective SSH configuration cannot be safely isolated. Use supported OpenSSH configuration and retry.",
    ),
    "ssh_override_conflict": (
        400,
        "Managed SSH keys cannot use a custom Git SSH launcher. Remove the override or explicitly select System SSH.",
    ),
    "ssh_http_forbidden": (
        403,
        "SSH credentials and key management require a verified loopback HTTP listener. Use trusted local CLI/stdio or a matching localhost tunnel.",
    ),
    "ssh_key_body_too_large": (
        413,
        "SSH key metadata requests must not exceed 8192 bytes.",
    ),
}

_OPERATION_PHASES: set[str] = {
    "clone",
    "fetch",
    "checkout",
    "pull",
    "set_remote",
    "inspect_checkout",
    "index",
    "save_configuration",
    "ssh_catalog",
    "ssh_validation",
    "ssh_configuration",
    "http_policy",
}


class RepositoryOperationError(RuntimeError):
    """Credential-safe repository failure; no process diagnostics are retained."""

    def __init__(
        self,
        code: str = "repository_operation_failed",
        phase: str | None = None,
        repo_id: str | None = None,
        config_saved: bool | None = None,
        **extra: Any,
    ) -> None:
        exit_code: int | None = extra.pop("exit_code", None)
        repo_ids: list[str] | None = extra.pop("repo_ids", None)
        if extra:
            unexpected = ", ".join(sorted(extra))
            raise TypeError(f"Unexpected keyword argument(s): {unexpected}")
        self.code = code if code in _OPERATION_ERRORS else "repository_operation_failed"
        self.http_status, message = _OPERATION_ERRORS[self.code]
        self.phase = phase if phase in _OPERATION_PHASES else None
        # A selection can be a credential-bearing URL, not a catalog identifier.
        self.repo_id = (
            repo_id
            if isinstance(repo_id, str)
            and re.fullmatch(r"[^:/@\\\x00-\x1f\x7f]{1,128}", repo_id)
            else None
        )
        self.config_saved = config_saved
        self.exit_code = exit_code
        self.repo_ids = repo_ids
        super().__init__(message)

    def to_dict(self, include_config_saved: bool = True) -> dict[str, Any]:
        """Serialize safe error fields for API and CLI responses."""
        result: dict[str, Any] = {"error": str(self), "code": self.code}
        if self.phase is not None:
            result["phase"] = self.phase
        if self.repo_id is not None:
            result["repo_id"] = self.repo_id
        if include_config_saved and self.config_saved is not None:
            result["config_saved"] = self.config_saved
        if self.repo_ids is not None:
            result["repo_ids"] = self.repo_ids
        return result


class GitOperationError(RepositoryOperationError):
    """Typed Git subprocess failure retaining only safe category metadata."""

    def __init__(
        self,
        code: str,
        phase: str,
        repo_id: str | None = None,
        exit_code: int | None = None,
        **extra: Any,
    ) -> None:
        missing_branch = bool(extra.pop("missing_branch", False))
        if extra:
            unexpected = ", ".join(sorted(extra))
            raise TypeError(f"Unexpected keyword argument(s): {unexpected}")
        super().__init__(code, phase, repo_id, exit_code=exit_code)
        self.missing_branch = missing_branch


def safe_operation_error(
    error: Exception,
    repo_id: str | None = None,
    phase: str = "index",
    config_saved: bool | None = None,
) -> RepositoryOperationError:
    """Project unexpected failures without logging exception text or tracebacks."""
    if isinstance(error, RepositoryOperationError):
        safe = error
    else:
        safe = RepositoryOperationError(phase=phase, repo_id=repo_id)
        logger.error(
            "Repository operation failed: repo=%s phase=%s code=%s type=%s",
            safe.repo_id,
            safe.phase,
            safe.code,
            type(error).__name__,
        )
    if config_saved is not None:
        safe.config_saved = config_saved
    return safe


def validate_sync_options(force: bool, local_only: bool) -> None:
    """Ensure sync flags are strictly booleans."""
    if not isinstance(force, bool) or not isinstance(local_only, bool):
        raise RepositoryOperationError("invalid_sync_options")


class RelationError(Exception):
    """Base exception for repository relation errors."""


class UnknownRepositoryError(RelationError):
    """Raised when referencing a repository not registered in the catalog."""

    def __init__(self, repo_id: str) -> None:
        super().__init__(f"Repository '{repo_id}' is not registered.")
        self.repo_id = repo_id


class UnknownGroupError(RelationError):
    """Raised when referencing a repository group that does not exist."""

    def __init__(self, group_name: str) -> None:
        super().__init__(f"Group '{group_name}' does not exist.")
        self.group_name = group_name


class DuplicateGroupError(RelationError):
    """Raised when creating a repository group whose name already exists."""

    def __init__(self, group_name: str) -> None:
        super().__init__(f"Group '{group_name}' already exists.")
        self.group_name = group_name


class SelfDependencyError(RelationError):
    """Raised when a repository is configured to depend on itself."""

    def __init__(self, repo_id: str) -> None:
        super().__init__(f"Repository '{repo_id}' cannot depend on itself.")
        self.repo_id = repo_id


class DependencyCycleError(RelationError):
    """Raised when adding a dependency edge would create a cycle."""

    def __init__(self, repo_id: str, depends_on_repo_id: str) -> None:
        super().__init__(
            f"Adding dependency '{repo_id}' -> '{depends_on_repo_id}' would create a cycle."
        )
        self.repo_id = repo_id
        self.depends_on_repo_id = depends_on_repo_id


class TransferValidationError(ValueError):
    """Configuration cannot be represented by the transfer contract."""


class TransferConflictError(Exception):
    """Raised when a project import conflicts with existing repository configs."""

    def __init__(self, summary: Any) -> None:
        self.summary = summary
        super().__init__(
            "Repository configuration conflicts: "
            + ", ".join(conflict["repo_id"] for conflict in summary["conflicts"])
        )
