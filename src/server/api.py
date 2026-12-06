"""Public REST API, MCP Streamable HTTP, and static web server facade."""

import errno
import logging
import socket
from http.server import HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import cast

from ..ingestion.repo_manager import RepositoryOperationError
from ..mcp.server import MCPServer
from ..service import MultiRepoRAGService
from .handler import RAGAPIRequestHandler, ServerContext
from .http_utils import (
    _LOCALHOST_NAMES,
    _WILDCARD_BIND_HOSTS,
    DEFAULT_SERVER_PORT,
    resolve_server_port,
    server_address_host_port,
)
from .http_utils import (
    listener_is_loopback as _listener_is_loopback,
)

__all__ = [
    "DEFAULT_SERVER_PORT",
    "RAGAPIRequestHandler",
    "ThreadedHTTPServer",
    "listener_is_loopback",
    "logger",
    "make_request_handler",
    "resolve_server_port",
    "start_server",
]

logger = logging.getLogger("rag.api")


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    """Threaded HTTPServer handling concurrent REST and MCP requests."""

    daemon_threads = True


def listener_is_loopback(host: str) -> bool:
    """Return True if host is or resolves solely to loopback addresses."""
    return _listener_is_loopback(host, getaddrinfo_fn=socket.getaddrinfo)


def make_request_handler(
    service: MultiRepoRAGService,
    web_dir: Path,
    bind_host: str = "127.0.0.1",
    mcp_token: str | None = None,
) -> type[RAGAPIRequestHandler]:
    """Create a RAGAPIRequestHandler subclass bound to a ServerContext."""
    service.repo_manager.ssh_network_allowed = listener_is_loopback(bind_host)
    mcp_server = MCPServer(service=service)

    # Origin hostnames accepted on /mcp: localhost variants plus the configured
    # bind host when it is a concrete non-localhost address.
    allowed_origins = set(_LOCALHOST_NAMES)
    if bind_host not in _LOCALHOST_NAMES and bind_host not in _WILDCARD_BIND_HOSTS:
        allowed_origins.add(bind_host.lower())

    ctx = ServerContext(
        service=service,
        web_dir=web_dir,
        mcp_server=mcp_server,
        mcp_token=mcp_token,
        mcp_allowed_origin_hosts=frozenset(allowed_origins),
    )
    return cast(
        type[RAGAPIRequestHandler],
        type("RAGAPIRequestHandler", (RAGAPIRequestHandler,), {"context": ctx}),
    )


def _format_authority(host: str) -> str:
    """Format a bind host as a URL authority component."""
    return f"[{host}]" if ":" in host else host


def _build_http_server(
    host: str, port: int, handler: type[RAGAPIRequestHandler]
) -> ThreadedHTTPServer:
    """Instantiate a ThreadedHTTPServer (with AF_INET6 for IPv6 hosts)."""
    server_type: type[ThreadedHTTPServer] = ThreadedHTTPServer
    if ":" in host:

        class IPv6HTTPServer(ThreadedHTTPServer):
            address_family = socket.AF_INET6

        server_type = IPv6HTTPServer
    return server_type((host, port), handler, bind_and_activate=False)


def _bind_and_activate_server(
    server: ThreadedHTTPServer,
    service: MultiRepoRAGService,
    host: str,
    port: int,
) -> None:
    """Bind socket, verify SSH policy on resolved address, and activate."""
    try:
        try:
            server.server_bind()
        except OSError as exc:
            authority = _format_authority(host)
            detail = (
                f"port {port} is already in use"
                if exc.errno == errno.EADDRINUSE
                else str(exc)
            )
            msg = (
                f"Cannot bind HTTP server on {authority}:{port}: {detail}. "
                "Choose a different port with `--port <port>` or `RAG_PORT=<port>`."
            )
            logger.error(msg)
            raise (
                OSError(exc.errno, msg) if exc.errno is not None else OSError(msg)
            ) from exc
        actual_host, _ = server_address_host_port(server.server_address)
        actual_loopback = listener_is_loopback(actual_host)
        if not actual_loopback and service.repo_manager.has_ssh_keys():
            raise RepositoryOperationError("ssh_http_forbidden", "http_policy")
        service.repo_manager.ssh_network_allowed = actual_loopback
        server.server_activate()
    except BaseException:
        server.server_close()
        raise


def _set_instance_lock_endpoint(
    service: MultiRepoRAGService, host: str | None, port: int | None
) -> None:
    """Update the service instance lock with the active HTTP endpoint."""
    instance_lock = getattr(service, "instance_lock", None)
    if instance_lock is not None and hasattr(instance_lock, "set_http_endpoint"):
        instance_lock.set_http_endpoint(host, port)


def start_server(
    service: MultiRepoRAGService,
    host: str = "127.0.0.1",
    port: int = DEFAULT_SERVER_PORT,
    web_dir: Path | None = None,
    mcp_token: str | None = None,
) -> None:
    """Start the HTTP server on host:port and block until shutdown."""
    resolved_port = resolve_server_port(port, allow_zero=True)
    resolved_web_dir = (
        web_dir
        if web_dir is not None
        else Path(__file__).resolve().parent.parent.parent / "web"
    )
    if not listener_is_loopback(host) and service.repo_manager.has_ssh_keys():
        raise RepositoryOperationError("ssh_http_forbidden", "http_policy")

    handler = make_request_handler(
        service, resolved_web_dir, bind_host=host, mcp_token=mcp_token
    )
    server = _build_http_server(host, resolved_port, handler)
    _bind_and_activate_server(server, service, host, resolved_port)
    bound_host, bound_port = server_address_host_port(server.server_address)
    _set_instance_lock_endpoint(service, bound_host, bound_port)
    authority = _format_authority(bound_host)
    print(
        f"🚀 Multi-Repository Code RAG server listening on "
        f"http://{authority}:{bound_port}"
    )
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        print("\n🛑 Stopping server...")
    finally:
        _set_instance_lock_endpoint(service, None, None)
        print("🧹 Releasing models and instance lock on exit...")
        service.shutdown()
        server.server_close()
        print("✅ Server stopped and model memory released.")
