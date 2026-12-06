import logging
from collections.abc import Callable
from typing import Any

from ..ingestion.repo_manager import RepositoryOperationError, validate_sync_options
from ..service import MultiRepoRAGService

logger = logging.getLogger("rag.mcp")

ToolHandler = Callable[[MultiRepoRAGService, dict[str, Any]], Any]


def _parse_search_limit(limit_raw: Any) -> int:
    try:
        limit = int(limit_raw) if limit_raw is not None else 8
    except (ValueError, TypeError):
        return 8
    return limit if limit > 0 else 8


def _resolve_single_repo(service: MultiRepoRAGService, raw_repo: str) -> str:
    return (service.resolve_repo_ids([raw_repo]) or [raw_repo])[0]


def _require_group_arg(args: dict[str, Any], action: str) -> str:
    group_name = args.get("group")
    if not group_name:
        raise ValueError(f"Missing required argument: 'group' for {action}")
    return group_name


def _require_repos_arg(args: dict[str, Any], action: str) -> list[str]:
    raw_repos = args.get("repos", [])
    if not raw_repos:
        raise ValueError(f"Missing required argument: 'repos' for {action}")
    return raw_repos


def _resolve_dependency_pair(
    service: MultiRepoRAGService, args: dict[str, Any], action: str
) -> tuple[str, str]:
    raw_repo = args.get("repo")
    raw_dep = args.get("depends_on")
    if not raw_repo or not raw_dep:
        raise ValueError(
            f"Missing required arguments: 'repo' and 'depends_on' for {action}"
        )
    return (
        _resolve_single_repo(service, raw_repo),
        _resolve_single_repo(service, raw_dep),
    )


