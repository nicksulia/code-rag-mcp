"""Repository, dependency, sync, and SSH key management route handlers."""

import json
from typing import Any

from ..ingestion.repo_manager import (
    DependencyCycleError,
    RepositoryOperationError,
    SelfDependencyError,
    SSHAssignment,
    UnknownRepositoryError,
    validate_sync_options,
)
from .http_utils import (
    RequestHandlerProtocol,
    RouteContext,
    _reject_json_constant,
    _unique_json_object,
)

_SSH_KEY_BODY_LIMIT = 8192
_REPO_CONFIG_BODY_LIMIT = 8192
_SYNC_BODY_LIMIT = 4096
_CONFIG_STR_FIELDS = ("repo_id", "source_type", "url_or_path", "name", "branch")
_CONFIG_ALLOWED_FIELDS = frozenset({*_CONFIG_STR_FIELDS, "auto_sync", "ssh_key_id"})


def _read_ssh_key_fields(
    handler: RequestHandlerProtocol, required: set[str]
) -> dict[str, str]:
    """Read and validate exact string fields for SSH key creation or rename."""
    body = handler._read_strict_json(_SSH_KEY_BODY_LIMIT, "ssh_key_invalid")
    if set(body) != required or any(not isinstance(body[k], str) for k in required):
        raise RepositoryOperationError("ssh_key_invalid", "ssh_validation")
    return {k: body[k] for k in required}


