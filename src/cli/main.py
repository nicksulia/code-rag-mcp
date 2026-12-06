"""
Command-line interface (CLI) for Multi-Repository Code RAG with Advanced Indexing.
"""

import logging
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..ingestion.repo_manager import (
    RelationError,
    RepositoryOperationError,
)
from ..instance_lock import InstanceLockError, acquire_instance_lock
from ..mcp.server import run_mcp_server
from ..server.api import (
    DEFAULT_SERVER_PORT,
    resolve_server_port,
    start_server,
)
from ..service import (
    MultiRepoRAGService,
    find_legacy_v1_artifacts,
    resolve_data_dir,
)
from .embedding_check import check_and_ensure_embedding_engine
from .output import (
    _format_bytes,
    _print_cleanup_summary,
    print_repository_failure,
    print_sync_result_box,
    render_progress_bar,
)
from .parser import build_parser
from .proxy import (
    _PROXYABLE_COMMANDS,
    _discover_live_daemon_url,
    _http_json_request,
    _proxy_list,
    _proxy_search,
    _proxy_sync,
    _proxy_unload,
    _try_proxy_command,
)
from .runtime_startup import resolve_startup_runtime

__all__ = [
    "DEFAULT_SERVER_PORT",
    "_PROXYABLE_COMMANDS",
    "_discover_live_daemon_url",
    "_format_bytes",
    "_http_json_request",
    "_print_cleanup_summary",
    "_proxy_list",
    "_proxy_search",
    "_proxy_sync",
    "_proxy_unload",
    "_try_proxy_command",
    "check_and_ensure_embedding_engine",
    "cmd_add",
    "cmd_cleanup",
    "cmd_group",
    "cmd_list",
    "cmd_mcp",
    "cmd_relation",
    "cmd_search",
    "cmd_serve",
    "cmd_sync",
    "cmd_unload",
    "cmd_update",
    "ensure_index_ready",
    "main",
    "print_banner",
    "print_repository_failure",
    "render_progress_bar",
]

_REAL_SERVICE_CLASS = MultiRepoRAGService


def print_banner() -> None:
    print("=" * 65)
    print(" 🚀 Multi-Repository Code RAG Engine (OpenSpec Powered)")
    print("=" * 65)


def cmd_add(service: MultiRepoRAGService, args: Any) -> int:
    print("Registering repository...")
    try:
        repo = service.add_repository(
            repo_id=args.repo_id,
            name=args.name or args.repo_id,
            source_type=args.type,
            url_or_path=args.path,
            branch=args.branch,
            auto_sync=not args.no_sync,
            assignment={"ssh_key_id": args.ssh_key}
            if getattr(args, "ssh_key", None) is not None
            else None,
        )
    except Exception as error:
        print_repository_failure(error, configuration_operation=True)
        return 1
    print(f"✅ Repository registered: {repo.name} ({repo.status.value})")
    print(
        f"   Indexed files: {repo.total_files} | Chunks: {repo.total_chunks} | Symbols: {repo.total_symbols}"
    )
    return 0


def _prompt_sync_repo(
    service: MultiRepoRAGService, repos: List[Any]
) -> Tuple[Optional[str], bool]:
    print("\n" + "=" * 65)
    print(" 🔄 Interactive Multi-Repository Synchronizer")
    print("=" * 65)
    print(f" Embedding Engine : {service.embedding_engine.__class__.__name__}")
    if hasattr(service.embedding_engine, "model"):
        print(f" Model Target     : {service.embedding_engine.model}")
    print(f" Target Dimension : {service.embedding_engine.dimension} dims")
    print("-" * 65)
    print("Available Repositories:")
    for idx, r in enumerate(repos, start=1):
        print(
            f"  [{idx}] {r.repo_id:<30} ({r.total_files} files, {r.total_chunks} chunks)"
        )
    print(f"  [{len(repos) + 1}] 🚀 Sync All Repositories")
    print("=" * 65)
    try:
        choice = input(
            f"Select repository to sync [1-{len(repos) + 1}] (default: {len(repos) + 1}): "
        ).strip()
        if choice == "" or choice == str(len(repos) + 1):
            return None, True
        choice_idx = int(choice) - 1
        if 0 <= choice_idx < len(repos):
            return repos[choice_idx].repo_id, True
        print("❌ Invalid repository selection.", file=sys.stderr)
        return None, False
    except (KeyboardInterrupt, EOFError, ValueError):
        print("\nAborted.")
        return None, False


