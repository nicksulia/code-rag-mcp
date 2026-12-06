"""Project catalog export and import route handlers."""

import json
import logging
from typing import Any

from ..ingestion.repo_manager import (
    PROJECT_REQUEST_LIMIT,
    RelationError,
    TransferConflictError,
    TransferValidationError,
)
from .http_utils import (
    RequestHandlerProtocol,
    RouteContext,
    _reject_json_constant,
    _unique_json_object,
)

logger = logging.getLogger("rag.api")


def handle_project_export(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle GET /api/v1/projects/export."""
    try:
        body = handler.context.service.export_projects()
    except (TransferValidationError, RelationError) as error:
        handler._send_error(400, str(error))
        return
    except Exception as error:
        # Exception values may contain source addresses or credentials.
        logger.error("Project export failed (%s).", type(error).__name__)
        handler._send_error(500, "Project export failed due to a catalog error.")
        return
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Content-Disposition", 'attachment; filename="projects.json"')
    if not handler._loopback():
        handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    handler.wfile.write(body)


def _read_import_length(handler: RequestHandlerProtocol) -> int | None:
    """Validate Content-Length for project import before reading from rfile."""
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except (TypeError, ValueError):
        handler._send_error(400, "Content-Length must be a nonnegative integer.")
        return None
    if length > PROJECT_REQUEST_LIMIT:
        handler.close_connection = True
        handler._send_error(
            413,
            f"Import request exceeds the {PROJECT_REQUEST_LIMIT}-byte limit.",
        )
        return None
    if length <= 0:
        handler._send_error(400, "Import requires a nonempty JSON request body.")
        return None
    return length


def _execute_import(handler: RequestHandlerProtocol, length: int) -> dict[str, Any]:
    """Read, validate, and preview or apply a project import request."""
    raw = handler.rfile.read(length)
    if len(raw) != length:
        raise TransferValidationError("Import request body is incomplete.")
    body = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_json_object,
        parse_constant=_reject_json_constant,
    )
    if (
        not isinstance(body, dict)
        or "document" not in body
        or set(body) - {"document", "dry_run"}
    ):
        raise TransferValidationError(
            "Import requires document and optional dry_run; no other fields are allowed."
        )
    dry_run = body.get("dry_run", True)
    if not isinstance(dry_run, bool):
        raise TransferValidationError("dry_run must be a boolean.")
    service = handler.context.service
    if dry_run:
        summary = service.preview_project_import(body["document"])
        return {"dry_run": True, **summary}
    summary = service.import_projects(body["document"])
    return {"dry_run": False, "success": True, **summary}


def handle_project_import(handler: RequestHandlerProtocol, _ctx: RouteContext) -> None:
    """Handle POST /api/v1/projects/import."""
    length = _read_import_length(handler)
    if length is None:
        return
    try:
        response = _execute_import(handler, length)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        handler._send_error(400, "Import body must be valid UTF-8 JSON.")
        return
    except (TransferValidationError, RelationError) as error:
        handler._send_error(400, str(error))
        return
    except TransferConflictError as error:
        handler._send_error(409, str(error))
        return
    except Exception as error:
        logger.error("Project import failed (%s).", type(error).__name__)
        handler._send_error(
            500, "Project import failed due to a catalog or persistence error."
        )
        return
    handler._send_json(200, response)
