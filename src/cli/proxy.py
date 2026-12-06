"""Loopback HTTP daemon discovery and CLI command proxying."""

import contextlib
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from ..ingestion.repo_manager import RepositoryOperationError
from ..instance_lock import read_lock_owner
from ..server.api import listener_is_loopback
from ..service import resolve_data_dir
from .output import print_repository_failure, print_sync_result_box

_PROXYABLE_COMMANDS = frozenset({"search", "list", "sync", "unload"})


def _parse_http_error_body(err: urllib.error.HTTPError) -> dict[str, Any]:
    raw = ""
    with contextlib.suppress(Exception):
        raw = err.read().decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw) if raw.strip() else {}
        return parsed if isinstance(parsed, dict) else {"error": raw}
    except ValueError:
        return {"error": raw or str(err)}


def _http_json_request(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, Any]]:
    """Issue an HTTP JSON request to a loopback daemon and return `(status, data)`."""
    data_bytes = (
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if payload is not None
        else None
    )
    headers = {"Accept": "application/json"}
    if data_bytes is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    if urllib.parse.urlsplit(req.full_url).scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {req.full_url}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310  # http/https scheme validated
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return int(status), parsed if isinstance(parsed, dict) else {}
    except urllib.error.HTTPError as err:
        return int(err.code), _parse_http_error_body(err)


def _discover_live_daemon_url(data_dir: str | None) -> str | None:
    """Inspect `.rag-instance.lock` for a loopback HTTP endpoint responding 200."""
    resolved = resolve_data_dir(data_dir)
    owner = read_lock_owner(resolved)
    http_host = owner.get("http_host")
    http_port = owner.get("http_port")

    if not isinstance(http_host, str) or not http_host.strip():
        return None
    if (
        not isinstance(http_port, int)
        or isinstance(http_port, bool)
        or not (1 <= http_port <= 65535)
    ):
        return None

    clean_host = http_host.strip()
    if clean_host.startswith("[") and clean_host.endswith("]"):
        bare_host = clean_host[1:-1]
    else:
        bare_host = clean_host

    try:
        if not listener_is_loopback(bare_host):
            return None
    except Exception:
        return None

    authority = f"[{bare_host}]" if ":" in bare_host else bare_host
    base_url = f"http://{authority}:{http_port}"

    try:
        status, _ = _http_json_request(
            f"{base_url}/api/v1/models/status", method="GET", timeout=2.0
        )
    except Exception:
        return None

    return base_url if status == 200 else None


def _proxy_list(base_url: str, args: Any) -> int:
    try:
        status, data = _http_json_request(f"{base_url}/api/v1/repos", method="GET")
    except Exception as err:
        print(f"❌ Failed to query running daemon: {err}", file=sys.stderr)
        return 1
    if status != 200:
        print(
            f"❌ Daemon error listing repositories: {data.get('error', f'HTTP {status}')}",
            file=sys.stderr,
        )
        return 1

    repos = data.get("repositories", [])
    if not repos:
        print("No repositories registered.")
        return 0
    print(f"\nIndexed Repositories ({len(repos)}):")
    print("-" * 75)
    print(
        f"{'ID':<18} {'STATUS':<10} {'FILES':<8} {'CHUNKS':<8} {'SYMBOLS':<8} {'PATH/URL'}"
    )
    print("-" * 75)
    for r in repos:
        print(
            f"{r.get('repo_id', ''):<18} {r.get('status', ''):<10} "
            f"{r.get('total_files', 0):<8} {r.get('total_chunks', 0):<8} "
            f"{r.get('total_symbols', 0):<8} {r.get('url_or_path', '')}"
        )
    print("-" * 75)
    return 0


def _print_proxy_scope(scope: Any, args: Any) -> None:
    if not isinstance(scope, dict):
        return
    if not (args.group or (args.expand and args.expand != "none")):
        return
    primary = scope.get("primary")
    expanded = scope.get("expanded") or []
    primary_str = ", ".join(primary) if primary else "all"
    expanded_str = (
        ", ".join(
            f"{item['repo_id']} ({item['direction']}, {item['hops']}h)"
            for item in expanded
        )
        if expanded
        else "none"
    )
    print("🎯 Resolved Scope:")
    print(f"   Primary Repos  : {primary_str}")
    print(f"   Expanded Repos : {expanded_str}\n")