def _resolve_sync_targets(
    service: MultiRepoRAGService, repos: List[Any], target_repo_id: Optional[str]
) -> Optional[List[Any]]:
    if not target_repo_id:
        return repos
    try:
        resolved = service.resolve_repo_ids([target_repo_id])
        matched_repo = (
            service.repo_manager.get_repo(resolved[0])
            if resolved
            else service.repo_manager.get_repo(target_repo_id)
        )
    except Exception as error:
        print_repository_failure(error)
        return None
    if not matched_repo:
        print_repository_failure(RepositoryOperationError("repository_not_found"))
        return None
    return [matched_repo]


def _sync_single_repo(service: MultiRepoRAGService, repo: Any, args: Any) -> bool:
    print(f"\n⚡ Indexing: {repo.repo_id}")
    try:
        model_name = getattr(service.embedding_engine, "model", "subword")
        print(f"   Model: {model_name} (dim={service.embedding_engine.dimension})")
        res = service.sync_repository(
            repo_id=repo.repo_id,
            force=getattr(args, "force", False),
            progress_callback=render_progress_bar,
            local_only=getattr(args, "local_only", False),
        )
        print_sync_result_box(repo.repo_id, res, repo.total_files)
        return True
    except Exception as error:
        print(f"\nRepository: {repo.repo_id}", file=sys.stderr)
        print_repository_failure(error, repo.repo_id)
        return False


def _select_sync_repo_id(
    service: MultiRepoRAGService, repos: list[Any], args: Any
) -> tuple[str | None, bool]:
    sync_all_flag = getattr(args, "all", False) or args.repo_id in ("all", "*")
    target_repo_id = None if sync_all_flag else args.repo_id
    should_prompt = not sync_all_flag and (
        getattr(args, "interactive", False)
        or (not target_repo_id and sys.stdin.isatty())
    )
    if should_prompt:
        return _prompt_sync_repo(service, repos)
    return target_repo_id, True


def _run_sync_loop(
    service: MultiRepoRAGService, target_list: list[Any], args: Any
) -> int:
    succeeded = failed = 0
    for r in target_list:
        if not r:
            continue
        if _sync_single_repo(service, r, args):
            succeeded += 1
        else:
            failed += 1
    print(f"\nResults: {succeeded} succeeded, {failed} failed.")
    return 1 if failed else 0


def cmd_sync(service: MultiRepoRAGService, args: Any) -> int:
    try:
        repos = service.list_repositories()
    except Exception as error:
        print_repository_failure(error)
        return 1
    if not repos:
        print(
            "No repositories registered. Use `python3 main.py add <id> <path>` first."
        )
        return 1 if args.repo_id not in (None, "all", "*") else 0

    target_repo_id, ok = _select_sync_repo_id(service, repos, args)
    if not ok:
        return 1

    target_list = _resolve_sync_targets(service, repos, target_repo_id)
    if target_list is None:
        return 1
    return _run_sync_loop(service, target_list, args)


def cmd_list(service: MultiRepoRAGService, args: Any) -> None:
    repos = service.list_repositories()
    if not repos:
        print("No repositories registered.")
        return
    print(f"\nIndexed Repositories ({len(repos)}):")
    print("-" * 75)
    print(
        f"{'ID':<18} {'STATUS':<10} {'FILES':<8} {'CHUNKS':<8} {'SYMBOLS':<8} {'PATH/URL'}"
    )
    print("-" * 75)
    for r in repos:
        print(
            f"{r.repo_id:<18} {r.status.value:<10} {r.total_files:<8} {r.total_chunks:<8} {r.total_symbols:<8} {r.url_or_path}"
        )
    print("-" * 75)


def ensure_index_ready(service: MultiRepoRAGService) -> None:
    """Runs the automatic re-embed when the configured model changed."""
    stale = service.get_stale_repo_ids()
    if not stale:
        return
    print(
        f"♻️  Embedding model changed - re-embedding {len(stale)} repository(ies) "
        f"with '{service.embedding_model_name}'..."
    )
    service.reindex_stale_repos(progress_callback=render_progress_bar)
    print("\n✅ Dense index rebuilt.\n")


