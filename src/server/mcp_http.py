"""MCP Streamable HTTP (/mcp) request validation and JSON-RPC dispatch."""

import json
import secrets
import urllib.parse
from typing import Any

from .http_utils import RequestHandlerProtocol, RouteContext


def _jsonrpc_error(code: int, message: str, request_id: Any = None) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error response envelope."""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _send_mcp_json(
    handler: RequestHandlerProtocol,
    status_code: int,
    data: Any,
    extra_headers: dict[str, str] | None = None,
) -> None:
    """Write a compact JSON response without CORS headers for /mcp."""
    # Deliberately no Access-Control-Allow-Origin here: MCP responses
    # must not be readable cross-origin by browsers.
    body = json.dumps(data, separators=(",", ":")).encode("utf-8")
    handler.send_response(status_code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    for key, value in (extra_headers or {}).items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(body)


def _send_mcp_empty(handler: RequestHandlerProtocol, status_code: int) -> None:
    """Write an empty-body HTTP response for /mcp notifications."""
    handler.send_response(status_code)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def _mcp_origin_allowed(handler: RequestHandlerProtocol) -> bool:
    """Validate the Origin header against loopback or allowed bind hosts."""
    if handler._loopback():
        return True
    origin = handler.headers.get("Origin")
    if not origin:
        # Non-browser clients do not send Origin.
        return True
    hostname = urllib.parse.urlparse(origin).hostname
    if not hostname:
        return False
    return hostname.lower() in handler.context.mcp_allowed_origin_hosts


def _mcp_auth_authorized(handler: RequestHandlerProtocol) -> bool:
    """Verify optional Bearer token using constant-time comparison."""
    token = handler.context.mcp_token
    if not token:
        return True
    header = handler.headers.get("Authorization") or ""
    return secrets.compare_digest(header, f"Bearer {token}")


def _authorize_mcp_request(handler: RequestHandlerProtocol) -> bool:
    """Enforce /mcp Origin and Bearer auth checks before reading body."""
    if not _mcp_origin_allowed(handler):
        _send_mcp_json(handler, 403, {"error": "Forbidden origin", "status": 403})
        return False
    if not _mcp_auth_authorized(handler):
        _send_mcp_json(
            handler,
            401,
            {"error": "Unauthorized", "status": 401},
            extra_headers={"WWW-Authenticate": "Bearer"},
        )
        return False
    return True


def _read_mcp_message(handler: RequestHandlerProtocol) -> dict[str, Any] | None:
    """Read and validate a single JSON-RPC object from POST /mcp."""
    content_len = int(handler.headers.get("Content-Length", 0))
    raw = handler.rfile.read(content_len).decode("utf-8") if content_len > 0 else ""
    try:
        message = json.loads(raw)
    except ValueError:
        _send_mcp_json(handler, 400, _jsonrpc_error(-32700, "Parse error"))
        return None
    if isinstance(message, list):
        # JSON-RPC batching was removed from the MCP spec in 2025-03-26.
        _send_mcp_json(
            handler,
            400,
            _jsonrpc_error(-32600, "JSON-RPC batch requests are not supported"),
        )
        return None
    if not isinstance(message, dict):
        _send_mcp_json(handler, 400, _jsonrpc_error(-32600, "Invalid Request"))
        return None
    return message


def handle_mcp_post(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle Streamable HTTP POST /mcp JSON-RPC requests."""
    if not _authorize_mcp_request(handler):
        return
    message = _read_mcp_message(handler)
    if message is None:
        return
    if "method" not in message:
        # JSON-RPC response or malformed notification: nothing to answer.
        _send_mcp_empty(handler, 202)
        return
    try:
        response = handler.context.mcp_server.handle_request(message)
    except Exception as exc:
        _send_mcp_json(
            handler,
            500,
            _jsonrpc_error(-32603, f"Internal error: {exc}", message.get("id")),
        )
        return
    if response is None:
        _send_mcp_empty(handler, 202)
    else:
        _send_mcp_json(handler, 200, response)


def send_mcp_method_not_allowed(
    handler: RequestHandlerProtocol, _ctx: RouteContext
) -> None:
    """Return 405 Method Not Allowed for non-POST requests on /mcp."""
    _send_mcp_json(
        handler,
        405,
        {"error": "Method Not Allowed", "status": 405},
        extra_headers={"Allow": "POST"},
    )