def handle_list_ssh_keys(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle GET /api/v1/ssh-keys."""
    try:
        manager = handler.context.service.repo_manager
        manager.require_ssh_management()
        handler._send_json(200, {"ssh_keys": manager.list_ssh_keys()})
    except Exception as error:
        handler._send_repository_error(error, phase="ssh_catalog")


def handle_create_ssh_key(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle POST /api/v1/ssh-keys."""
    try:
        service = handler.context.service
        service.repo_manager.require_ssh_management()
        body = _read_ssh_key_fields(handler, {"name", "private_key_path"})
        profile = service.register_ssh_key(body["name"], body["private_key_path"])
        handler._send_json(201, {"ssh_key": profile})
    except Exception as error:
        handler._send_repository_error(error, phase="ssh_catalog")


def handle_rename_ssh_key(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Handle PUT /api/v1/ssh-keys/{key_id}."""
    key_id = ctx.params["key_id"]
    try:
        manager = handler.context.service.repo_manager
        manager.require_ssh_management()
        body = _read_ssh_key_fields(handler, {"name"})
        handler._send_json(
            200, {"ssh_key": manager.rename_ssh_key(key_id, body["name"])}
        )
    except Exception as error:
        handler._send_repository_error(error, phase="ssh_catalog")


def handle_delete_ssh_key(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Handle DELETE /api/v1/ssh-keys/{key_id}."""
    key_id = ctx.params["key_id"]
    try:
        manager = handler.context.service.repo_manager
        manager.require_ssh_management()
        manager.delete_ssh_key(key_id)
        handler._send_json(200, {"success": True, "deleted_key_id": key_id})
    except Exception as error:
        handler._send_repository_error(error, phase="ssh_catalog")


def _cfg_invalid() -> RepositoryOperationError:
    """Build a standard repository configuration validation error."""
    return RepositoryOperationError("ssh_assignment_invalid", "save_configuration")


def _validate_config_body(body: dict[str, Any]) -> SSHAssignment | None:
    """Validate repository configuration fields and return SSH assignment."""
    if set(body) - _CONFIG_ALLOWED_FIELDS:
        raise _cfg_invalid()
    for field in _CONFIG_STR_FIELDS:
        val = body.get(field)
        if val is not None and not isinstance(val, str):
            raise _cfg_invalid()
    if not isinstance(body.get("auto_sync", True), bool):
        raise _cfg_invalid()
    if "ssh_key_id" not in body:
        return None
    ssh_key_id = body["ssh_key_id"]
    if ssh_key_id is not None and not isinstance(ssh_key_id, str):
        raise _cfg_invalid()
    return SSHAssignment(ssh_key_id=ssh_key_id)


def _send_config_error(
    handler: RequestHandlerProtocol, error: Exception, repo_id: str | None
) -> None:
    """Send a repository configuration error with config_saved defaulted to False."""
    if isinstance(error, RepositoryOperationError) and error.config_saved is None:
        error.config_saved = False
    handler._send_repository_error(
        error, repo_id, "save_configuration", configuration_operation=True
    )


def handle_create_repo(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle POST /api/v1/repos."""
    repo_id: str | None = None
    try:
        body = handler._read_strict_json(
            _REPO_CONFIG_BODY_LIMIT, "ssh_assignment_invalid"
        )
        assignment = _validate_config_body(body)
        candidate_id, url_or_path = body.get("repo_id"), body.get("url_or_path")
        source_type = body.get("source_type", "local")
        if (
            not isinstance(candidate_id, str)
            or not candidate_id
            or not isinstance(url_or_path, str)
            or not url_or_path
            or not isinstance(source_type, str)
            or source_type not in {"git", "local"}
        ):
            raise _cfg_invalid()
        repo_id = candidate_id
        repo = handler.context.service.add_repository(
            repo_id,
            body.get("name") or repo_id,
            source_type,
            url_or_path,
            body.get("branch", "main"),
            body.get("auto_sync", True),
            assignment=assignment,
        )
    except Exception as error:
        _send_config_error(handler, error, repo_id)
        return
    handler._send_json(201, {"repository": repo.to_dict()})


def handle_update_repo(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Handle PUT /api/v1/repos/{repo_id}."""
    repo_id = ctx.params["repo_id"]
    try:
        body = handler._read_strict_json(
            _REPO_CONFIG_BODY_LIMIT, "ssh_assignment_invalid"
        )
        assignment = _validate_config_body(body)
        result = handler.context.service.update_repository(
            repo_id=repo_id,
            url_or_path=body.get("url_or_path"),
            branch=body.get("branch"),
            name=body.get("name"),
            auto_sync=body.get("auto_sync", True),
            assignment=assignment,
        )
    except Exception as error:
        _send_config_error(handler, error, repo_id)
        return
    handler._send_json(200, result)


def _read_sync_options(
    handler: RequestHandlerProtocol, repo_id: str
) -> tuple[bool, bool] | None:
    """Validate Content-Length and parse strict sync options JSON."""
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except (TypeError, ValueError):
        handler._send_repository_error(
            RepositoryOperationError("invalid_sync_options", repo_id=repo_id)
        )
        return None
    if length > _SYNC_BODY_LIMIT:
        handler.close_connection = True
        safe = RepositoryOperationError("invalid_sync_options", repo_id=repo_id)
        handler._send_json(413, {**safe.to_dict(), "status": 413})
        return None
    try:
        if length < 0:
            raise ValueError
        raw = handler.rfile.read(length) if length else b""
        if len(raw) != length:
            raise ValueError
        body = (
            json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_unique_json_object,
                parse_constant=_reject_json_constant,
            )
            if raw
            else {}
        )
        if not isinstance(body, dict) or set(body) - {"force", "local_only"}:
            raise ValueError
        force, local_only = body.get("force", False), body.get("local_only", False)
        validate_sync_options(force, local_only)
    except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
        handler._send_repository_error(
            RepositoryOperationError("invalid_sync_options", repo_id=repo_id)
        )
        return None
    except RepositoryOperationError as error:
        handler._send_repository_error(error)
        return None
    return force, local_only


def handle_sync_repo(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Handle POST /api/v1/repos/{repo_id}/sync."""
    repo_id = ctx.params["repo_id"]
    options = _read_sync_options(handler, repo_id)
    if options is None:
        return
    force, local_only = options
    try:
        result = handler.context.service.sync_repository(
            repo_id, force=force, local_only=local_only
        )
    except Exception as error:
        handler._send_repository_error(error, repo_id)
        return
    handler._send_json(200, result)


def handle_list_repos(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle GET /api/v1/repos."""
    repos = handler.context.service.list_repositories()
    handler._send_json(200, {"repositories": [repo.to_dict() for repo in repos]})


def handle_delete_repo(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Handle DELETE /api/v1/repos/{repo_id}."""
    repo_id = ctx.params["repo_id"]
    if handler.context.service.delete_repository(repo_id):
        handler._send_json(200, {"success": True, "deleted_repo_id": repo_id})
    else:
        handler._send_error(404, f"Repository {repo_id} not found")


def handle_get_repo_relations(
    handler: RequestHandlerProtocol, ctx: RouteContext
) -> None:
    """Handle GET /api/v1/repos/{repo_id}/relations."""
    repo_id = ctx.params["repo_id"]
    try:
        relations = handler.context.service.repo_manager.get_repo_relations(repo_id)
        handler._send_json(200, relations)
    except UnknownRepositoryError as exc:
        handler._send_error(404, str(exc))
    except Exception as exc:
        handler._send_error(400, str(exc))


def handle_add_dependency(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Handle POST /api/v1/repos/{repo_id}/dependencies."""
    repo_id = ctx.params["repo_id"]
    body = handler._read_lenient_json()
    target = body.get("depends_on") or body.get("target_repo_id")
    if not target:
        handler._send_error(400, "Missing required field: depends_on")
        return
    try:
        dep = handler.context.service.repo_manager.add_dependency(repo_id, target)
        handler._send_json(201, {"dependency": dep.to_dict()})
    except (SelfDependencyError, DependencyCycleError, UnknownRepositoryError) as exc:
        handler._send_error(400, str(exc))
    except Exception as exc:
        handler._send_error(400, str(exc))


def handle_remove_dependency(
    handler: RequestHandlerProtocol, ctx: RouteContext
) -> None:
    """Handle DELETE /api/v1/repos/{repo_id}/dependencies/{target_repo_id}."""
    source_repo, target_repo = ctx.params["repo_id"], ctx.params["target_repo_id"]
    if handler.context.service.repo_manager.remove_dependency(source_repo, target_repo):
        handler._send_json(
            200,
            {"success": True, "removed_dependency": f"{source_repo}->{target_repo}"},
        )
    else:
        handler._send_error(
            404, f"Dependency edge '{source_repo}' -> '{target_repo}' not found"
        )
