"""Pure parsing and argument-filtering helpers for Stage-3 cross-encoder rerankers."""

import math
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class _ScoreSchema:
    id_keys: tuple[str, ...]
    score_keys: tuple[str, ...]
    strict_numeric: bool
    label: str


def _iter_logprob_entry_tokens(entry: dict[str, Any]) -> Iterator[tuple[Any, Any]]:
    top_lp = entry.get("top_logprobs")
    if isinstance(top_lp, list):
        for alt in top_lp:
            if isinstance(alt, dict):
                yield alt.get("token"), alt.get("logprob")
    elif isinstance(top_lp, dict):
        yield from top_lp.items()
    yield entry.get("token"), entry.get("logprob")


def _update_yes_no_logprob(
    lp_yes: float | None,
    lp_no: float | None,
    token: Any,
    lp: Any,
) -> tuple[float | None, float | None]:
    if not isinstance(token, str) or isinstance(lp, bool):
        return lp_yes, lp_no
    if not isinstance(lp, (int, float)):
        return lp_yes, lp_no
    val = float(lp)
    if not math.isfinite(val):
        return lp_yes, lp_no
    norm = token.strip().lower()
    if norm == "yes":
        return (val if lp_yes is None else max(lp_yes, val)), lp_no
    if norm == "no":
        return lp_yes, (val if lp_no is None else max(lp_no, val))
    return lp_yes, lp_no


def _extract_yes_no_logprobs(logprobs: Any) -> tuple[float | None, float | None]:
    """Extract highest finite logprobs for 'yes' and 'no' tokens from Ollama logprobs."""
    if not isinstance(logprobs, list) or not logprobs:
        return None, None

    lp_yes: float | None = None
    lp_no: float | None = None
    for entry in logprobs:
        if not isinstance(entry, dict):
            continue
        for token, lp in _iter_logprob_entry_tokens(entry):
            lp_yes, lp_no = _update_yes_no_logprob(lp_yes, lp_no, token, lp)
        if lp_yes is not None or lp_no is not None:
            break

    return lp_yes, lp_no


def _parse_validated_index(
    raw_idx: Any, pool_len: int, seen: dict[int, float], label: str
) -> int:
    if not isinstance(raw_idx, int) or isinstance(raw_idx, bool):
        raise ValueError(f"{label} item has invalid index: {raw_idx!r}")
    if raw_idx < 0 or raw_idx >= pool_len:
        raise ValueError(f"{label} item index {raw_idx} out of bounds [0, {pool_len})")
    if raw_idx in seen:
        raise ValueError(f"{label} returned duplicate index {raw_idx}")
    return raw_idx


def _parse_validated_score(
    raw_score: Any, idx: int, *, strict_numeric: bool, label: str
) -> float:
    if isinstance(raw_score, (bool, str, bytes)) or raw_score is None:
        raise ValueError(f"{label} item {idx} missing numeric score")
    if strict_numeric and not isinstance(raw_score, (int, float)):
        raise ValueError(f"{label} item {idx} missing numeric score")
    score_val = float(raw_score)
    if not math.isfinite(score_val):
        raise ValueError(f"{label} item {idx} score is non-finite")
    return score_val


def _parse_indexed_score_items(
    raw_items: list[Any],
    pool_len: int,
    schema: _ScoreSchema,
) -> dict[int, float]:
    scored_by_idx: dict[int, float] = {}
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError(f"{schema.label} item must be a dict")
        raw_idx = next(
            (item[k] for k in schema.id_keys if item.get(k) is not None), None
        )
        idx = _parse_validated_index(raw_idx, pool_len, scored_by_idx, schema.label)
        raw_score = next(
            (item[k] for k in schema.score_keys if item.get(k) is not None), None
        )
        scored_by_idx[idx] = _parse_validated_score(
            raw_score, idx, strict_numeric=schema.strict_numeric, label=schema.label
        )
    return scored_by_idx


def _filter_kwargs(kwargs: dict[str, Any], allowed: tuple[str, ...]) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if k in allowed and v is not None}