def _handle_search_codebases(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> dict[str, Any]:
    query = args.get("query", "")
    repos = args.get("repos")
    groups = args.get("groups")
    expand = args.get("expand", "none")
    expand_depth = args.get("expand_depth", 1)
    limit = _parse_search_limit(args.get("limit"))

    scope = service.resolve_scope(
        repo_ids=repos, groups=groups, expand=expand, expand_depth=expand_depth
    )
    search_kwargs: dict[str, Any] = {
        "query": query,
        "repo_ids": repos,
        "groups": groups,
        "expand": expand,
        "expand_depth": expand_depth,
        "top_k": limit,
    }
    if args.get("session_id") is not None:
        search_kwargs["session_id"] = args["session_id"]
    if bool(args.get("diversify", False)):
        search_kwargs["diversify"] = True
    if args.get("token_budget") is not None:
        search_kwargs["token_budget"] = args["token_budget"]
    if args.get("rerank") is not None:
        search_kwargs["rerank"] = bool(args["rerank"])

    results = service.search(**search_kwargs)
    logger.debug("MCP search_codebases: found %d results", len(results))
    res_obj: dict[str, Any] = {"results": [r.to_dict() for r in results]}
    if groups is not None or (expand is not None and expand != "none"):
        res_obj["scope"] = scope.to_dict()
    return res_obj


def _action_create_group(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> dict[str, Any]:
    group_name = _require_group_arg(args, "create_group")
    raw_repos = args.get("repos", [])
    resolved_repos = service.resolve_repo_ids(raw_repos) if raw_repos else []
    group = service.repo_manager.create_group(group_name, resolved_repos)
    return {"group": group.to_dict()}


def _action_delete_group(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> dict[str, Any]:
    group_name = _require_group_arg(args, "delete_group")
    ok = service.repo_manager.delete_group(group_name)
    return {"success": ok, "deleted_group": group_name}


def _action_add_to_group(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> dict[str, Any]:
    group_name = _require_group_arg(args, "add_to_group")
    raw_repos = _require_repos_arg(args, "add_to_group")
    resolved_repos = service.resolve_repo_ids(raw_repos) or []
    group = service.repo_manager.add_repos_to_group(group_name, resolved_repos)
    return {"group": group.to_dict()}


def _action_remove_from_group(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> dict[str, Any]:
    group_name = _require_group_arg(args, "remove_from_group")
    raw_repos = _require_repos_arg(args, "remove_from_group")
    resolved_repos = service.resolve_repo_ids(raw_repos) or []
    removed_count = sum(
        1
        for r in resolved_repos
        if service.repo_manager.remove_repo_from_group(group_name, r)
    )
    return {"success": True, "removed_count": removed_count}


def _action_add_dependency(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> dict[str, Any]:
    resolved_repo, resolved_dep = _resolve_dependency_pair(
        service, args, "add_dependency"
    )
    dep = service.repo_manager.add_dependency(resolved_repo, resolved_dep)
    return {"dependency": dep.to_dict()}


def _action_remove_dependency(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> dict[str, Any]:
    resolved_repo, resolved_dep = _resolve_dependency_pair(
        service, args, "remove_dependency"
    )
    ok = service.repo_manager.remove_dependency(resolved_repo, resolved_dep)
    return {
        "success": ok,
        "removed_dependency": f"{resolved_repo}->{resolved_dep}",
    }


_RELATION_ACTION_HANDLERS: dict[str, ToolHandler] = {
    "create_group": _action_create_group,
    "delete_group": _action_delete_group,
    "add_to_group": _action_add_to_group,
    "remove_from_group": _action_remove_from_group,
    "add_dependency": _action_add_dependency,
    "remove_dependency": _action_remove_dependency,
}


def _handle_manage_repository_relations(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> dict[str, Any]:
    action = args.get("action")
    if not action:
        raise ValueError("Missing required argument: 'action'")
    handler = _RELATION_ACTION_HANDLERS.get(action)
    if handler is None:
        raise ValueError(f"Unknown action for manage_repository_relations: '{action}'")
    return handler(service, args)


def _handle_get_repository_relations(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> dict[str, Any]:
    raw_repo = args.get("repo")
    if raw_repo:
        resolved_repo = _resolve_single_repo(service, raw_repo)
        return service.repo_manager.get_repo_relations(resolved_repo)
    groups = service.repo_manager.list_groups()
    repos = service.list_repositories()
    all_deps = [
        {"repo_id": r.repo_id, "depends_on": d}
        for r in repos
        for d in service.repo_manager.get_dependencies(r.repo_id)
    ]
    return {
        "groups": [g.to_dict() for g in groups],
        "dependencies": all_deps,
    }


def _handle_get_symbol_info(service: MultiRepoRAGService, args: dict[str, Any]) -> Any:
    return service.get_symbol_info(args.get("symbol_name", ""), args.get("repo_id"))


def _handle_get_cross_repo_api_links(
    service: MultiRepoRAGService, _args: dict[str, Any]
) -> dict[str, Any]:
    return {"links": service.get_cross_repo_api_links()}


def _handle_trace_cross_repo_impact(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> Any:
    target = args.get("symbol_or_endpoint")
    if not isinstance(target, str) or not target.strip():
        raise ValueError("Missing required argument: 'symbol_or_endpoint'")
    depth = args.get("depth", 2)
    return service.trace_cross_repo_impact(
        symbol_or_endpoint=target.strip(),
        depth=2 if depth is None else depth,
    )


def _handle_get_repo_map(service: MultiRepoRAGService, args: dict[str, Any]) -> Any:
    token_budget = args.get("token_budget", 2000)
    return service.get_repo_map(
        query=args.get("query"),
        repo_ids=args.get("repos"),
        token_budget=2000 if token_budget is None else token_budget,
    )


def _handle_list_repositories(
    service: MultiRepoRAGService, _args: dict[str, Any]
) -> dict[str, Any]:
    repos = service.list_repositories()
    return {"repositories": [r.to_dict() for r in repos]}


def _handle_update_repository(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> Any:
    assignment = {"ssh_key_id": args["ssh_key_id"]} if "ssh_key_id" in args else None
    return service.update_repository(
        repo_id=args.get("repo_id"),  # type: ignore[arg-type]
        url_or_path=args.get("url"),
        branch=args.get("branch"),
        name=args.get("name"),
        auto_sync=args.get("auto_sync", True),
        assignment=assignment,
    )


def _handle_sync_repository(service: MultiRepoRAGService, args: dict[str, Any]) -> Any:
    repo_id = args.get("repo_id")
    force = args.get("force", False)
    local_only = args.get("local_only", False)
    validate_sync_options(force, local_only)
    if not repo_id:
        raise RepositoryOperationError("repository_not_found")
    return service.sync_repository(repo_id=repo_id, force=force, local_only=local_only)


def _handle_read_file(
    service: MultiRepoRAGService, args: dict[str, Any]
) -> dict[str, Any]:
    repo_id = args.get("repo_id")
    if not repo_id:
        raise ValueError("Missing required argument: 'repo_id'")
    file_path = args.get("path")
    if not file_path:
        raise ValueError("Missing required argument: 'path'")
    content = service.get_file_content(repo_id, file_path)
    if content is None:
        return {
            "error": "File not found",
            "repo_id": repo_id,
            "file_path": file_path,
        }
    return {"repo_id": repo_id, "file_path": file_path, "content": content}


TOOL_HANDLERS: dict[str, ToolHandler] = {
    "search_codebases": _handle_search_codebases,
    "manage_repository_relations": _handle_manage_repository_relations,
    "get_repository_relations": _handle_get_repository_relations,
    "get_symbol_definition": _handle_get_symbol_info,
    "get_call_hierarchy": _handle_get_symbol_info,
    "get_cross_repo_api_links": _handle_get_cross_repo_api_links,
    "trace_cross_repo_impact": _handle_trace_cross_repo_impact,
    "get_repo_map": _handle_get_repo_map,
    "list_repositories": _handle_list_repositories,
    "update_repository": _handle_update_repository,
    "sync_repository": _handle_sync_repository,
    "read_file": _handle_read_file,
}