def _print_proxy_search_results(results: list[dict[str, Any]]) -> None:
    for idx, r in enumerate(results, start=1):
        c = r.get("chunk") or {}
        sym_str = f" > {c['symbol_name']}" if c.get("symbol_name") else ""
        exp_badge = (
            f" [⚡ EXPANDED: {r.get('relation_direction')}, {r.get('relation_hops')} hop]"
            if r.get("repo_relation") == "expanded"
            else ""
        )
        print(
            f"[{idx}] Score: {float(r.get('score', 0.0)):.4f} | "
            f"{c.get('repo_id', '')}{exp_badge} :: "
            f"{c.get('file_path', '')}:L{c.get('start_line', 0)}-L{c.get('end_line', 0)}{sym_str}"
        )
        callers = r.get("related_callers") or []
        if callers:
            callers_str = ", ".join(
                f"{x['source_repo']}:{x['source_symbol']}" for x in callers
            )
            print(f"    ↳ Called by: {callers_str}")
        raw_lines = (c.get("raw_content") or "").splitlines()
        preview = raw_lines[0][:90] if raw_lines else ""
        print(f"    {preview}")
        print()


def _proxy_search(base_url: str, args: Any) -> int:
    print(f'🔍 Searching codebases for: "{args.query}" (BM25F + Multi-Vector)...\n')
    payload: dict[str, Any] = {
        "query": args.query,
        "repo_ids": [args.repo] if args.repo else None,
        "groups": args.group,
        "expand": args.expand,
        "expand_depth": args.expand_depth,
        "top_k": args.top_k,
    }
    try:
        status, data = _http_json_request(
            f"{base_url}/api/v1/search",
            method="POST",
            payload=payload,
            timeout=120.0,
        )
    except Exception as err:
        print(f"❌ Failed to query running daemon: {err}", file=sys.stderr)
        return 1

    if status == 400:
        print(f"❌ Relation error: {data.get('error', 'Bad request')}")
        return 1
    if status != 200:
        print(f"❌ Search error: {data.get('error', f'HTTP {status}')}")
        return 1

    _print_proxy_scope(data.get("scope"), args)
    results = data.get("results", [])
    if not results:
        print("No results found.")
        return 0
    _print_proxy_search_results(results)
    return 0