def _print_search_scope(scope: Any, groups: Any, expand: Any) -> None:
    if not (groups or (expand and expand != "none")):
        return
    primary_str = ", ".join(scope.primary) if scope.primary else "all"
    expanded_str = (
        ", ".join(f"{k} ({v.direction}, {v.hops}h)" for k, v in scope.expanded.items())
        if scope.expanded
        else "none"
    )
    print("🎯 Resolved Scope:")
    print(f"   Primary Repos  : {primary_str}")
    print(f"   Expanded Repos : {expanded_str}\n")


def _print_search_results(results: List[Any]) -> None:
    for idx, r in enumerate(results, start=1):
        c = r.chunk
        sym_str = f" > {c.symbol_name}" if c.symbol_name else ""
        exp_badge = (
            f" [⚡ EXPANDED: {r.relation_direction}, {r.relation_hops} hop]"
            if r.repo_relation == "expanded"
            else ""
        )
        print(
            f"[{idx}] Score: {r.score:.4f} | {c.repo_id}{exp_badge} :: {c.file_path}:L{c.start_line}-L{c.end_line}{sym_str}"
        )
        if r.related_callers:
            callers_str = ", ".join(
                f"{x['source_repo']}:{x['source_symbol']}" for x in r.related_callers
            )
            print(f"    ↳ Called by: {callers_str}")
        print(f"    {c.raw_content.splitlines()[0][:90]}")
        print()


def cmd_search(service: MultiRepoRAGService, args: Any) -> None:
    print(f'🔍 Searching codebases for: "{args.query}" (BM25F + Multi-Vector)...\n')
    ensure_index_ready(service)
    repo_ids = [args.repo] if args.repo else None
    try:
        scope = service.resolve_scope(
            repo_ids=repo_ids,
            groups=args.group,
            expand=args.expand,
            expand_depth=args.expand_depth,
        )
        _print_search_scope(scope, args.group, args.expand)
        results = service.search(
            args.query,
            repo_ids=repo_ids,
            groups=args.group,
            expand=args.expand,
            expand_depth=args.expand_depth,
            top_k=args.top_k,
        )
    except RelationError as e:
        print(f"❌ Relation error: {e}")
        sys.exit(1)

    if not results:
        print("No results found.")
        return
    _print_search_results(results)


def _cmd_group_list(service: MultiRepoRAGService, args: Any) -> None:
    groups = service.repo_manager.list_groups()
    if not groups:
        print("No repository groups configured.")
        return
    print(f"\nRepository Groups ({len(groups)}):")
    print("-" * 65)
    for g in groups:
        members_str = ", ".join(g.members) if g.members else "(no members)"
        print(f"🏷️  {g.name:<20} : {members_str}")
    print("-" * 65)


def _cmd_group_create(service: MultiRepoRAGService, args: Any) -> None:
    repos = service.resolve_repo_ids(args.repos or []) or []
    g = service.repo_manager.create_group(args.name, repos)
    print(f"✅ Created group '{g.name}' with members: {g.members}")


def _cmd_group_delete(service: MultiRepoRAGService, args: Any) -> None:
    if service.repo_manager.delete_group(args.name):
        print(f"✅ Deleted group '{args.name}'")
        return
    print(f"❌ Group '{args.name}' not found")
    sys.exit(1)


def _cmd_group_add(service: MultiRepoRAGService, args: Any) -> None:
    repos = service.resolve_repo_ids(args.repos) or []
    g = service.repo_manager.add_repos_to_group(args.name, repos)
    print(f"✅ Added {repos} to group '{g.name}'. Current members: {g.members}")


def _cmd_group_remove(service: MultiRepoRAGService, args: Any) -> None:
    repos = service.resolve_repo_ids(args.repos) or []
    for r in repos:
        service.repo_manager.remove_repo_from_group(args.name, r)
    g = service.repo_manager.get_group(args.name)
    print(
        f"✅ Removed {repos} from group '{args.name}'. Current members: {g.members if g else []}"
    )


