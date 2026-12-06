import sys
import json
import logging
from typing import Dict, Any, Optional
from ..service import MultiRepoRAGService, resolve_data_dir
from ..ingestion.repo_manager import (
    RepositoryOperationError,
    safe_operation_error,
    validate_sync_options,
)
from .tool_handlers import TOOL_HANDLERS

logger = logging.getLogger("rag.mcp")

# MCP protocol revisions this server speaks, most preferred first.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")


TOOLS_SPEC = [
    {
        "name": "search_codebases",
        "description": "Perform hybrid multi-vector semantic and BM25F keyword search across indexed codebases with graph boost and caller-callee relationship enrichment.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "The search query, code concept, identifier, symbol name, or "
                        "architectural keyword (e.g. 'authenticate user' or 'verify_token')."
                    ),
                },
                "repos": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional list of repository IDs or repository names to filter "
                        "search results (e.g. ['auth-service']). If omitted or null, "
                        "searches across all indexed repositories."
                    ),
                },
                "groups": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of repository group names whose members join the primary search set.",
                },
                "expand": {
                    "type": "string",
                    "enum": ["none", "upstream", "downstream", "both"],
                    "description": "Optional dependency expansion direction: 'none', 'upstream' (dependencies), 'downstream' (dependents), or 'both' (default: 'none').",
                },
                "expand_depth": {
                    "type": "integer",
                    "description": "Maximum traversal depth for dependency expansion (default: 1).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of ranked code chunks to return (default: 8, positive integer).",
                },
                "token_budget": {
                    "type": "integer",
                    "description": "Optional approximate token budget (~4 chars/token) to fold contiguous chunks and bound serialized payload size.",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional session ID to emit compact stubs for unchanged repeat hits and backfill deeper unseen chunks.",
                },
                "diversify": {
                    "type": "boolean",
                    "description": "Optional Maximal Marginal Relevance (MMR) diversification over body vectors (default: false).",
                },
                "rerank": {
                    "type": "boolean",
                    "description": "Optional override to enable (true) or disable (false) Stage-3 local cross-encoder reranking for this query.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_symbol_definition",
        "description": "Locate where a symbol (function, class, interface, method) is defined, its enclosing source file, line range, docstring, and implementation code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol_name": {
                    "type": "string",
                    "description": "The exact or partial identifier of the function, class, or method definition to locate.",
                },
                "repo_id": {
                    "type": "string",
                    "description": "Optional repository ID to narrow symbol search. If omitted or null, searches across all repositories.",
                },
            },
            "required": ["symbol_name"],
        },
    },
    {
        "name": "get_call_hierarchy",
        "description": "Retrieve incoming callers and outgoing calls for a function or method across repositories via the code graph.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol_name": {
                    "type": "string",
                    "description": "The target function or method name to trace callers and callees for.",
                },
                "repo_id": {
                    "type": "string",
                    "description": "Optional repository ID to constrain caller/callee search.",
                },
            },
            "required": ["symbol_name"],
        },
    },
    {
        "name": "get_cross_repo_api_links",
        "description": "Discover cross-repository linkages where client applications invoke backend REST/API endpoints across all indexed codebases.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "trace_cross_repo_impact",
        "description": "Trace upstream, downstream, and cross-repository contract impact across code calls, HTTP/OpenAPI endpoints, async events, environment config wiring, and SQL/ORM table lineage.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol_or_endpoint": {
                    "type": "string",
                    "description": "Symbol name, qualified Class.method, HTTP route (e.g. 'POST /api/v1/orders/{id}'), event topic, env key, or SQL table name to trace.",
                },
                "depth": {
                    "type": "integer",
                    "description": "Maximum traversal hop depth, clamped to [1, 4] (default: 2).",
                },
            },
            "required": ["symbol_or_endpoint"],
        },
    },
    {
        "name": "get_repo_map",
        "description": "Generate a query-seeded Personalized PageRank architectural repository map over the indexed symbol graph.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Optional search query or symbol/topic focus used to seed Personalized PageRank weights.",
                },
                "repos": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional repository IDs or names to scope the repository map.",
                },
                "token_budget": {
                    "type": "integer",
                    "description": "Maximum approximate token budget for the rendered repository map (default: 2000).",
                },
            },
        },
    },
    {
        "name": "list_repositories",
        "description": "List all registered and indexed code repositories with their file, chunk, and symbol counts, active Git branch, and sync status.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "update_repository",
        "description": "Update a repository's active Git branch (checks out and pulls), remote URL/path, or display name, and optionally re-syncs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_id": {
                    "type": "string",
                    "description": "The unique repository ID to update (e.g. 'auth-service').",
                },
                "branch": {
                    "type": "string",
                    "description": "Target Git branch to check out and track (e.g. 'main', 'develop', 'feature/pr-51').",
                },
                "url": {
                    "type": "string",
                    "description": "New Git remote clone URL or local directory filesystem path.",
                },
                "name": {
                    "type": "string",
                    "description": "New human-readable display name for the repository.",
                },
                "auto_sync": {
                    "type": "boolean",
                    "description": "Whether to immediately check out the branch, pull, and re-index modified files (default: true).",
                },
                "ssh_key_id": {
                    "type": ["string", "null"],
                    "description": "Machine-local profile ID; null selects System SSH; omission preserves the assignment.",
                },
            },
            "required": ["repo_id"],
        },
    },
    {
        "name": "sync_repository",
        "description": "Trigger synchronization and incremental indexing for a specific repository.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_id": {
                    "type": "string",
                    "description": "The unique repository ID to synchronize.",
                },
                "force": {
                    "type": "boolean",
                    "description": "Force full re-indexing of all files ignoring cache (default: false).",
                },
                "local_only": {
                    "type": "boolean",
                    "description": "Index an existing Git checkout without remote access or branch changes; returns indexed_local (default: false).",
                },
            },
            "required": ["repo_id"],
        },
    },
    {
        "name": "manage_repository_relations",
        "description": "Manage repository relations including creating/deleting groups, adding/removing repositories to/from groups, and declaring or removing dependency edges between repositories.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "create_group",
                        "delete_group",
                        "add_to_group",
                        "remove_from_group",
                        "add_dependency",
                        "remove_dependency",
                    ],
                    "description": "The relation management action to perform.",
                },
                "group": {
                    "type": "string",
                    "description": "The group name (required for create_group, delete_group, add_to_group, remove_from_group).",
                },
                "repos": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Repository identifiers or names to add to or remove from a group.",
                },
                "repo": {
                    "type": "string",
                    "description": "The dependent repository identifier or name (required for add_dependency, remove_dependency).",
                },
                "depends_on": {
                    "type": "string",
                    "description": "The target repository identifier or name that is depended upon (required for add_dependency, remove_dependency).",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "get_repository_relations",
        "description": "Inspect repository relations: reports group memberships, direct dependencies, and direct dependents for a single repository, or the entire relation graph if no repository is specified.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "Optional repository identifier or name. If omitted or null, returns all groups and all dependency edges.",
                }
            },
        },
    },
    {
        "name": "read_file",
        "description": "Read the full text content of a single known file from a registered repository. Intended for targeted full-file reads after locating the file via search or symbol navigation, not for bulk exploration.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_id": {
                    "type": "string",
                    "description": "The unique repository ID containing the file (e.g. 'auth-service').",
                },
                "path": {
                    "type": "string",
                    "description": "The file path relative to the repository root (e.g. 'src/auth/service.py').",
                },
            },
            "required": ["repo_id", "path"],
        },
    },
]


