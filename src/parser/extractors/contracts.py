"""Polyglot async event, env config, and SQL/ORM table lineage extractors."""

import re
from dataclasses import dataclass, field

from ...models.routes import canonical_event_name
from ...models.schema import CallEdge, Symbol
from .._utils import strip_comments_and_strings
from .brace_regex import ScopeTables
from .routes import (
    EndpointSink,
    RoutePatterns,
    extract_client_http_calls,
    extract_fallback_routes,
    extract_js_ts_routes,
    extract_python_routes,
    resolve_caller_symbol,
)

_PRODUCER_CALL_RE = re.compile(
    r"(?:"
    r"(?:[A-Za-z_][A-Za-z0-9_.]*\.)?"
    r"(?:producer|kafka_producer|kafkaProducer|broker|publisher|sns|sqs|"
    r"bus|event_bus|eventBus|emitter|eventEmitter|events|redis|pubsub|"
    r"channel|queue|bullQueue|celery_app|app)\."
    r"(?:send|send_message|sendMessage|produce|publish|emit|send_task|add)"
    r"|\b(?:produce|basic_publish|publish_event|emit_event|send_event)"
    r")\s*\(([^)\n]*(?:\n[^)\n]*)?)"
)
_CONSUMER_DEC_RE = re.compile(
    r"@(?:kafka_consumer|consumer|subscribe|consume|event_handler|on_event|"
    r"OnEvent|EventPattern|MessagePattern|RabbitSubscribe|Processor|"
    r"SqsMessageHandler|KafkaListener|RabbitListener|EventListener|"
    r"(?:celery_app|app|celery)\.task|shared_task)\s*\(([^)]*)\)"
)
_CONSUMER_CALL_RE = re.compile(
    r"(?:"
    r"(?:[A-Za-z_][A-Za-z0-9_.]*\.)?"
    r"(?:consumer|kafka_consumer|kafkaConsumer|redis|pubsub|bus|event_bus|"
    r"eventBus|emitter|eventEmitter|events|channel|queue|bullQueue|mq)\."
    r"(?:subscribe|consume|on|basic_consume|process)"
    r"|\b(?:subscribe|consume|basic_consume)"
    r")\s*\(([^)\n]*)"
)
_NAMED_TOPIC_RE = re.compile(
    r"(?:topic|topics|channel|routing_key|routingKey|queue|queues|event|TopicArn|"
    r"QueueUrl|name)\s*[:=]\s*[\[\(\s]*"
    r"(?:\"([^\"]+)\"|'([^']+)'|`([^`]+)`)"
)
_ANY_STR_RE = re.compile(r'"([^"\n]+)"|\'([^\'\n]+)\'|`([^`\n]+)`')
_EVENT_SCAN_SPECS: tuple[tuple[re.Pattern[str], str, bool], ...] = (
    (_PRODUCER_CALL_RE, "PUBLISHES_EVENT", True),
    (_CONSUMER_DEC_RE, "CONSUMES_EVENT", False),
    (_CONSUMER_CALL_RE, "CONSUMES_EVENT", False),
)

_ENV_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"""os\.environ(?:\.get)?\s*(?:\[|\()\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""
    ),
    re.compile(r"""\bos\.getenv\s*\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(r"""process\.env\.([A-Za-z_][A-Za-z0-9_]*)"""),
    re.compile(r"""process\.env\[\s*["'`]([A-Za-z_][A-Za-z0-9_]*)["'`]\s*\]"""),
    re.compile(r"""Deno\.env\.get\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(r"""import\.meta\.env\.([A-Za-z_][A-Za-z0-9_]*)"""),
    re.compile(r"""os\.(?:Getenv|LookupEnv)\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(
        r"""(?:std::)?env::(?:var|var_os)\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""
    ),
    re.compile(r"""option_env!\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(r"""System\.getenv\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(
        r"""Environment\.GetEnvironmentVariable\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""
    ),
    re.compile(r"""\bENV(?:\.fetch)?(?:\[|\()\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(r"""\bgetenv\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
)
_ENV_IGNORED_NAMES: frozenset[str] = frozenset(
    {"hasOwnProperty", "toString", "valueOf"}
)

_SQL_DML_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\bSELECT\b[\s\S]{1,400}?\bFROM\s+"
        r"(?:[`\"\[]?[A-Za-z_][A-Za-z0-9_]*[`\"\]]?\.)?[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"\]]?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bJOIN\s+(?:[`\"\[]?[A-Za-z_][A-Za-z0-9_]*[`\"\]]?\.)?[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"\]]?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bINSERT\s+INTO\s+(?:[`\"\[]?[A-Za-z_][A-Za-z0-9_]*[`\"\]]?\.)?[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"\]]?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bUPDATE\s+(?:[`\"\[]?[A-Za-z_][A-Za-z0-9_]*[`\"\]]?\.)?[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"\]]?\s+SET\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bDELETE\s+FROM\s+(?:[`\"\[]?[A-Za-z_][A-Za-z0-9_]*[`\"\]]?\.)?[`\"\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"\]]?",
        re.IGNORECASE,
    ),
)
_SQL_NON_TABLES: frozenset[str] = frozenset(
    {
        "select",
        "from",
        "where",
        "set",
        "values",
        "dual",
        "lateral",
        "unnest",
        "generate_series",
        "json_table",
        "only",
    }
)
_STR_LIT_RE = re.compile(
    r'"""([\s\S]*?)"""|\'\'\'([\s\S]*?)\'\'\'|"([^"\n]*)"|\'([^\'\n]*)\'|`([\s\S]*?)`'
)
_ORM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"""__tablename__\s*=\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(r"""\bdb_table\s*=\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(r"""@Entity\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(r"""@Entity\(\s*\{[^}]*\bname\s*:\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""),
    re.compile(
        r"""@Table\(\s*(?:\{[^}]*\btableName\s*:\s*|name\s*=\s*)?["']([A-Za-z_][A-Za-z0-9_]*)["']"""
    ),
    re.compile(
        r"""\bprisma\.([A-Za-z_][A-Za-z0-9_]*)\.(?:findMany|findFirst|findUnique|findFirstOrThrow|findUniqueOrThrow|create|createMany|update|updateMany|delete|deleteMany|upsert|count|aggregate|groupBy)\s*\("""
    ),
    re.compile(
        r"""TableName\s*\(\)\s*string\s*\{\s*return\s*["']([A-Za-z_][A-Za-z0-9_]*)["']"""
    ),
    re.compile(r"""table!\s*\{\s*([A-Za-z_][A-Za-z0-9_]*)"""),
)


