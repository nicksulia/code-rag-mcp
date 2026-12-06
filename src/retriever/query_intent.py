"""
Deterministic, sub-millisecond query-intent classification for adaptive hybrid retrieval.
Routes queries across DEFAULT, EXACT_IDENTIFIER, CONCEPTUAL, TEST_LOOKUP, and INFRA_SCHEMA profiles.
"""

from dataclasses import dataclass
from enum import Enum
import re
from typing import Optional


class QueryIntent(str, Enum):
    DEFAULT = "default"
    EXACT_IDENTIFIER = "exact_identifier"
    CONCEPTUAL = "conceptual"
    TEST_LOOKUP = "test_lookup"
    INFRA_SCHEMA = "infra_schema"


@dataclass(frozen=True)
class IntentProfile:
    intent: QueryIntent
    dense_weight_mult: float
    sparse_weight_mult: float
    sig_weight: float
    path_weight: float
    override_test_penalty: Optional[float] = None
    override_fixture_penalty: Optional[float] = None
    suggested_expand: Optional[str] = None


_DEFAULT_PROFILE = IntentProfile(
    intent=QueryIntent.DEFAULT,
    dense_weight_mult=1.0,
    sparse_weight_mult=1.0,
    sig_weight=0.6,
    path_weight=3.0,
)

_TEST_LOOKUP_PROFILE = IntentProfile(
    intent=QueryIntent.TEST_LOOKUP,
    dense_weight_mult=1.0,
    sparse_weight_mult=1.15,
    sig_weight=0.6,
    path_weight=4.0,
    override_test_penalty=1.0,
    override_fixture_penalty=1.0,
)

_INFRA_SCHEMA_PROFILE = IntentProfile(
    intent=QueryIntent.INFRA_SCHEMA,
    dense_weight_mult=0.85,
    sparse_weight_mult=1.25,
    sig_weight=0.4,
    path_weight=4.5,
)

_EXACT_IDENTIFIER_PROFILE = IntentProfile(
    intent=QueryIntent.EXACT_IDENTIFIER,
    dense_weight_mult=0.75,
    sparse_weight_mult=1.4,
    sig_weight=0.75,
    path_weight=3.0,
    suggested_expand="both",
)

_EXACT_IDENTIFIER_PATH_PROFILE = IntentProfile(
    intent=QueryIntent.EXACT_IDENTIFIER,
    dense_weight_mult=0.75,
    sparse_weight_mult=1.4,
    sig_weight=0.75,
    path_weight=4.0,
    suggested_expand="both",
)

_CONCEPTUAL_PROFILE = IntentProfile(
    intent=QueryIntent.CONCEPTUAL,
    dense_weight_mult=1.3,
    sparse_weight_mult=0.75,
    sig_weight=0.45,
    path_weight=3.0,
    suggested_expand="upstream",
)

_TEST_WORDS_RE = re.compile(
    r"\b(?:tests?|testing|unittest|pytest|specs?|fixtures?|testdata|"
    r"mocks?|mocking|stubs?|snapshots?|benchmarks?|conftest)\b",
    re.IGNORECASE,
)
_TEST_SNAKE_RE = re.compile(
    r"\b(?:test_[A-Za-z0-9_]+|[A-Za-z0-9_]+_test)\b",
    re.IGNORECASE,
)
# Case-sensitive so normal English words like "latest" or "Latest" never trigger TEST_LOOKUP.
_TEST_PASCAL_RE = re.compile(r"\b[A-Z][A-Za-z0-9]*Tests?\b")
_TEST_EXT_RE = re.compile(r"\.(?:test|spec)\.[jt]sx?\b", re.IGNORECASE)

_INFRA_WORDS_RE = re.compile(
    r"\b(?:dockerfile|docker|compose|kubernetes|k8s|helm|terraform|yaml|yml|"
    r"toml|json|sql|schema|schemas|migration|migrations|alembic|protobuf|proto|"
    r"openapi|swagger|graphql|ci|workflow|workflows|github|actions|nginx|env|"
    r"config|configs|makefile|pyproject|package\.json|requirements\.txt)\b",
    re.IGNORECASE,
)
_INFRA_EXT_RE = re.compile(
    r"\.(?:sql|proto|ya?ml|toml|tf|hcl|graphql|json|sh|env)\b",
    re.IGNORECASE,
)

# Case-sensitive exact symbol/member/path detection.
_EXACT_IDENT_RE = re.compile(
    r"(?:[a-z][A-Z]|[A-Z]{2,}[a-z]|[A-Za-z0-9]_[A-Za-z0-9_]*|_[A-Za-z0-9]+|"
    r"::|->|[A-Za-z_]\w*\.[A-Za-z_]\w*|[A-Za-z0-9_-]+/[A-Za-z0-9_./-]+)"
)

_CONCEPTUAL_LEAD_RE = re.compile(
    r"^(?:how|why|what|where|when|which|explain|describe|overview|understand)\b",
    re.IGNORECASE,
)
_CONCEPTUAL_KW_RE = re.compile(
    r"\b(?:how\s+to|how\s+does|how\s+do|architecture|workflow|design\s+pattern|"
    r"mechanism|pipeline|lifecycle|overview|works?|implemented)\b",
    re.IGNORECASE,
)


def classify_query_intent(query: str) -> IntentProfile:
    """Classify *query* into a QueryIntent profile using fast regex heuristics."""
    if not query or not query.strip():
        return _DEFAULT_PROFILE

    stripped = query.strip()

    if (
        _TEST_WORDS_RE.search(stripped)
        or _TEST_SNAKE_RE.search(stripped)
        or _TEST_PASCAL_RE.search(stripped)
        or _TEST_EXT_RE.search(stripped)
    ):
        return _TEST_LOOKUP_PROFILE

    if _INFRA_WORDS_RE.search(stripped) or _INFRA_EXT_RE.search(stripped):
        return _INFRA_SCHEMA_PROFILE

    if _EXACT_IDENT_RE.search(stripped):
        if "/" in stripped or "." in stripped:
            return _EXACT_IDENTIFIER_PATH_PROFILE
        return _EXACT_IDENTIFIER_PROFILE

    if (
        _CONCEPTUAL_LEAD_RE.search(stripped)
        or _CONCEPTUAL_KW_RE.search(stripped)
        or stripped.endswith("?")
        or len(stripped.split()) >= 4
    ):
        return _CONCEPTUAL_PROFILE

    return _DEFAULT_PROFILE