def _cmd_group_show(service: MultiRepoRAGService, args: Any) -> None:
    members = service.repo_manager.get_group_members(args.name)
    print(
        f"Group '{args.name}' members ({len(members)}): {', '.join(members) if members else 'None'}"
    )


_GROUP_HANDLERS: Dict[str, Callable[[MultiRepoRAGService, Any], None]] = {
    "create": _cmd_group_create,
    "delete": _cmd_group_delete,
    "add": _cmd_group_add,
    "remove": _cmd_group_remove,
    "show": _cmd_group_show,
}


def cmd_group(service: MultiRepoRAGService, args: Any) -> None:
    action = args.group_action
    if not action or action == "list":
        _cmd_group_list(service, args)
        return
    handler = _GROUP_HANDLERS.get(action)
    if handler is None:
        return
    try:
        handler(service, args)
    except RelationError as e:
        print(f"❌ Relation error: {e}")
        sys.exit(1)


def _cmd_relation_list(service: MultiRepoRAGService, args: Any) -> None:
    repos = service.list_repositories()
    print("\nRepository Dependency Relations:")
    print("-" * 65)
    found = False
    for r in repos:
        deps = service.repo_manager.get_dependencies(r.repo_id)
        if deps:
            found = True
            print(f"🔗 {r.repo_id} -> depends on -> {', '.join(deps)}")
    if not found:
        print("No dependency relations declared.")
    print("-" * 65)


def _cmd_relation_add(service: MultiRepoRAGService, args: Any) -> None:
    repo = (service.resolve_repo_ids([args.repo]) or [args.repo])[0]
    dep = (service.resolve_repo_ids([args.depends_on]) or [args.depends_on])[0]
    service.repo_manager.add_dependency(repo, dep)
    print(f"✅ Added dependency: {repo} -> depends on -> {dep}")


def _cmd_relation_remove(service: MultiRepoRAGService, args: Any) -> None:
    repo = (service.resolve_repo_ids([args.repo]) or [args.repo])[0]
    dep = (service.resolve_repo_ids([args.depends_on]) or [args.depends_on])[0]
    if service.repo_manager.remove_dependency(repo, dep):
        print(f"✅ Removed dependency: {repo} -> {dep}")
        return
    print(f"❌ Dependency edge {repo} -> {dep} not found")
    sys.exit(1)


def _cmd_relation_show(service: MultiRepoRAGService, args: Any) -> None:
    repo = (service.resolve_repo_ids([args.repo]) or [args.repo])[0]
    rel = service.repo_manager.get_repo_relations(repo)
    print(f"\nRelations for repository '{repo}':")
    print(f"  🏷️ Groups       : {', '.join(rel['groups']) if rel['groups'] else 'None'}")
    print(
        f"  🔗 Depends on   : {', '.join(rel['dependencies']) if rel['dependencies'] else 'None'}"
    )
    print(
        f"  👥 Dependents   : {', '.join(rel['dependents']) if rel['dependents'] else 'None'}\n"
    )


_RELATION_HANDLERS: Dict[str, Callable[[MultiRepoRAGService, Any], None]] = {
    "add": _cmd_relation_add,
    "remove": _cmd_relation_remove,
    "show": _cmd_relation_show,
}


def cmd_relation(service: MultiRepoRAGService, args: Any) -> None:
    action = args.relation_action
    if not action or action == "list":
        _cmd_relation_list(service, args)
        return
    handler = _RELATION_HANDLERS.get(action)
    if handler is None:
        return
    try:
        handler(service, args)
    except RelationError as e:
        print(f"❌ Relation error: {e}")
        sys.exit(1)


