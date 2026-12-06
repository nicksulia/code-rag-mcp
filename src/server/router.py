"""Declarative per-verb HTTP routing tables matching raw URL paths first."""

import re
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass

from .http_utils import RequestHandlerProtocol, RouteContext
from .mcp_http import handle_mcp_post, send_mcp_method_not_allowed
from .routes_groups import (
    handle_add_group_members,
    handle_create_group,
    handle_delete_group,
    handle_list_groups,
    handle_remove_group_member,
)
from .routes_query import (
    handle_cross_repo_graph,
    handle_graph_impact,
    handle_models_status,
    handle_models_unload,
    handle_read_file,
    handle_repo_map,
    handle_search,
    handle_symbol_info,
)
from .routes_repos import (
    handle_add_dependency,
    handle_create_repo,
    handle_create_ssh_key,
    handle_delete_repo,
    handle_delete_ssh_key,
    handle_get_repo_relations,
    handle_list_repos,
    handle_list_ssh_keys,
    handle_remove_dependency,
    handle_rename_ssh_key,
    handle_sync_repo,
    handle_update_repo,
)
from .routes_transfer import handle_project_export, handle_project_import
from .static import serve_static_request

RouteHandler = Callable[[RequestHandlerProtocol, RouteContext], None]


@dataclass(frozen=True)
class VerbDispatchTable:
    """Declarative route dispatch table for a single HTTP verb."""

    exact: dict[str, RouteHandler]
    patterns: tuple[tuple[re.Pattern[str], RouteHandler], ...]
    fallback: RouteHandler


def _not_found(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Send a 404 response for unmatched API endpoints."""
    handler._send_error(404, "Endpoint Not Found")


ROUTES: dict[str, VerbDispatchTable] = {
    "GET": VerbDispatchTable(
        exact={
            "/api/v1/ssh-keys": handle_list_ssh_keys,
            "/mcp": send_mcp_method_not_allowed,
            "/api/v1/projects/export": handle_project_export,
            "/api/v1/repos": handle_list_repos,
            "/api/v1/groups": handle_list_groups,
            "/api/v1/models/status": handle_models_status,
            "/api/v1/graph/cross-repo": handle_cross_repo_graph,
            "/api/v1/graph/impact": handle_graph_impact,
            "/api/v1/repo-map": handle_repo_map,
            "/api/v1/file": handle_read_file,
        },
        patterns=(
            (
                re.compile(r"^/api/v1/repos/(?P<repo_id>[^/]+)/relations$"),
                handle_get_repo_relations,
            ),
            (
                re.compile(r"^/api/v1/symbols/(?P<symbol_name>.*)$"),
                handle_symbol_info,
            ),
        ),
        fallback=serve_static_request,
    ),
    "POST": VerbDispatchTable(
        exact={
            "/api/v1/ssh-keys": handle_create_ssh_key,
            "/api/v1/repos": handle_create_repo,
            "/mcp": handle_mcp_post,
            "/api/v1/projects/import": handle_project_import,
            "/api/v1/groups": handle_create_group,
            "/api/v1/search": handle_search,
            "/api/v1/models/unload": handle_models_unload,
        },
        patterns=(
            (
                re.compile(r"^/api/v1/repos/(?P<repo_id>[^/]+)/sync$"),
                handle_sync_repo,
            ),
            (
                re.compile(r"^/api/v1/groups/(?P<group_name>[^/]+)/members$"),
                handle_add_group_members,
            ),
            (
                re.compile(r"^/api/v1/repos/(?P<repo_id>[^/]+)/dependencies$"),
                handle_add_dependency,
            ),
        ),
        fallback=_not_found,
    ),
    "PUT": VerbDispatchTable(
        exact={},
        patterns=(
            (
                re.compile(r"^/api/v1/ssh-keys/(?P<key_id>.*)$"),
                handle_rename_ssh_key,
            ),
            (
                re.compile(r"^/api/v1/repos/(?P<repo_id>[^/]*)/?$"),
                handle_update_repo,
            ),
        ),
        fallback=_not_found,
    ),
    "DELETE": VerbDispatchTable(
        exact={
            "/mcp": send_mcp_method_not_allowed,
        },
        patterns=(
            (
                re.compile(r"^/api/v1/ssh-keys/(?P<key_id>.*)$"),
                handle_delete_ssh_key,
            ),
            (
                re.compile(
                    r"^/api/v1/groups/(?P<group_name>[^/]+)/members/(?P<repo_id>[^/]+)$"
                ),
                handle_remove_group_member,
            ),
            (
                re.compile(r"^/api/v1/groups/(?P<group_name>.*)$"),
                handle_delete_group,
            ),
            (
                re.compile(
                    r"^/api/v1/repos/(?P<repo_id>[^/]+)/dependencies/(?P<target_repo_id>[^/]+)$"
                ),
                handle_remove_dependency,
            ),
            (
                re.compile(r"^/api/v1/repos/(?P<repo_id>[^/]*)/?$"),
                handle_delete_repo,
            ),
        ),
        fallback=_not_found,
    ),
}


def dispatch_request(handler: RequestHandlerProtocol, method: str) -> None:
    """Match raw request path before unquoting segments and invoke route handler."""
    parsed_url = urllib.parse.urlparse(handler.path)
    raw_path = parsed_url.path
    query = urllib.parse.parse_qs(parsed_url.query)
    table = ROUTES.get(method)
    if table is None:
        handler._send_error(405, "Method Not Allowed")
        return
    exact_handler = table.exact.get(raw_path)
    if exact_handler is not None:
        exact_handler(handler, RouteContext(raw_path, query, {}))
        return
    for pattern, route_handler in table.patterns:
        match = pattern.match(raw_path)
        if match is not None:
            params = {
                key: urllib.parse.unquote(value)
                for key, value in match.groupdict().items()
            }
            route_handler(handler, RouteContext(raw_path, query, params))
            return
    table.fallback(handler, RouteContext(raw_path, query, {}))
