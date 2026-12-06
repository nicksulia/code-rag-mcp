"""Canonical HTTP route template and event topic normalization helpers."""

import re

HTTP_METHODS: tuple[str, ...] = (
    "get",
    "post",
    "put",
    "delete",
    "patch",
    "head",
    "options",
)
HTTP_METHOD_SET: set[str] = set(HTTP_METHODS) | {"all"}

_HTTP_METHOD_PREFIX_RE = re.compile(
    r"^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|ALL)\s+(.+)$",
    re.IGNORECASE,
)
_URL_SCHEME_HOST_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/?#]*")


def strip_query_and_fragment(raw: str) -> str:
    """Strip `?query` and `#fragment` outside `{...}` parameter expressions."""
    depth = 0
    for idx, ch in enumerate(raw):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif ch in ("?", "#") and depth == 0:
            return raw[:idx]
    return raw


def normalize_route_template(raw_path: str) -> str:
    """Canonicalize an HTTP route path or client URL into a normalized template."""
    if not raw_path or not isinstance(raw_path, str):
        return ""
    s = raw_path.strip()
    if not s:
        return ""

    m_verb = _HTTP_METHOD_PREFIX_RE.match(s)
    if m_verb:
        s = m_verb.group(2).strip()

    had_scheme = bool(_URL_SCHEME_HOST_RE.match(s))
    if had_scheme:
        s = _URL_SCHEME_HOST_RE.sub("", s, count=1)
        if not s:
            return "/"

    s = strip_query_and_fragment(s).strip()
    if not s:
        return "/" if had_scheme else ""

    # Replace `${expr}` before `{...}` so `$` is not stranded.
    s = re.sub(r"\$\{[^}]*\}", "{param}", s)
    s = re.sub(r"<[^<>]+>", "{param}", s)
    s = re.sub(r"\{[^{}]+\}", "{param}", s)
    s = re.sub(
        r"(?:^|(?<=/)):[A-Za-z_][A-Za-z0-9_]*(?:\([^)]*\))?\??",
        "{param}",
        s,
    )
    s = re.sub(r"/{2,}", "/", s)
    if not s.startswith("/"):
        s = "/" + s
    if len(s) > 1:
        s = s.rstrip("/") or "/"
    return s


def split_route_method(route: str) -> tuple[str | None, str]:
    """Split optional leading HTTP method and normalize the path template."""
    if not route or not isinstance(route, str):
        return None, ""
    s = route.strip()
    if not s:
        return None, ""
    m_verb = _HTTP_METHOD_PREFIX_RE.match(s)
    if m_verb:
        return m_verb.group(1).upper(), normalize_route_template(m_verb.group(2))
    return None, normalize_route_template(s)


def join_route_paths(prefix: str, subpath: str) -> str:
    """Join a controller/router prefix with a subpath and normalize canonically."""
    p = (prefix or "").strip()
    sub = (subpath or "").strip()
    if not p and not sub:
        return "/"
    if not p:
        return normalize_route_template(sub)
    if not sub or sub == "/":
        return normalize_route_template(p)
    return normalize_route_template(f"{p.rstrip('/')}/{sub.lstrip('/')}")


def canonical_event_name(raw_topic: str) -> str:
    """Normalize an ARN or HTTP topic URI to its short canonical event name."""
    val = (raw_topic or "").strip()
    if not val:
        return ""
    if val.startswith("arn:"):
        return val.rsplit(":", 1)[-1].rsplit("/", 1)[-1].strip()
    if val.startswith(("http://", "https://")):
        return val.rstrip("/").rsplit("/", 1)[-1].strip()
    return val