def _prompt_proxy_sync_repo(
    repos: list[dict[str, Any]],
) -> tuple[str | None, bool]:
    print("\n" + "=" * 65)
    print(" 🔄 Interactive Multi-Repository Synchronizer (via running daemon)")
    print("=" * 65)
    print("Available Repositories:")
    for idx, r in enumerate(repos, start=1):
        print(
            f"  [{idx}] {r.get('repo_id', ''):<30} "
            f"({r.get('total_files', 0)} files, {r.get('total_chunks', 0)} chunks)"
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
            return repos[choice_idx].get("repo_id"), True
        print("❌ Invalid repository selection.", file=sys.stderr)
        return None, False
    except (KeyboardInterrupt, EOFError, ValueError):
        print("\nAborted.")
        return None, False


def _resolve_proxy_sync_targets(
    repos: list[dict[str, Any]], target_repo_id: str | None
) -> list[dict[str, Any]] | None:
    if not target_repo_id:
        return repos
    needle = target_repo_id.strip().lower()
    matched_repo = next(
        (
            r
            for r in repos
            if r.get("repo_id") == target_repo_id
            or (r.get("repo_id") or "").lower() == needle
            or (r.get("name") or "").lower() == needle
        ),
        None,
    )
    if not matched_repo:
        print_repository_failure(RepositoryOperationError("repository_not_found"))
        return None
    return [matched_repo]


def _sync_single_proxy_repo(base_url: str, repo: dict[str, Any], args: Any) -> bool:
    rid = repo.get("repo_id")
    print(f"\n⚡ Indexing: {rid}")
    sync_url = f"{base_url}/api/v1/repos/{urllib.parse.quote(str(rid), safe='')}/sync"
    payload = {
        "force": bool(getattr(args, "force", False)),
        "local_only": bool(getattr(args, "local_only", False)),
    }
    try:
        s_status, res = _http_json_request(
            sync_url, method="POST", payload=payload, timeout=300.0
        )
        if s_status != 200:
            print(f"\nRepository: {rid}", file=sys.stderr)
            err = RepositoryOperationError(
                code=res.get("code", "repository_operation_failed"),
                phase=res.get("phase"),
                repo_id=rid,
            )
            print_repository_failure(err, rid)
            return False
        total_files = res.get("total_files", repo.get("total_files", 0))
        print_sync_result_box(str(rid), res, total_files)
        return True
    except Exception as err:
        print(f"\nRepository: {rid}", file=sys.stderr)
        print_repository_failure(err, rid)
        return False


def _select_proxy_sync_repo_id(
    repos: list[dict[str, Any]], args: Any
) -> tuple[str | None, bool]:
    sync_all_flag = getattr(args, "all", False) or args.repo_id in ("all", "*")
    target_repo_id = None if sync_all_flag else args.repo_id
    should_prompt = not sync_all_flag and (
        getattr(args, "interactive", False)
        or (not target_repo_id and sys.stdin.isatty())
    )
    if should_prompt:
        return _prompt_proxy_sync_repo(repos)
    return target_repo_id, True


def _run_proxy_sync_loop(
    base_url: str, target_list: list[dict[str, Any]], args: Any
) -> int:
    succeeded = failed = 0
    for r in target_list:
        if not r.get("repo_id"):
            continue
        if _sync_single_proxy_repo(base_url, r, args):
            succeeded += 1
        else:
            failed += 1
    print(f"\nResults: {succeeded} succeeded, {failed} failed.")
    return 1 if failed else 0


def _proxy_sync(base_url: str, args: Any) -> int:
    try:
        status, data = _http_json_request(f"{base_url}/api/v1/repos", method="GET")
    except Exception as err:
        print_repository_failure(err)
        return 1
    if status != 200:
        print_repository_failure(
            RepositoryOperationError("repository_operation_failed")
        )
        return 1

    repos = data.get("repositories", [])
    if not repos:
        print(
            "No repositories registered. Use `python3 main.py add <id> <path>` first."
        )
        return 1 if args.repo_id not in (None, "all", "*") else 0

    target_repo_id, ok = _select_proxy_sync_repo_id(repos, args)
    if not ok:
        return 1

    target_list = _resolve_proxy_sync_targets(repos, target_repo_id)
    if target_list is None:
        return 1
    return _run_proxy_sync_loop(base_url, target_list, args)


def _proxy_unload(base_url: str, args: Any) -> int:
    print("🧹 Unloading embedding models via running daemon...")
    try:
        status, data = _http_json_request(
            f"{base_url}/api/v1/models/unload", method="POST", payload={}
        )
    except Exception as err:
        print(f"❌ Failed to unload models via running daemon: {err}", file=sys.stderr)
        return 1

    if status == 409 or data.get("busy"):
        print(
            f"⏳ Embedding model is busy ({data.get('active_operations', 0)} operation(s) in flight); "
            f"unload skipped."
        )
        return 0
    if status != 200:
        print(
            f"❌ Model unload failed: {data.get('error', f'HTTP {status}')}",
            file=sys.stderr,
        )
        return 1
    print("✅ Model unload complete:", data.get("unloaded", data))
    return 0


def _try_proxy_command(args: Any) -> int | None:
    """Delegate a read/sync/unload CLI command to a live loopback HTTP daemon."""
    if args.command not in _PROXYABLE_COMMANDS:
        return None
    base_url = _discover_live_daemon_url(args.data_dir)
    if not base_url:
        return None
    handlers = {
        "list": _proxy_list,
        "search": _proxy_search,
        "sync": _proxy_sync,
        "unload": _proxy_unload,
    }
    handler = handlers.get(args.command)
    return handler(base_url, args) if handler else None
