"""Pure vector-search and v2-migration batch helpers for VectorStore."""

import heapq
import json
import math
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from ..models.schema import CodeChunk


@dataclass(frozen=True)
class DualQuery:
    """Encoded dual-vector search query parameters."""

    sig_vec: Sequence[float]
    body_vec: Sequence[float]
    sig_weight: float
    limit: int


@dataclass(frozen=True)
class F16RescoreOps:
    """Injected float16 normalization/unpacking/batching operations."""

    l2_normalize: Callable[[Sequence[float]], tuple[float, ...]]
    unpack_f16: Callable[[bytes], tuple[float, ...]]
    chunked: Callable[[Sequence[Any], int], Iterable[Sequence[Any]]]
    sql_in_batch: int


def prepare_v2_migration_batch(
    rows: Sequence[tuple[Any, ...]],
    pack_vector_row: Callable[
        [str, str, Sequence[float], Sequence[float]], tuple[Any, ...]
    ],
) -> tuple[int, list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Convert raw legacy chunks_v2 rows into (last_rowid, meta_batch, vec_batch)."""
    meta_batch: list[tuple[Any, ...]] = []
    vec_batch: list[tuple[Any, ...]] = []
    last_rowid = 0
    for row in rows:
        last_rowid = row[0]
        sig_vec = json.loads(row[14]) if row[14] else []
        body_vec = json.loads(row[15]) if row[15] else []
        meta_batch.append(row[1:14])
        vec_batch.append(pack_vector_row(row[1], row[2], sig_vec, body_vec))
    return last_rowid, meta_batch, vec_batch


def encode_dual_query(
    engine: Any,
    query: str,
    has_real_method: Callable[[Any, str], bool],
) -> tuple[Sequence[float], Sequence[float]] | None:
    """Encode *query* into (signature_vec, body_vec), or None if invalid."""
    if has_real_method(engine, "encode_query_dual"):
        query_sig_vec, query_body_vec = engine.encode_query_dual(query)
    else:
        query_sig_vec = engine.encode_text(query, field_type="signature")
        query_body_vec = engine.encode_text(query, field_type="body")
    if (
        not query_sig_vec
        or not query_body_vec
        or len(query_sig_vec) != len(query_body_vec)
    ):
        return None
    return query_sig_vec, query_body_vec


def shortlist_hamming_candidates(
    entries: Sequence[tuple[str, str, int, int, int]],
    repo_filter: set[str] | None,
    query: DualQuery,
    q_sign_ints: tuple[int, int],
) -> list[str]:
    """Stage 1: Coarse 1-bit Hamming filtering in RAM."""
    dim = len(query.sig_vec)
    filtered = [
        entry
        for entry in entries
        if (repo_filter is None or entry[1] in repo_filter) and entry[2] == dim
    ]
    if not filtered:
        return []

    candidate_pool = max(250, query.limit * 10)
    if len(filtered) <= candidate_pool:
        return [entry[0] for entry in filtered]

    q_sig_int, q_body_int = q_sign_ints
    sig_weight = query.sig_weight
    body_weight = 1.0 - sig_weight
    top_candidates = heapq.nlargest(
        candidate_pool,
        filtered,
        key=lambda entry: (
            1.0
            - (
                sig_weight * (q_sig_int ^ entry[3]).bit_count()
                + body_weight * (q_body_int ^ entry[4]).bit_count()
            )
            / dim
        ),
    )
    return [entry[0] for entry in top_candidates]


def _compute_f16_dots(
    blobs: tuple[bytes, bytes],
    query_norms: tuple[tuple[float, ...], tuple[float, ...]],
    query_arrs: tuple[Any, Any],
    np_mod: Any,
    unpack_f16: Callable[[bytes], tuple[float, ...]],
) -> tuple[float, float]:
    """Compute exact (dot_sig, dot_body) using NumPy when available, else stdlib."""
    sig_blob, body_blob = blobs
    if np_mod is not None:
        q_sig_arr, q_body_arr = query_arrs
        dot_sig = float(
            np_mod.dot(
                q_sig_arr,
                np_mod.frombuffer(sig_blob, dtype="<f2").astype(np_mod.float32),
            )
        )
        dot_body = float(
            np_mod.dot(
                q_body_arr,
                np_mod.frombuffer(body_blob, dtype="<f2").astype(np_mod.float32),
            )
        )
        return dot_sig, dot_body
    q_sig_norm, q_body_norm = query_norms
    return (
        math.sumprod(q_sig_norm, unpack_f16(sig_blob)),
        math.sumprod(q_body_norm, unpack_f16(body_blob)),
    )


def rescore_f16_candidates(
    cursor: sqlite3.Cursor,
    shortlist_ids: Sequence[str],
    query: DualQuery,
    np_mod: Any,
    ops: F16RescoreOps,
) -> list[tuple[str, float]]:
    """Stage 2: Exact float16 dot-product rescoring over shortlisted chunk IDs."""
    q_sig_norm = ops.l2_normalize(query.sig_vec)
    q_body_norm = ops.l2_normalize(query.body_vec)
    query_norms = (q_sig_norm, q_body_norm)
    query_arrs = (
        (
            np_mod.asarray(q_sig_norm, dtype=np_mod.float32),
            np_mod.asarray(q_body_norm, dtype=np_mod.float32),
        )
        if np_mod is not None
        else (None, None)
    )

    expected_bytes = len(query.sig_vec) * 2
    sig_weight = query.sig_weight
    body_weight = 1.0 - sig_weight
    scored: list[tuple[str, float]] = []
    for batch in ops.chunked(shortlist_ids, ops.sql_in_batch):
        placeholders = ",".join("?" for _ in batch)
        cursor.execute(
            f"SELECT chunk_id, sig_f16, body_f16 FROM chunk_vectors WHERE chunk_id IN ({placeholders})",  # nosec B608  # parameterized '?' placeholders only
            batch,
        )
        for chunk_id, sig_blob, body_blob in cursor.fetchall():
            if len(sig_blob) != expected_bytes or len(body_blob) != expected_bytes:
                continue
            dot_sig, dot_body = _compute_f16_dots(
                (sig_blob, body_blob),
                query_norms,
                query_arrs,
                np_mod,
                ops.unpack_f16,
            )
            composite_sim = (sig_weight * max(0.0, min(1.0, dot_sig))) + (
                body_weight * max(0.0, min(1.0, dot_body))
            )
            if composite_sim > 0.05:
                scored.append((chunk_id, composite_sim))

    scored.sort(key=lambda item: item[1], reverse=True)
    return scored[: query.limit]


def hydrate_chunks_by_id(
    cursor: sqlite3.Cursor,
    chunk_ids: Sequence[str],
    meta_columns: str,
    row_to_chunk: Callable[[tuple[Any, ...]], CodeChunk],
    batch_size: int,
) -> dict[str, CodeChunk]:
    """Fetch CodeChunk metadata rows for *chunk_ids* in bounded SQL batches."""
    chunk_by_id: dict[str, CodeChunk] = {}
    for start in range(0, len(chunk_ids), batch_size):
        batch = chunk_ids[start : start + batch_size]
        placeholders = ",".join("?" for _ in batch)
        cursor.execute(
            f"SELECT {meta_columns} FROM chunks_meta WHERE chunk_id IN ({placeholders})",  # nosec B608  # parameterized '?' placeholders; static column tuple
            batch,
        )
        for row in cursor.fetchall():
            chunk = row_to_chunk(row)
            chunk_by_id[chunk.chunk_id] = chunk
    return chunk_by_id
