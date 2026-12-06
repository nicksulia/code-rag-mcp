"""HTTP request handler class and frozen ServerContext container."""

import json
import re
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from ..ingestion.repo_manager import RepositoryOperationError, safe_operation_error
from ..mcp.server import MCPServer
from ..service import MultiRepoRAGService
from .http_utils import (
    _reject_json_constant,
    _unique_json_object,
    header_values,
    listener_is_loopback,
    request_allowed,
    server_address_host_port,
)
from .router import dispatch_request


@dataclass(frozen=True)
class ServerContext:
    """Immutable server dependencies bound to RAGAPIRequestHandler subclasses."""

    service: MultiRepoRAGService
    web_dir: Path
    mcp_server: MCPServer
    mcp_token: str | None
    mcp_allowed_origin_hosts: frozenset[str]


class RAGAPIRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler delegating provenance-checked requests to router."""

    context: ServerContext

    def _loopback(self) -> bool:
        """Return True if the server socket is bound to a loopback address."""
        host, _ = server_address_host_port(self.server.server_address)
        return listener_is_loopback(host)

    def _header_values(self, name: str) -> list[str]:
        """Return all values for a header name."""
        return header_values(self.headers, name)

    def _request_allowed(self) -> bool:
        """Validate loopback provenance headers before routing or body reads."""
        if request_allowed(self.headers, self.server.server_address):
            return True
        self._send_error(403, "Forbidden request provenance")
        return False

    def log_message(self, _format: str, *_args: Any) -> None:
        """Suppress default stderr access logging."""

    def _send_json(self, status_code: int, data: Any) -> None:
        """Send an indented JSON response with REST CORS headers."""
        body = json.dumps(data, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if not self._loopback():
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header(
            "Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS"
        )
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, status_code: int, message: str) -> None:
        """Send a structured JSON error response."""
        self._send_json(status_code, {"error": message, "status": status_code})

    def _send_repository_error(
        self,
        error: Exception,
        repo_id: str | None = None,
        phase: str = "index",
        configuration_operation: bool = False,
    ) -> None:
        """Map a repository exception to a credential-safe JSON error payload."""
        safe = safe_operation_error(error, repo_id, phase)
        self._send_json(
            safe.http_status,
            {
                **safe.to_dict(include_config_saved=configuration_operation),
                "status": safe.http_status,
            },
        )

    def _read_strict_json(self, limit: int, code: str) -> dict[str, Any]:
        """Read and strictly parse a size-bounded JSON object body."""
        try:
            lengths = self._header_values("Content-Length")
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
                raise ValueError
            length = int(lengths[0])
            if length > limit:
                self.close_connection = True
                raise RepositoryOperationError(
                    "ssh_key_body_too_large", "ssh_validation"
                )
            raw = self.rfile.read(length)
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
            if not isinstance(body, dict):
                raise ValueError
            return body
        except (ValueError, TypeError, UnicodeError, RecursionError):
            phase = (
                "ssh_validation" if code == "ssh_key_invalid" else "save_configuration"
            )
            raise RepositoryOperationError(code, phase) from None

    def _read_lenient_json(self) -> dict[str, Any]:
        """Read a JSON request body, returning {} on empty or invalid payloads."""
        content_len = int(self.headers.get("Content-Length", 0))
        post_data = (
            self.rfile.read(content_len).decode("utf-8") if content_len > 0 else "{}"
        )
        try:
            body = json.loads(post_data) if post_data else {}
        except Exception:
            return {}
        return body if isinstance(body, dict) else {}

    def do_OPTIONS(self) -> None:
        """Respond to CORS preflight requests after provenance checks."""
        if not self._request_allowed():
            return
        self.send_response(200)
        if not self._loopback():
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header(
            "Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS"
        )
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_HEAD(self) -> None:
        """Reject HEAD requests with 405 after provenance checks."""
        if self._request_allowed():
            self._send_error(405, "Method Not Allowed")

    def do_GET(self) -> None:
        """Validate provenance and route GET requests."""
        if self._request_allowed():
            dispatch_request(self, "GET")

    def do_POST(self) -> None:
        """Validate provenance and route POST requests."""
        if self._request_allowed():
            dispatch_request(self, "POST")

    def do_PUT(self) -> None:
        """Validate provenance and route PUT requests."""
        if self._request_allowed():
            dispatch_request(self, "PUT")

    def do_DELETE(self) -> None:
        """Validate provenance and route DELETE requests."""
        if self._request_allowed():
            dispatch_request(self, "DELETE")