def cmd_serve(service: MultiRepoRAGService, args: Any) -> int:
    try:
        port = resolve_server_port(getattr(args, "port", None))
    except ValueError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1

    check_and_ensure_embedding_engine(
        service, auto_pull=getattr(args, "auto_pull", False)
    )
    mcp_token = getattr(args, "mcp_token", None) or os.environ.get("MCP_AUTH_TOKEN")
    if args.host not in ("127.0.0.1", "localhost", "::1") and not mcp_token:
        print(
            f"⚠️  WARNING: the MCP endpoint /mcp is reachable on non-localhost bind "
            f"'{args.host}' with no auth token configured. Set --mcp-token or "
            f"MCP_AUTH_TOKEN to require bearer authentication, and note that tokens "
            f"sent over plain HTTP are visible to network sniffers — remote exposure "
            f"belongs behind TLS or an SSH tunnel.",
            file=sys.stderr,
        )
    authority = f"[{args.host}]" if ":" in args.host else args.host
    print("\n🚀 Starting Multi-Repository Code RAG Server...")
    print(f"   Web Dashboard: http://{authority}:{port}")
    print(f"   REST API:      http://{authority}:{port}/api/v1")
    print(f"   MCP endpoint:  http://{authority}:{port}/mcp")
    state = service.embedding_runtime_state()
    provider_label = getattr(service, "embedding_provider", "subword")
    model_label = getattr(service.embedding_engine, "model", None) or provider_label
    print(
        f"   Embedding:     {model_label} "
        f"(provider: {provider_label}, policy: {state['policy']['mode']})"
    )
    stale = service.get_stale_repo_ids()
    if stale:
        print(
            f"   ♻️  Embedding model changed: {len(stale)} repository(ies) will be "
            f"re-embedded on the first search."
        )
    print("   Press Ctrl+C to stop.\n")

    try:
        start_server(service, host=args.host, port=port, mcp_token=mcp_token)
    except OSError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_update(service: MultiRepoRAGService, args: Any) -> int:
    print("🔄 Updating repository...")
    try:
        res = service.update_repository(
            repo_id=args.repo_id,
            url_or_path=args.url,
            branch=args.branch,
            name=args.name,
            auto_sync=not args.no_sync,
            assignment=(
                {"ssh_key_id": None}
                if getattr(args, "system_ssh", False)
                else {"ssh_key_id": args.ssh_key}
                if getattr(args, "ssh_key", None) is not None
                else None
            ),
        )
        repo_data = res["repo"]
        print(f"✅ Repository '{repo_data['repo_id']}' updated successfully!")
        print(f"   Name        : {repo_data['name']}")
        print(f"   Branch      : {repo_data['branch']}")
        print(
            f"   Total Files : {repo_data['total_files']} | Chunks: {repo_data['total_chunks']} | Symbols: {repo_data['total_symbols']}"
        )
        if res.get("sync_result"):
            sync_r = res["sync_result"]
            print(
                f"   Sync Status : {sync_r['status']} ({sync_r.get('added_files', 0)} added, {sync_r.get('modified_files', 0)} modified)"
            )
        return 0
    except Exception as error:
        print_repository_failure(error, configuration_operation=True)
        return 1


def _run_direct_cleanup(
    data_dir: Optional[str], dry_run: bool, allow_multi_instance: bool
) -> int:
    """Execute legacy v1 cleanup against *data_dir* under instance lock."""
    resolved_dir = resolve_data_dir(data_dir)
    try:
        lock = acquire_instance_lock(
            resolved_dir, allow_multi_instance=allow_multi_instance
        )
    except InstanceLockError as exc:
        print(f"❌ {exc}")
        return 1
    try:
        candidates = find_legacy_v1_artifacts(resolved_dir)
        if dry_run:
            summary: Dict[str, Any] = {
                "dry_run": True,
                "candidates": candidates,
                "removed": [],
                "reclaimed_bytes": sum(int(c["size_bytes"]) for c in candidates),
            }
        else:
            removed = []
            reclaimed_bytes = 0
            for item in candidates:
                try:
                    Path(item["path"]).unlink()
                    removed.append(item)
                    reclaimed_bytes += int(item["size_bytes"])
                except OSError as exc:
                    logging.getLogger("rag.cli").warning(
                        "Could not remove legacy v1 artifact '%s': %s",
                        item["path"],
                        exc,
                    )
            summary = {
                "dry_run": False,
                "candidates": candidates,
                "removed": removed,
                "reclaimed_bytes": reclaimed_bytes,
            }
        return _print_cleanup_summary(summary, dry_run=dry_run)
    finally:
        lock.release()


def cmd_cleanup(service: MultiRepoRAGService, args: Any) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    res = service.cleanup_legacy_artifacts(dry_run=dry_run) or {}
    return _print_cleanup_summary(res, dry_run=dry_run)


