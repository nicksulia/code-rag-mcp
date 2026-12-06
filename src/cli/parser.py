"""CLI argument parser construction for Multi-Repository Code RAG."""

import argparse

from ..indexer.embeddings import (
    DEFAULT_OLLAMA_EMBEDDING_MODEL,
    DEFAULT_OMLX_EMBEDDING_MODEL,
)
from ..server.api import DEFAULT_SERVER_PORT


def _add_global_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--data-dir", default="./data", help="Directory for index databases"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose debug logging"
    )
    parser.add_argument("--debug", action="store_true", help="Alias for --verbose")
    parser.add_argument(
        "--embedding-provider",
        choices=[
            "ollama",
            "omlx",
            "offline",
            "subword",
            "unsloth",
            "vllm",
            "gemini",
            "openai",
        ],
        default=None,
        help="Pluggable embedding provider (default: $EMBEDDING_PROVIDER or ollama)",
    )
    parser.add_argument(
        "--embedding-model",
        default=None,
        help=(
            f"Embedding model name (default: provider env var or default such as "
            f"{DEFAULT_OLLAMA_EMBEDDING_MODEL} / {DEFAULT_OMLX_EMBEDDING_MODEL})"
        ),
    )
    parser.add_argument(
        "--keep-alive",
        default=None,
        help="Embedding model residency: '0' (release immediately), a duration "
        "like '30s'/'5m' (idle grace, default 30s), or 'always' to keep it resident. "
        "Overrides $EMBEDDING_KEEP_ALIVE.",
    )
    parser.add_argument(
        "--allow-multi-instance",
        action="store_true",
        help="Warn instead of failing when another instance already owns the data directory",
    )
    parser.add_argument(
        "--auto-pull",
        action="store_true",
        help="Automatically pull missing Ollama embedding models without interactive prompt",
    )
    parser.add_argument(
        "--ollama-host",
        default=None,
        help="Ollama server host (default: http://localhost:11434)",
    )
    parser.add_argument(
        "--omlx-host",
        default=None,
        help="oMLX OpenAI-compatible base URL (default: http://127.0.0.1:8000/v1)",
    )
    parser.add_argument(
        "--omlx-api-key",
        default=None,
        help="Optional Bearer API key for oMLX (default: $OMLX_API_KEY)",
    )
    parser.add_argument(
        "--reranker-provider",
        choices=["ollama", "omlx", "onnx", "cpu", "flashrank"],
        default=None,
        help="Stage-3 cross-encoder reranker backend (default: $RERANKER_PROVIDER)",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Disable interactive pre-startup runtime selection prompts",
    )


def _add_repo_subparsers(subparsers: argparse._SubParsersAction) -> None:
    p_add = subparsers.add_parser("add", help="Register a repository")
    p_add.add_argument("repo_id", help="Unique repository ID")
    p_add.add_argument("path", help="Local directory path or git URL")
    p_add.add_argument("--name", help="Display name")
    p_add.add_argument("--type", choices=["local", "git"], default="local")
    p_add.add_argument("--branch", default="main")
    p_add.add_argument("--no-sync", action="store_true", help="Do not sync immediately")
    p_add.add_argument(
        "--ssh-key", help="Machine-local SSH profile ID (SSH Git remotes only)"
    )

    p_update = subparsers.add_parser(
        "update", help="Update repository branch, URL/path, or display name"
    )
    p_update.add_argument("repo_id", help="Repository ID to update")
    p_update.add_argument("--branch", "-b", help="New Git branch to switch to")
    p_update.add_argument("--url", "-u", help="New Git remote URL or local path")
    p_update.add_argument("--name", "-n", help="New display name")
    authentication = p_update.add_mutually_exclusive_group()
    authentication.add_argument(
        "--ssh-key", help="Assign a machine-local SSH profile ID"
    )
    authentication.add_argument(
        "--system-ssh",
        action="store_true",
        help="Clear the assignment and use inherited system SSH",
    )
    p_update.add_argument(
        "--no-sync",
        action="store_true",
        help="Skip automatic synchronization after update",
    )

    p_sync = subparsers.add_parser("sync", help="Synchronize repository")
    p_sync.add_argument(
        "repo_id",
        nargs="?",
        help="Repo ID to sync (or 'all' / omit for interactive/all)",
    )
    p_sync.add_argument(
        "-a",
        "--all",
        action="store_true",
        help="Synchronize all registered repositories",
    )
    p_sync.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="Launch interactive repository selector menu",
    )
    p_sync.add_argument(
        "-f", "--force", action="store_true", help="Force full re-indexing of all files"
    )
    p_sync.add_argument(
        "--local-only",
        action="store_true",
        help="Index an existing Git checkout without remote access or branch changes",
    )
    p_sync.add_argument(
        "--auto-pull",
        action="store_true",
        help="Automatically pull Ollama model if missing",
    )

    subparsers.add_parser("list", help="List registered repositories")


