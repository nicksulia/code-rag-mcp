"""Static web UI asset resolution and containment checks."""

import urllib.parse
from pathlib import Path

from .http_utils import RequestHandlerProtocol, RouteContext

_STATIC_CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
    ".mjs": "application/javascript",
}


def _serve_static_file(
    handler: RequestHandlerProtocol, file_path: Path, content_type: str
) -> None:
    """Verify containment and protected-file exclusions before sending a static asset."""
    ctx = handler.context
    try:
        target = file_path.resolve()
        target.relative_to(ctx.web_dir.resolve())
    except (OSError, ValueError, RuntimeError):
        handler._send_error(404, "File Not Found")
        return
    if not target.is_file() or ctx.service.repo_manager.protected_files().contains(
        target
    ):
        handler._send_error(404, "File Not Found")
        return
    with open(target, "rb") as stream:
        content = stream.read()
    handler.send_response(200)
    handler.send_header("Content-Type", f"{content_type}; charset=utf-8")
    handler.send_header("Content-Length", str(len(content)))
    handler.end_headers()
    handler.wfile.write(content)


def serve_static_request(handler: RequestHandlerProtocol, ctx: RouteContext) -> None:
    """Resolve a static web asset path and serve it if present and permitted."""
    web_dir = handler.context.web_dir
    unquoted = urllib.parse.unquote(ctx.path)
    if unquoted in {"/", "/index.html"}:
        _serve_static_file(handler, web_dir / "index.html", "text/html")
        return
    candidate = web_dir / unquoted.lstrip("/")
    suffix = candidate.suffix.lower()
    content_type = _STATIC_CONTENT_TYPES.get(suffix)
    if content_type is not None:
        _serve_static_file(handler, candidate, content_type)
        return
    if candidate.exists() and candidate.is_file():
        _serve_static_file(handler, candidate, "application/octet-stream")
        return
    handler._send_error(404, "Page Not Found")
