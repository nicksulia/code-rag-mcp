"""HTTP server configuration, loopback validation, and request provenance utilities."""

import ipaddress
import os
import re
import socket
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from io import BufferedIOBase
from pathlib import Path
from typing import Any, Protocol

from ..ingestion.repo_manager import RepositoryOperationError, TransferValidationError
from ..mcp.server import MCPServer
from ..service import MultiRepoRAGService

DEFAULT_SERVER_PORT = 8001

_LOCALHOST_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_WILDCARD_BIND_HOSTS = frozenset({"0.0.0.0", "::", ""})  # nosec B104  # wildcard-host detection allowlist, not a socket bind
_LOCAL_AUTHORITY = re.compile(
    r"(?:localhost|[0-9.]+|\[[0-9a-f:.]+\])(?::[0-9]+)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RouteContext:
    """Extracted raw path, query parameters, and unquoted path parameters."""

    path: str
    query: dict[str, list[str]]
    params: dict[str, str]


class ServerContextProtocol(Protocol):
    """Read-only runtime dependency container exposed to route handlers."""

    @property
    def service(self) -> MultiRepoRAGService:
        """Return the active RAG service instance."""
        ...

    @property
    def web_dir(self) -> Path:
        """Return the static web UI root directory."""
        ...

    @property
    def mcp_server(self) -> MCPServer:
        """Return the MCP protocol handler instance."""
        ...

    @property
    def mcp_token(self) -> str | None:
        """Return the optional bearer token protecting POST /mcp."""
        ...

    @property
    def mcp_allowed_origin_hosts(self) -> frozenset[str]:
        """Return allowed Origin hostnames for non-loopback /mcp requests."""
        ...


class RequestHandlerProtocol(Protocol):
    """Minimal request-handler interface shared by router and route modules."""

    headers: Any
    close_connection: bool
    path: str

    @property
    def context(self) -> ServerContextProtocol:
        """Return the server dependency context."""
        ...

    @property
    def rfile(self) -> BufferedIOBase:
        """Return the request input byte stream."""
        ...

    @property
    def wfile(self) -> BufferedIOBase:
        """Return the response output byte stream."""
        ...

    def _loopback(self) -> bool:
        """Return True if the bound listener address is loopback."""
        ...

    def _header_values(self, name: str) -> list[str]:
        """Return all values for the given HTTP header name."""
        ...

    def _send_json(self, status_code: int, data: Any) -> None:
        """Send an indented JSON response with REST CORS policy headers."""
        ...

    def _send_error(self, status_code: int, message: str) -> None:
        """Send a structured JSON error response."""
        ...

    def _send_repository_error(
        self,
        error: Exception,
        repo_id: str | None = None,
        phase: str = "index",
        configuration_operation: bool = False,
    ) -> None:
        """Map a repository exception to a credential-safe JSON error response."""
        ...

    def _read_strict_json(self, limit: int, code: str) -> dict[str, Any]:
        """Read and strictly validate a bounded JSON object body."""
        ...

    def _read_lenient_json(self) -> dict[str, Any]:
        """Read a lenient JSON request body, defaulting invalid payloads to {}."""
        ...

    def send_response(self, code: int, message: str | None = None) -> None:
        """Write an HTTP response status line."""
        ...

    def send_header(self, _keyword: str, _value: str, /) -> None:
        """Write a single HTTP response header."""
        ...

    def end_headers(self) -> None:
        """Terminate HTTP response headers."""
        ...


def _parse_port(value: Any, *, source: str, allow_zero: bool = False) -> int:
    """Validate and coerce a TCP port number."""
    if isinstance(value, bool):
        raise ValueError(
            f"Invalid {source} value: {value!r}; expected integer 1..65535"
        )
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"Invalid {source} value: {value!r}; expected integer 1..65535"
        ) from None
    min_port = 0 if allow_zero else 1
    if not (min_port <= port <= 65535):
        raise ValueError(
            f"Invalid {source} value: {value!r}; expected integer 1..65535"
        )
    return port


def resolve_server_port(
    cli_port: int | None = None, *, allow_zero: bool = False
) -> int:
    """Resolve HTTP server listen port from CLI flag, RAG_PORT, or 8001."""
    if cli_port is not None:
        return _parse_port(cli_port, source="port", allow_zero=allow_zero)
    raw = os.environ.get("RAG_PORT")
    if raw is not None and raw.strip() != "":
        return _parse_port(raw.strip(), source="RAG_PORT", allow_zero=False)
    return DEFAULT_SERVER_PORT


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a dict from JSON pairs, rejecting duplicate keys."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise TransferValidationError("JSON contains a duplicate object key.")
        result[key] = value
    return result


