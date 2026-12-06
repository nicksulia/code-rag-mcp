"""Search, symbol lookup, graph, repo-map, file read, and model route handlers."""

from typing import Any

from ..ingestion.repo_manager import UnknownGroupError, UnknownRepositoryError
from ..service import ReindexInProgressError
from .http_utils import RequestHandlerProtocol, RouteContext


def _split_csv_param(raw_values: list[str] | None) -> list[str] | None:
    """Split repeated comma-separated query parameters into trimmed tokens."""
    if raw_values is None:
        return None
    return [
        item.strip() for part in raw_values for item in part.split(",") if item.strip()
    ]


def handle_symbol_info(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Handle GET /api/v1/symbols/{symbol_name}."""
    symbol_name = ctx.params["symbol_name"]
    repo_vals = ctx.query.get("repo_id")
    repo_id = repo_vals[0] if repo_vals else None
    info = handler.context.service.get_symbol_info(symbol_name, repo_id)
    handler._send_json(200, info)


def handle_models_status(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle GET /api/v1/models/status."""
    handler._send_json(200, handler.context.service.embedding_runtime_state())


def handle_models_unload(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle POST /api/v1/models/unload."""
    res = handler.context.service.unload_models()
    if res.get("busy"):
        handler._send_json(
            409,
            {
                "success": False,
                "busy": True,
                "active_operations": res.get("active_operations", 0),
                "error": "Embedding model is busy; unload skipped.",
                "unloaded": res,
            },
        )
        return
    handler._send_json(200, {"success": True, "unloaded": res})


def handle_cross_repo_graph(
    handler: RequestHandlerProtocol, _ctx: RouteContext
) -> None:
    """Handle GET /api/v1/graph/cross-repo."""
    links = handler.context.service.get_cross_repo_api_links()
    handler._send_json(200, {"cross_repo_links": links})


def handle_graph_impact(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Handle GET /api/v1/graph/impact."""
    target_vals = ctx.query.get("symbol_or_endpoint")
    target = target_vals[0].strip() if target_vals else ""
    if not target:
        handler._send_error(400, "Missing required query parameter: symbol_or_endpoint")
        return
    depth_vals = ctx.query.get("depth")
    depth_raw = depth_vals[0] if depth_vals else "2"
    try:
        depth = int(depth_raw)
    except (TypeError, ValueError):
        handler._send_error(400, "Invalid depth parameter: expected integer")
        return
    handler._send_json(
        200, handler.context.service.trace_cross_repo_impact(target, depth=depth)
    )


def handle_repo_map(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Handle GET /api/v1/repo-map."""
    query_vals = ctx.query.get("query")
    query = query_vals[0] if query_vals else None
    repo_ids = _split_csv_param(ctx.query.get("repos"))
    groups = _split_csv_param(ctx.query.get("groups"))
    budget_vals = ctx.query.get("token_budget")
    budget_raw = budget_vals[0] if budget_vals else None
    if budget_raw is None:
        token_budget = 2000
    else:
        try:
            token_budget = int(budget_raw)
        except (TypeError, ValueError):
            handler._send_error(400, "Invalid token_budget parameter: expected integer")
            return
    try:
        result = handler.context.service.get_repo_map(
            query=query,
            repo_ids=repo_ids,
            groups=groups,
            token_budget=token_budget,
        )
        handler._send_json(200, result)
    except (UnknownGroupError, UnknownRepositoryError) as exc:
        handler._send_error(400, str(exc))


def handle_read_file(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Handle GET /api/v1/file."""
    repo_vals = ctx.query.get("repo_id")
    path_vals = ctx.query.get("path")
    repo_id = repo_vals[0] if repo_vals else ""
    file_path = path_vals[0] if path_vals else ""
    if not repo_id or not file_path:
        handler._send_error(400, "Missing repo_id or path parameter")
        return
    content = handler.context.service.get_file_content(repo_id, file_path)
    if content is None:
        handler._send_error(404, "File not found")
        return
    handler._send_json(
        200, {"repo_id": repo_id, "file_path": file_path, "content": content}
    )


def _build_search_kwargs(body: dict[str, Any]) -> dict[str, Any]:
    """Assemble keyword arguments for MultiRepoRAGService.search."""
    search_kwargs: dict[str, Any] = {
        "query": body.get("query", ""),
        "repo_ids": body.get("repo_ids"),
        "groups": body.get("groups"),
        "expand": body.get("expand", "none"),
        "expand_depth": body.get("expand_depth", 1),
        "top_k": body.get("top_k", 8),
    }
    if body.get("session_id") is not None:
        search_kwargs["session_id"] = body["session_id"]
    if bool(body.get("diversify", False)):
        search_kwargs["diversify"] = True
    if body.get("token_budget") is not None:
        search_kwargs["token_budget"] = body["token_budget"]
    if body.get("rerank") is not None:
        search_kwargs["rerank"] = bool(body["rerank"])
    return search_kwargs


def handle_search(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle POST /api/v1/search."""
    body = handler._read_lenient_json()
    search_kwargs = _build_search_kwargs(body)
    groups = search_kwargs["groups"]
    expand = search_kwargs["expand"]
    service = handler.context.service
    try:
        scope = service.resolve_scope(
            repo_ids=search_kwargs["repo_ids"],
            groups=groups,
            expand=expand,
            expand_depth=search_kwargs["expand_depth"],
        )
        results = service.search(**search_kwargs)
        res_obj: dict[str, Any] = {
            "query": search_kwargs["query"],
            "results": [result.to_dict() for result in results],
        }
        if groups is not None or (expand is not None and expand != "none"):
            res_obj["scope"] = scope.to_dict()
        handler._send_json(200, res_obj)
    except ReindexInProgressError as exc:
        handler._send_json(503, {"error": str(exc), "status": 503, "reindexing": True})
    except (UnknownGroupError, UnknownRepositoryError) as exc:
        handler._send_error(400, str(exc))
    except Exception as exc:
        handler._send_error(500, str(exc))