@dataclass(frozen=True, slots=True)
class ScopeContext:
    """File identity, normalized language, and scope maps for contract extraction."""

    repo_id: str
    file_path: str
    language: str = ""
    scopes: ScopeTables | None = None


@dataclass(slots=True)
class TableQueryContext:
    """Accumulates deduplicated `QUERIES_TABLE` edges for a single file."""

    repo_id: str
    file_path: str
    edges: list[CallEdge] = field(default_factory=list)
    seen: set[tuple[str, str, int]] = field(default_factory=set)


@dataclass(slots=True)
class ContractSink:
    """Shared accumulator passed across contract extractors for one file."""

    repo_id: str
    file_path: str
    scan_lines: list[str]
    scopes: ScopeTables | None
    symbols: list[Symbol] = field(default_factory=list)
    edges: list[CallEdge] = field(default_factory=list)


def _pick_positional_topic(strs: list[str], prefer_second: bool) -> list[str]:
    if not strs:
        return []
    if prefer_second and len(strs) >= 2 and strs[1].strip():
        return [strs[1]]
    if strs[0].strip():
        return [strs[0]]
    if len(strs) >= 2 and strs[1].strip():
        return [strs[1]]
    return []


def _extract_event_topics(args_str: str, *, prefer_second: bool = False) -> list[str]:
    named = [
        val
        for m in _NAMED_TOPIC_RE.finditer(args_str)
        if (val := m.group(1) or m.group(2) or m.group(3))
    ]
    if named:
        return named
    strs = [
        g
        for m in _ANY_STR_RE.finditer(args_str)
        if (g := m.group(1) or m.group(2) or m.group(3)) is not None
    ]
    return _pick_positional_topic(strs, prefer_second)


def _emit_event_contract(
    sink: ContractSink,
    topic_raw: str,
    edge_type: str,
    lineno: int,
    seen: set[tuple[str, str, int]],
) -> None:
    topic = canonical_event_name(topic_raw)
    if not topic or topic.startswith("/") or len(topic) < 2:
        return
    key = (edge_type, topic, lineno)
    if key in seen:
        return
    seen.add(key)
    caller = resolve_caller_symbol(lineno, sink.scopes, sink.scan_lines)
    role = "publishes" if edge_type == "PUBLISHES_EVENT" else "consumes"
    repo, fp = sink.repo_id, sink.file_path
    sid = f"{repo}:{fp}:event:{role}:{topic}:{lineno}"
    sink.symbols.append(
        Symbol(
            sid,
            repo,
            topic,
            "event_contract",
            fp,
            lineno,
            f"event {role} {topic}"[:100],
        )
    )
    eid = f"{repo}:{fp}:{lineno}:{edge_type}:{caller}->{topic}"
    sink.edges.append(
        CallEdge(eid, repo, fp, caller, None, None, topic, edge_type, lineno)
    )


def _scan_line_events(
    sink: ContractSink, line: str, lineno: int, seen: set[tuple[str, str, int]]
) -> None:
    for regex, edge_type, check_amqp in _EVENT_SCAN_SPECS:
        for match in regex.finditer(line):
            prefer_second = check_amqp and "basic_publish" in match.group(0)
            for topic in _extract_event_topics(
                match.group(1), prefer_second=prefer_second
            ):
                _emit_event_contract(sink, topic, edge_type, lineno, seen)


def extract_event_contracts(sink: ContractSink) -> None:
    """Extract async event producer/consumer contracts and edges into *sink*."""
    seen: set[tuple[str, str, int]] = set()
    for idx, line in enumerate(sink.scan_lines):
        _scan_line_events(sink, line, idx + 1, seen)