def cmd_unload(service: MultiRepoRAGService, args: Any) -> None:
    provider = getattr(service, "embedding_provider", None)
    provider_label = f" ({provider})" if provider else ""
    print(f"🧹 Unloading embedding models{provider_label}...")
    res = service.unload_models()
    if res.get("busy"):
        print(
            f"⏳ Embedding model is busy ({res.get('active_operations', 0)} operation(s) in flight); "
            f"unload skipped."
        )
        return
    print("✅ Model unload complete:", res)


def cmd_mcp(service: MultiRepoRAGService, args: Any) -> None:
    run_mcp_server(data_dir=service.data_dir)


def _configure_logging(args: Any) -> None:
    is_debug = (
        args.verbose
        or args.debug
        or os.environ.get("VERBOSE")
        or os.environ.get("LOG_LEVEL") == "DEBUG"
    )
    logging.basicConfig(
        level=logging.DEBUG if is_debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def _resolve_service_runtime(args: Any) -> Dict[str, Any]:
    if args.command == "serve":
        try:
            args.port = resolve_server_port(args.port)
        except ValueError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            sys.exit(1)
        return resolve_startup_runtime(args, data_dir=args.data_dir)
    provider = (
        (args.embedding_provider or os.environ.get("EMBEDDING_PROVIDER") or "ollama")
        .strip()
        .lower()
    )
    return {
        "provider": provider,
        "model": args.embedding_model,
        "omlx_host": getattr(args, "omlx_host", None),
        "ollama_host": getattr(args, "ollama_host", None),
        "managed_process": None,
    }


def _dispatch_command(service: MultiRepoRAGService, args: Any) -> int:
    handlers: Dict[str, Callable[[MultiRepoRAGService, Any], Any]] = {
        "add": cmd_add,
        "update": cmd_update,
        "sync": cmd_sync,
        "list": cmd_list,
        "group": cmd_group,
        "relation": cmd_relation,
        "search": cmd_search,
        "serve": cmd_serve,
        "cleanup": cmd_cleanup,
        "unload": cmd_unload,
        "mcp": cmd_mcp,
    }
    handler = handlers.get(args.command)
    if handler is None:
        return 0
    result = handler(service, args)
    return int(result) if isinstance(result, int) else 0


def _create_service_or_proxy(
    args: Any, startup: dict[str, Any]
) -> MultiRepoRAGService | None:
    managed_process = startup["managed_process"]
    try:
        return MultiRepoRAGService(
            data_dir=args.data_dir,
            embedding_provider=startup["provider"],
            embedding_model=startup["model"],
            ollama_host=startup["ollama_host"],
            omlx_host=startup["omlx_host"],
            omlx_api_key=getattr(args, "omlx_api_key", None),
            reranker_provider=getattr(args, "reranker_provider", None),
            keep_alive=args.keep_alive,
            allow_multi_instance=args.allow_multi_instance,
        )
    except InstanceLockError as e:
        if managed_process is not None:
            managed_process.stop()
        proxied_exit = _try_proxy_command(args)
        if proxied_exit is not None:
            if proxied_exit:
                sys.exit(proxied_exit)
            return None
        print(f"❌ {e}")
        sys.exit(1)
    except BaseException:
        if managed_process is not None:
            managed_process.stop()
        raise


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(0)

    _configure_logging(args)

    if args.command == "cleanup" and MultiRepoRAGService is _REAL_SERVICE_CLASS:
        cleanup_exit = _run_direct_cleanup(
            data_dir=args.data_dir,
            dry_run=bool(getattr(args, "dry_run", False)),
            allow_multi_instance=bool(getattr(args, "allow_multi_instance", False)),
        )
        if cleanup_exit:
            sys.exit(cleanup_exit)
        return

    startup = _resolve_service_runtime(args)
    managed_process = startup["managed_process"]
    service = _create_service_or_proxy(args, startup)
    if service is None:
        return

    try:
        exit_code = _dispatch_command(service, args)
    finally:
        try:
            service.shutdown()
        finally:
            if managed_process is not None:
                managed_process.stop()
    if exit_code:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