def _jsonrpc_result(msg_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _tool_text_result(
    msg_id: Any, text: str, *, is_error: bool = False
) -> Dict[str, Any]:
    content = [{"type": "text", "text": text}]
    result: Dict[str, Any] = (
        {"isError": True, "content": content} if is_error else {"content": content}
    )
    return _jsonrpc_result(msg_id, result)


class MCPServer:
    def __init__(
        self, service: Optional[MultiRepoRAGService] = None, data_dir: str = "./data"
    ):
        self.service = service or MultiRepoRAGService(data_dir=data_dir)

    def handle_request(self, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        msg_id = request.get("id")
        method = request.get("method")
        params = request.get("params", {})

        if method == "initialize":
            return self._handle_initialize(msg_id, params)
        if method == "tools/list":
            return _jsonrpc_result(msg_id, {"tools": TOOLS_SPEC})
        if method == "tools/call":
            return self._handle_tools_call(msg_id, params)
        if method == "notifications/initialized":
            return None
        if msg_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {
                "code": -32601,
                "message": f"Method '{method}' not found",
            },
        }

    def _handle_initialize(self, msg_id: Any, params: Any) -> Dict[str, Any]:
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        protocol_version = (
            requested
            if requested in SUPPORTED_PROTOCOL_VERSIONS
            else SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        return _jsonrpc_result(
            msg_id,
            {
                "protocolVersion": protocol_version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "multi-repo-code-rag", "version": "1.0.0"},
            },
        )

    def _handle_tools_call(self, msg_id: Any, params: Any) -> Dict[str, Any]:
        tool_name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        try:
            content = self.execute_tool(tool_name, arguments)
            return _tool_text_result(msg_id, json.dumps(content, separators=(",", ":")))
        except RepositoryOperationError as error:
            payload = error.to_dict(
                include_config_saved=tool_name == "update_repository"
            )
            return _tool_text_result(
                msg_id, json.dumps(payload, separators=(",", ":")), is_error=True
            )
        except Exception as exc:
            if tool_name in {"sync_repository", "update_repository"}:
                safe = safe_operation_error(exc, arguments.get("repo_id"))
                text = json.dumps(safe.to_dict(), separators=(",", ":"))
            else:
                text = f"Error executing {tool_name}: {str(exc)}"
            return _tool_text_result(msg_id, text, is_error=True)

    def _validate_tool_args(self, tool_name: str, args: Dict[str, Any]) -> None:
        if tool_name == "sync_repository":
            validate_sync_options(
                args.get("force", False), args.get("local_only", False)
            )
            if not args.get("repo_id"):
                raise RepositoryOperationError("repository_not_found")
        elif tool_name == "update_repository" and "ssh_key_id" in args:
            self._validate_ssh_key_assignment(args)

    def _validate_ssh_key_assignment(self, args: Dict[str, Any]) -> None:
        value = args["ssh_key_id"]
        if value is not None and (not isinstance(value, str) or not value):
            raise RepositoryOperationError(
                "ssh_assignment_invalid", "save_configuration", config_saved=False
            )
        try:
            self.service.repo_manager.require_ssh_management()
            if value is not None:
                self.service.repo_manager.get_ssh_key(value)
        except Exception as error:
            raise safe_operation_error(
                error, args.get("repo_id"), "save_configuration", False
            ) from None

    @staticmethod
    def _needs_embedding_session(tool_name: str, args: Dict[str, Any]) -> bool:
        if tool_name in {"search_codebases", "sync_repository"}:
            return True
        return tool_name == "update_repository" and bool(args.get("auto_sync", True))

    def execute_tool(self, tool_name: str, args: Dict[str, Any]) -> Any:
        """Validate arguments and activate embedding_session only for embedding-dependent tools."""
        self._validate_tool_args(tool_name, args)
        if self._needs_embedding_session(tool_name, args):
            with self.service.embedding_session(f"mcp:{tool_name}"):
                return self._execute_tool_impl(tool_name, args)
        return self._execute_tool_impl(tool_name, args)

    def _execute_tool_impl(self, tool_name: str, args: Dict[str, Any]) -> Any:
        if tool_name in {"sync_repository", "update_repository"}:
            logger.debug("MCP repository operation: tool=%s", tool_name)
        else:
            logger.debug(f"MCP execute_tool: name='{tool_name}', args={args}")
        handler = TOOL_HANDLERS.get(tool_name)
        if handler is None:
            logger.warning(f"Unknown MCP tool requested: '{tool_name}'")
            raise ValueError(f"Unknown tool: {tool_name}")
        return handler(self.service, args)

    def run_stdio(self):
        """Runs the MCP server reading from standard input."""
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                resp = self.handle_request(req)
                if resp:
                    sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
                    sys.stdout.flush()
            except Exception as e:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {str(e)}"},
                }
                sys.stdout.write(json.dumps(err_resp, separators=(",", ":")) + "\n")
                sys.stdout.flush()


def run_mcp_server(data_dir: Optional[str] = None):
    canonical_dir = resolve_data_dir(data_dir)
    server = MCPServer(data_dir=canonical_dir)
    try:
        server.run_stdio()
    finally:
        server.service.shutdown()