def _scan_line_env(
    sink: ContractSink, line: str, lineno: int, seen_env: set[tuple[str, int]]
) -> None:
    repo, fp = sink.repo_id, sink.file_path
    for pat in _ENV_PATTERNS:
        for m_env in pat.finditer(line):
            var_name = m_env.group(1)
            if var_name in _ENV_IGNORED_NAMES or (var_name, lineno) in seen_env:
                continue
            seen_env.add((var_name, lineno))
            caller = resolve_caller_symbol(lineno, sink.scopes, sink.scan_lines)
            eid = f"{repo}:{fp}:{lineno}:READS_ENV:{caller}->{var_name}"
            sink.edges.append(
                CallEdge(
                    eid, repo, fp, caller, None, None, var_name, "READS_ENV", lineno
                )
            )


def extract_env_reads(sink: ContractSink) -> None:
    """Extract `READS_ENV` edges for environment variable accesses."""
    seen_env: set[tuple[str, int]] = set()
    for idx, line in enumerate(sink.scan_lines):
        _scan_line_env(sink, line, idx + 1, seen_env)


def emit_table_query_edges(
    ctx: TableQueryContext, sql_text: str, base_lineno: int, caller: str
) -> None:
    """Emit deduplicated `QUERIES_TABLE` edges for SQL DML statements in *sql_text*."""
    repo, fp = ctx.repo_id, ctx.file_path
    for pat in _SQL_DML_PATTERNS:
        for m_tbl in pat.finditer(sql_text):
            tbl = m_tbl.group(1)
            if tbl.lower() in _SQL_NON_TABLES:
                continue
            lineno = base_lineno + sql_text[: m_tbl.start()].count("\n")
            key = (caller, tbl, lineno)
            if key in ctx.seen:
                continue
            ctx.seen.add(key)
            eid = f"{repo}:{fp}:{lineno}:QUERIES_TABLE:{caller}->{tbl}"
            ctx.edges.append(
                CallEdge(
                    eid, repo, fp, caller, None, None, tbl, "QUERIES_TABLE", lineno
                )
            )


def _scan_orm_line(
    sink: ContractSink, line: str, lineno: int, table_ctx: TableQueryContext
) -> None:
    repo, fp = sink.repo_id, sink.file_path
    for pat in _ORM_PATTERNS:
        for m_orm in pat.finditer(line):
            tbl = m_orm.group(1)
            caller = resolve_caller_symbol(lineno, sink.scopes, sink.scan_lines)
            key = (caller, tbl, lineno)
            if key in table_ctx.seen:
                continue
            table_ctx.seen.add(key)
            eid = f"{repo}:{fp}:{lineno}:QUERIES_TABLE:{caller}->{tbl}"
            sink.edges.append(
                CallEdge(
                    eid, repo, fp, caller, None, None, tbl, "QUERIES_TABLE", lineno
                )
            )


def extract_code_table_lineage(sink: ContractSink, scan_content: str) -> None:
    """Extract `QUERIES_TABLE` edges from embedded SQL literals and ORM declarations."""
    table_ctx = TableQueryContext(sink.repo_id, sink.file_path, edges=sink.edges)
    for m_str in _STR_LIT_RE.finditer(scan_content):
        lit = next((g for g in m_str.groups() if g is not None), "")
        if not lit:
            continue
        start_ln = scan_content[: m_str.start()].count("\n") + 1
        caller = resolve_caller_symbol(start_ln, sink.scopes, sink.scan_lines)
        emit_table_query_edges(table_ctx, lit, start_ln, caller)
    for idx, line in enumerate(sink.scan_lines):
        _scan_orm_line(sink, line, idx + 1, table_ctx)


def extract_api_and_contract_edges(
    scope: ScopeContext,
    content: str,
    patterns: RoutePatterns | None = None,
) -> tuple[list[Symbol], list[CallEdge]]:
    """Extract HTTP endpoints, client API calls, event contracts, env reads, and table lineage."""
    lang = (scope.language or "").lower()
    scan_content = (
        strip_comments_and_strings(content, lang, keep_strings=True)
        if lang
        else content
    )
    lines = scan_content.splitlines()
    route_pats = patterns or RoutePatterns()
    ep_sink = EndpointSink(scope.repo_id, scope.file_path)

    if lang == "python":
        extract_python_routes(ep_sink, content, lines)
    elif lang in ("typescript", "javascript"):
        extract_js_ts_routes(ep_sink, content, lang, lines, route_pats)
    else:
        extract_fallback_routes(ep_sink, lines, route_pats)

    extract_client_http_calls(ep_sink, lines, scope.scopes, route_pats)
    c_sink = ContractSink(
        scope.repo_id,
        scope.file_path,
        lines,
        scope.scopes,
        symbols=ep_sink.symbols,
        edges=ep_sink.edges,
    )
    extract_event_contracts(c_sink)
    extract_env_reads(c_sink)
    extract_code_table_lineage(c_sink, scan_content)
    return c_sink.symbols, c_sink.edges