def _reject_json_constant(_value: str) -> Any:
    """Reject non-standard JSON numeric constants such as NaN."""
    raise TransferValidationError("JSON contains an invalid numeric constant.")


def server_address_host_port(server_address: Any) -> tuple[str, int]:
    """Extract normalized (host, port) from a socketserver address value."""
    if not isinstance(server_address, (tuple, list)) or len(server_address) < 2:
        raise ValueError("Invalid server address")
    raw_host, raw_port = server_address[0], server_address[1]
    if isinstance(raw_host, (bytes, bytearray)):
        host = raw_host.decode("utf-8", errors="replace")
    else:
        host = str(raw_host)
    return host, int(raw_port)


def header_values(headers: Any, name: str) -> list[str]:
    """Return all values for a header across dict or Message headers."""
    if hasattr(headers, "get_all"):
        return list(headers.get_all(name, []))
    value = headers.get(name)
    return [] if value is None else [value]


def listener_is_loopback(
    host: str,
    getaddrinfo_fn: Callable[..., list[Any]] = socket.getaddrinfo,
) -> bool:
    """Return True if host is or resolves solely to loopback addresses."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        try:
            addresses = getaddrinfo_fn(host, None, type=socket.SOCK_STREAM)
        except socket.gaierror:
            raise RepositoryOperationError(
                "ssh_http_forbidden", "http_policy"
            ) from None
        return bool(addresses) and all(
            ipaddress.ip_address(item[4][0]).is_loopback for item in addresses
        )


def _validate_host_header(hosts: list[str], expected_port: int) -> tuple[str, int]:
    """Validate Host header syntax, loopback identity, and port."""
    if len(hosts) != 1 or not _LOCAL_AUTHORITY.fullmatch(hosts[0]):
        raise ValueError("Invalid Host header")
    authority = urllib.parse.urlsplit("//" + hosts[0])
    hostname = authority.hostname
    port = authority.port if authority.port is not None else 80
    if not hostname or authority.username or authority.password:
        raise ValueError("Invalid Host authority")
    if (
        hostname.lower() != "localhost"
        and not ipaddress.ip_address(hostname).is_loopback
    ):
        raise ValueError("Non-loopback Host")
    if port != expected_port:
        raise ValueError("Host port mismatch")
    return hostname, port


def _validate_origin_header(
    origins: list[str], hostname: str, expected_port: int
) -> None:
    """Validate Origin header scheme, netloc, port, and absence of path/query."""
    if not origins:
        return
    if len(origins) != 1 or re.search(r"[\s,\\]", origins[0]):
        raise ValueError("Malformed Origin header")
    origin = urllib.parse.urlsplit(origins[0])
    origin_port = origin.port if origin.port is not None else 80
    invalid = (
        origin.scheme != "http"
        or origin.hostname != hostname
        or not _LOCAL_AUTHORITY.fullmatch(origin.netloc)
        or origin_port != expected_port
        or bool(origin.path)
        or bool(origin.query)
        or bool(origin.fragment)
        or origin.username is not None
        or origin.password is not None
        or origins[0].endswith(("?", "#"))
    )
    if invalid:
        raise ValueError("Disallowed Origin")


def _validate_fetch_site(fetch: list[str]) -> None:
    """Validate Sec-Fetch-Site header when provided by a browser."""
    if fetch and (len(fetch) != 1 or fetch[0] not in {"same-origin", "none"}):
        raise ValueError("Disallowed Sec-Fetch-Site")


def request_allowed(
    headers: Any,
    server_address: Any,
    getaddrinfo_fn: Callable[..., list[Any]] = socket.getaddrinfo,
) -> bool:
    """Return True if request provenance satisfies loopback Host/Origin checks."""
    host, expected_port = server_address_host_port(server_address)
    if not listener_is_loopback(host, getaddrinfo_fn=getaddrinfo_fn):
        return True
    try:
        hostname, port = _validate_host_header(
            header_values(headers, "Host"), expected_port
        )
        _validate_origin_header(header_values(headers, "Origin"), hostname, port)
        _validate_fetch_site(header_values(headers, "Sec-Fetch-Site"))
    except ValueError:
        return False
    return True
