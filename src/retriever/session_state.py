"""
Session-aware retrieval state store (bounded LRU + TTL) and Maximal Marginal Relevance (MMR)
result diversification over unpacked body vectors.
"""

from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import threading
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from ..indexer.vector_store import cosine_similarity
from ..models.schema import SearchResult


def content_hash(raw_content: Optional[str]) -> str:
    """Return deterministic 16-char SHA-256 prefix for chunk content invalidation."""
    return hashlib.sha256((raw_content or "").encode("utf-8")).hexdigest()[:16]


@dataclass
class _SessionEntry:
    last_accessed: float
    seen_chunks: Dict[str, str] = field(default_factory=dict)


class RetrievalSessionStore:
    """
    Thread-safe bounded LRU + TTL store mapping `session_id` -> `{chunk_id: content_hash}`
    to avoid re-sending unchanged chunk bodies within an active retrieval session.
    """

    def __init__(
        self,
        max_sessions: int = 128,
        ttl_seconds: float = 1800.0,
        clock: Optional[Callable[[], float]] = None,
    ):
        self.max_sessions = max(1, int(max_sessions))
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._sessions: "OrderedDict[str, _SessionEntry]" = OrderedDict()

    def _prune_expired(self, now: float) -> None:
        if self.ttl_seconds <= 0.0:
            self._sessions.clear()
            return
        expired = [
            sid
            for sid, entry in self._sessions.items()
            if (now - entry.last_accessed) > self.ttl_seconds
        ]
        for sid in expired:
            self._sessions.pop(sid, None)

    def is_seen(self, session_id: str, chunk_id: str, raw_content: str) -> bool:
        """
        Return True iff `session_id` is active and previously received `chunk_id`
        with identical `raw_content` hash.
        """
        if not session_id or not chunk_id:
            return False
        now = self._clock()
        digest = content_hash(raw_content)
        with self._lock:
            self._prune_expired(now)
            entry = self._sessions.get(session_id)
            if entry is None:
                return False
            entry.last_accessed = now
            self._sessions.move_to_end(session_id)
            return entry.seen_chunks.get(chunk_id) == digest

    def mark_seen(self, session_id: str, items: Sequence[Tuple[str, str]]) -> None:
        """Record `(chunk_id, raw_content)` pairs as delivered in `session_id`."""
        if not session_id or not items:
            return
        now = self._clock()
        with self._lock:
            self._prune_expired(now)
            entry = self._sessions.get(session_id)
            if entry is None:
                while len(self._sessions) >= self.max_sessions:
                    self._sessions.popitem(last=False)
                entry = _SessionEntry(last_accessed=now)
                self._sessions[session_id] = entry
            else:
                entry.last_accessed = now
                self._sessions.move_to_end(session_id)

            for chunk_id, raw_content in items:
                if chunk_id:
                    entry.seen_chunks[chunk_id] = content_hash(raw_content)

    def clear_session(self, session_id: str) -> bool:
        with self._lock:
            return self._sessions.pop(session_id, None) is not None

    def __len__(self) -> int:
        now = self._clock()
        with self._lock:
            self._prune_expired(now)
            return len(self._sessions)


def _max_similarity_to_selected(
    candidate_vec: Optional[Sequence[float]],
    selected_vecs: Sequence[Optional[Sequence[float]]],
) -> float:
    """Return max cosine similarity between candidate_vec and any selected vector."""
    if not candidate_vec or not selected_vecs:
        return 0.0
    max_sim = 0.0
    for vec_s in selected_vecs:
        if vec_s:
            sim = cosine_similarity(candidate_vec, vec_s)
            if sim > max_sim:
                max_sim = sim
    return max_sim


def _pick_next_mmr_index(
    remaining: Sequence[int],
    norm_scores: Sequence[float],
    candidate_vecs: Sequence[Optional[Sequence[float]]],
    selected_vecs: Sequence[Optional[Sequence[float]]],
    lam: float,
) -> int:
    """Select the remaining candidate index maximizing the MMR objective."""
    best_idx = remaining[0]
    best_mmr = -float("inf")
    for idx in remaining:
        max_sim = _max_similarity_to_selected(candidate_vecs[idx], selected_vecs)
        mmr_score = (lam * norm_scores[idx]) - ((1.0 - lam) * max_sim)
        if mmr_score > best_mmr + 1e-12:
            best_mmr = mmr_score
            best_idx = idx
    return best_idx


def mmr_select(
    candidates: Sequence[SearchResult],
    body_vectors: Optional[Dict[str, Sequence[float]]],
    top_k: int,
    lambda_param: float = 0.75,
) -> List[SearchResult]:
    """
    Select up to `top_k` results via Maximal Marginal Relevance (MMR):
      argmax_c [lambda * norm_score(c) - (1 - lambda) * max_s cos(vec_c, vec_s)]
    Gracefully treats missing body vectors as zero inter-chunk similarity.
    """
    if not candidates or top_k <= 0:
        return []

    k = min(len(candidates), int(top_k))
    if len(candidates) <= 1 or k == 1:
        return list(candidates[:k])

    lam = max(0.0, min(1.0, float(lambda_param)))
    vectors = body_vectors or {}
    max_score = max(float(r.score) for r in candidates)
    norm_scores = [
        (float(r.score) / max_score) if max_score > 0.0 else 0.0 for r in candidates
    ]
    candidate_vecs = [vectors.get(r.chunk.chunk_id) for r in candidates]

    selected_indices: List[int] = []
    selected_vecs: List[Optional[Sequence[float]]] = []
    remaining = list(range(len(candidates)))

    while remaining and len(selected_indices) < k:
        best_idx = _pick_next_mmr_index(
            remaining, norm_scores, candidate_vecs, selected_vecs, lam
        )
        selected_indices.append(best_idx)
        selected_vecs.append(candidate_vecs[best_idx])
        remaining.remove(best_idx)

    return [candidates[idx] for idx in selected_indices]