def _add_group_and_relation_subparsers(subparsers: argparse._SubParsersAction) -> None:
    p_group = subparsers.add_parser("group", help="Manage repository groups")
    p_group_sub = p_group.add_subparsers(dest="group_action", help="Group actions")
    p_group_sub.add_parser("list", help="List all repository groups")
    p_g_create = p_group_sub.add_parser("create", help="Create a repository group")
    p_g_create.add_argument("name", help="Group name")
    p_g_create.add_argument("--repos", nargs="*", help="Initial repository members")
    p_g_del = p_group_sub.add_parser("delete", help="Delete a repository group")
    p_g_del.add_argument("name", help="Group name to delete")
    p_g_add = p_group_sub.add_parser("add", help="Add repositories to a group")
    p_g_add.add_argument("name", help="Group name")
    p_g_add.add_argument("repos", nargs="+", help="Repository IDs to add")
    p_g_rem = p_group_sub.add_parser("remove", help="Remove repositories from a group")
    p_g_rem.add_argument("name", help="Group name")
    p_g_rem.add_argument("repos", nargs="+", help="Repository IDs to remove")
    p_g_show = p_group_sub.add_parser("show", help="Show members of a group")
    p_g_show.add_argument("name", help="Group name")

    p_rel = subparsers.add_parser(
        "relation", help="Manage repository dependencies and relations"
    )
    p_rel_sub = p_rel.add_subparsers(dest="relation_action", help="Relation actions")
    p_rel_sub.add_parser("list", help="List all declared repository dependencies")
    p_r_add = p_rel_sub.add_parser(
        "add", help="Declare a dependency between repositories"
    )
    p_r_add.add_argument("repo", help="Dependent repository (source)")
    p_r_add.add_argument("depends_on", help="Dependency target repository")
    p_r_rem = p_rel_sub.add_parser(
        "remove", help="Remove a dependency between repositories"
    )
    p_r_rem.add_argument("repo", help="Dependent repository (source)")
    p_r_rem.add_argument("depends_on", help="Dependency target repository")
    p_r_show = p_rel_sub.add_parser("show", help="Show all relations for a repository")
    p_r_show.add_argument("repo", help="Repository ID")


def _add_runtime_subparsers(subparsers: argparse._SubParsersAction) -> None:
    p_search = subparsers.add_parser("search", help="Search across indexed codebases")
    p_search.add_argument("query", help="Search query")
    p_search.add_argument("--repo", help="Filter by repo ID")
    p_search.add_argument(
        "--group", action="append", help="Filter by group name (can specify multiple)"
    )
    p_search.add_argument(
        "--expand",
        choices=["none", "upstream", "downstream", "both"],
        default="none",
        help="Expand scope along repository dependency graph (default: none)",
    )
    p_search.add_argument(
        "--expand-depth",
        type=int,
        default=1,
        help="Max hops for dependency expansion (default: 1)",
    )
    p_search.add_argument("--top-k", type=int, default=8, help="Number of results")

    p_serve = subparsers.add_parser(
        "serve", help="Start the Web UI and REST API server"
    )
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"HTTP listen port (default: $RAG_PORT or {DEFAULT_SERVER_PORT})",
    )
    p_serve.add_argument(
        "--mcp-token",
        default=None,
        help="Bearer token required on the /mcp endpoint "
        "(falls back to the MCP_AUTH_TOKEN environment variable)",
    )
    p_serve.add_argument(
        "--auto-pull",
        action="store_true",
        help="Automatically pull Ollama model if missing",
    )
    p_serve.add_argument(
        "--auto-start-runtime",
        action="store_true",
        help="Automatically start local oMLX server if offline (or AUTO_START_RUNTIME=1)",
    )
    p_serve.add_argument(
        "--non-interactive",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable interactive pre-startup runtime selection prompts",
    )

    p_cleanup = subparsers.add_parser(
        "cleanup",
        help="Inspect or remove orphaned legacy v1 index databases (vectors.db, lexical.db)",
    )
    p_cleanup.add_argument(
        "--dry-run",
        action="store_true",
        help="List orphaned legacy v1 files and reclaimable size without deleting",
    )

    subparsers.add_parser(
        "unload", help="Unload models from active runtime / memory immediately"
    )
    subparsers.add_parser("mcp", help="Run MCP server over stdio for AI IDEs")


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Multi-Repository Code RAG CLI with Advanced Indexing"
    )
    _add_global_arguments(parser)
    subparsers = parser.add_subparsers(dest="command", help="Available commands")
    _add_repo_subparsers(subparsers)
    _add_group_and_relation_subparsers(subparsers)
    _add_runtime_subparsers(subparsers)
    return parser
