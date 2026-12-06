# Vulture whitelist for framework hooks, AST visitor callbacks, and test-facing re-exports.
# ruff: noqa

# BaseHTTPRequestHandler hooks
daemon_threads = None
do_GET = None
do_POST = None
do_PUT = None
do_DELETE = None
do_OPTIONS = None
do_HEAD = None
log_message = None

# ast.NodeVisitor callbacks
visit_ClassDef = None
visit_FunctionDef = None
visit_AsyncFunctionDef = None
visit_Call = None
visit_Import = None
visit_ImportFrom = None
generic_visit = None

# Keyword parameters preserved for call-site compatibility (bare refs mark used)
auto_pull  # embeddings.py ensure_model_ready keyword arg
prompt_user  # embeddings.py ensure_model_ready keyword arg
capture_output  # ssh_support.py run_checked keyword arg

# Public package / facade re-exports
__all__ = None
