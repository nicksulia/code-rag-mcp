"""Repository group CRUD and membership route handlers."""

from ..ingestion.repo_manager import (
    DuplicateGroupError,
    UnknownGroupError,
    UnknownRepositoryError,
)
from .http_utils import RequestHandlerProtocol, RouteContext


def handle_list_groups(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle GET /api/v1/groups."""
    groups = handler.context.service.repo_manager.list_groups()
    handler._send_json(200, {"groups": [group.to_dict() for group in groups]})


def handle_create_group(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle POST /api/v1/groups."""
    body = handler._read_lenient_json()
    name = body.get("name")
    repo_ids = body.get("repo_ids", [])
    if not name:
        handler._send_error(400, "Missing required field: name")
        return
    try:
        group = handler.context.service.repo_manager.create_group(name, repo_ids)
        handler._send_json(201, {"group": group.to_dict()})
    except (DuplicateGroupError, UnknownRepositoryError) as exc:
        handler._send_error(400, str(exc))
    except Exception as exc:
        handler._send_error(400, str(exc))


def handle_add_group_members(
    handler: RequestHandlerProtocol, ctx: RouteContext
) -> None:
    """Handle POST /api/v1/groups/{group_name}/members."""
    group_name = ctx.params["group_name"]
    body = handler._read_lenient_json()
    repo_ids = body.get("repo_ids", [])
    if not isinstance(repo_ids, list):
        handler._send_error(400, "repo_ids must be a list")
        return
    try:
        group = handler.context.service.repo_manager.add_repos_to_group(
            group_name, repo_ids
        )
        handler._send_json(200, {"group": group.to_dict()})
    except Exception as exc:
        handler._send_error(400, str(exc))


def handle_remove_group_member(
    handler: RequestHandlerProtocol, ctx: RouteContext
) -> None:
    """Handle DELETE /api/v1/groups/{group_name}/members/{repo_id}."""
    group_name = ctx.params["group_name"]
    member_repo_id = ctx.params["repo_id"]
    try:
        removed = handler.context.service.repo_manager.remove_repo_from_group(
            group_name, member_repo_id
        )
    except UnknownGroupError as exc:
        handler._send_error(404, str(exc))
        return
    except Exception as exc:
        handler._send_error(400, str(exc))
        return
    if removed:
        handler._send_json(200, {"success": True, "removed_repo_id": member_repo_id})
    else:
        handler._send_error(
            404, f"Member '{member_repo_id}' not found in group '{group_name}'"
        )


def handle_delete_group(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Handle DELETE /api/v1/groups/{group_name}."""
    group_name = ctx.params["group_name"]
    if handler.context.service.repo_manager.delete_group(group_name):
        handler._send_json(200, {"success": True, "deleted_group": group_name})
    else:
        handler._send_error(404, f"Group '{group_name}' not found")
