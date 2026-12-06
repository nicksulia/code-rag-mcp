"""
Advanced Hybrid Search Retriever.
Combines Multi-Vector Dense Similarity, Field-Weighted BM25F Lexical Scores,
Code Graph Centrality, and 1-hop Caller/Callee neighborhoods via Reciprocal Rank Fusion (RRF).
"""

import logging
import math
import re
from typing import List, Dict, Tuple, Optional, Any, Set
from ..models.schema import CodeChunk, SearchResult
from ..indexer.vector_store import VectorStore
from ..indexer.lexical_store import BM25LexicalStore
from ..indexer.graph_store import GraphStore
from .path_classifier import ChunkClass, classify
from .query_intent import IntentProfile, classify_query_intent
from .reranker import (
    BaseReranker,
    DEFAULT_RERANKER_MAX_CANDIDATES,
    create_reranker,
    is_reranker_enabled_from_env,
)

logger = logging.getLogger("rag.retriever")


def _normalize_top_k(top_k: Any, default: int = 8) -> int:
    try:
        parsed = int(top_k) if top_k is not None else default
        return parsed if parsed > 0 else default
    except (ValueError, TypeError):
        return default


def _symbol_match_boost(query: str, symbol_name: str) -> float:
    q_lower = query.lower()
    sym_lower = symbol_name.lower()
    if q_lower.strip() == sym_lower:
        return 0.010
    q_words = set(re.findall(r"[a-z0-9_]+", q_lower))
    is_distinctive = (
        "_" in sym_lower
        or any(c.isupper() for c in symbol_name[1:])
        or len(sym_lower) >= 6
    )
    return 0.008 if (sym_lower in q_words and is_distinctive) else 0.0


def _extract_expanded_hops(exp_info: Any) -> int:
    if hasattr(exp_info, "hops"):
        return exp_info.hops
    return exp_info[1] if isinstance(exp_info, tuple) else 1


_DOC_INTENT_RE = re.compile(
    r"\b(?:docs?|documentation|readme|guides?|tutorial|changelog|adr|rfc|markdown|manual)\b",
    re.IGNORECASE,
)


def _compute_post_multiplier(
    chunk: CodeChunk,
    penalties: Dict[ChunkClass, float],
    hop_decay: float,
    expanded_repos: Optional[Dict[str, Any]],
) -> float:
    chunk_class = classify(chunk.file_path)
    penalty = penalties.get(chunk_class, 1.0)
    if chunk_class == ChunkClass.TEST and (chunk.symbol_name or "").startswith(
        "Example"
    ):
        penalty = 1.0

    mult = penalty
    if expanded_repos and chunk.repo_id in expanded_repos:
        hops = _extract_expanded_hops(expanded_repos[chunk.repo_id])
        mult *= hop_decay ** max(1, hops)
    return mult


def _resolve_reranker_cap(reranker: BaseReranker) -> int:
    try:
        raw_cap = int(
            getattr(reranker, "max_candidates", DEFAULT_RERANKER_MAX_CANDIDATES)
        )
    except (TypeError, ValueError):
        raw_cap = DEFAULT_RERANKER_MAX_CANDIDATES
    return max(1, min(DEFAULT_RERANKER_MAX_CANDIDATES, raw_cap))


def _parse_reranked_item(
    item: Any,
    chunk_map: Dict[str, CodeChunk],
    seen: Set[str],
    post_mult: Dict[str, float],
) -> Optional[Tuple[str, float]]:
    if not isinstance(item, (list, tuple)) or len(item) != 2:
        return None
    chunk_obj, raw_score = item
    cid = getattr(chunk_obj, "chunk_id", None)
    if cid not in chunk_map or cid in seen:
        return None
    try:
        score_val = float(raw_score)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(score_val):
        return None
    return cid, score_val * post_mult[cid]


def _collect_reranked_scores(
    reranked_pairs: Any,
    chunk_map: Dict[str, CodeChunk],
    post_mult: Dict[str, float],
) -> Tuple[List[Tuple[str, float]], Set[str]]:
    scored: List[Tuple[str, float]] = []
    seen: Set[str] = set()
    if not isinstance(reranked_pairs, (list, tuple)):
        return scored, seen
    for item in reranked_pairs:
        parsed = _parse_reranked_item(item, chunk_map, seen, post_mult)
        if parsed is not None:
            seen.add(parsed[0])
            scored.append(parsed)
    return scored, seen


def _backfill_prelim_order(
    reranked_scored: List[Tuple[str, float]],
    seen_reranked: Set[str],
    prelim_ordered: List[Tuple[str, float]],
    top_k_int: int,
) -> List[Tuple[str, float]]:
    if top_k_int <= len(reranked_scored):
        return reranked_scored[:top_k_int]
    for cid, p_score in prelim_ordered:
        if cid in seen_reranked:
            continue
        reranked_scored.append((cid, p_score))
        seen_reranked.add(cid)
        if len(reranked_scored) >= top_k_int:
            break
    return reranked_scored[:top_k_int]


def _extract_relation_provenance(
    repo_id: str, expanded_repos: Optional[Dict[str, Any]]
) -> Tuple[str, Optional[str], Optional[int]]:
    if not expanded_repos or repo_id not in expanded_repos:
        return "primary", None, None
    exp_info = expanded_repos[repo_id]
    if hasattr(exp_info, "direction"):
        raw_dir = exp_info.direction
        rel_dir = raw_dir.value if hasattr(raw_dir, "value") else str(raw_dir)
        return "expanded", rel_dir, exp_info.hops
    if isinstance(exp_info, tuple):
        raw_dir = exp_info[0]
        rel_dir = raw_dir.value if hasattr(raw_dir, "value") else str(raw_dir)
        return "expanded", rel_dir, exp_info[1]
    return "expanded", None, None


class HybridRetriever:
    def __init__(
        self,
        vector_store: VectorStore,
        lexical_store: BM25LexicalStore,
        graph_store: GraphStore,
        rrf_k: int = 60,
        dense_weight: float = 1.0,
        sparse_weight: float = 0.85,
        hop_decay: float = 0.85,
        test_penalty: float = 0.65,
        fixture_penalty: float = 0.5,
        noise_penalty: float = 0.4,
        doc_penalty: float = 0.75,
        reranker: Optional[BaseReranker] = None,
        reranker_enabled: Optional[bool] = None,
        reranker_provider: Optional[str] = None,
        embedding_provider: Optional[str] = None,
        omlx_host: Optional[str] = None,
        omlx_api_key: Optional[str] = None,
    ):
        self.vector_store = vector_store
        self.lexical_store = lexical_store
        self.graph_store = graph_store
        self.rrf_k = rrf_k
        self.dense_weight = dense_weight
        self.sparse_weight = sparse_weight
        self.hop_decay = hop_decay
        self.test_penalty = test_penalty
        self.fixture_penalty = fixture_penalty
        self.noise_penalty = noise_penalty
        self.doc_penalty = doc_penalty
        self.reranker = reranker
        self.reranker_enabled = reranker_enabled
        self.reranker_provider = reranker_provider
        self.embedding_provider = embedding_provider
        self.omlx_host = omlx_host
        self.omlx_api_key = omlx_api_key

    def _should_rerank(self, rerank: Optional[bool]) -> bool:
        if rerank is not None:
            return bool(rerank)
        if self.reranker_enabled is not None:
            return bool(self.reranker_enabled)
        return is_reranker_enabled_from_env()

    def _get_reranker(self) -> BaseReranker:
        if self.reranker is None:
            self.reranker = create_reranker(
                provider=self.reranker_provider,
                embedding_provider=self.embedding_provider,
                omlx_host=self.omlx_host,
                omlx_api_key=self.omlx_api_key,
            )
        return self.reranker

    def _safe_recency_bonus(
        self,
        repo_id: str,
        file_path: str,
        cache: Dict[Tuple[str, str], float],
    ) -> float:
        key = (repo_id, file_path)
        if key in cache:
            return cache[key]
        bonus = 0.0
        get_recency = getattr(self.graph_store, "get_file_recency", None)
        if callable(get_recency):
            try:
                rec = get_recency(repo_id, file_path)
            except Exception:
                rec = None
            if isinstance(rec, dict):
                score_val = rec.get("recency_score")
                if (
                    isinstance(score_val, (int, float))
                    and not isinstance(score_val, bool)
                    and math.isfinite(float(score_val))
                ):
                    bonus = min(0.0005, max(0.0, float(score_val) * 0.0005))
        cache[key] = bonus
        return bonus

    def _safe_co_changed_files(
        self,
        repo_id: str,
        file_path: str,
        cache: Dict[Tuple[str, str], List[Dict[str, Any]]],
    ) -> List[Dict[str, Any]]:
        key = (repo_id, file_path)
        if key in cache:
            return cache[key]
        co_files: List[Dict[str, Any]] = []
        get_co = getattr(self.graph_store, "get_co_changed_files", None)
        if callable(get_co):
            try:
                raw = get_co(repo_id, file_path, limit=5)
            except Exception:
                raw = None
            if isinstance(raw, list):
                co_files = [item for item in raw if isinstance(item, dict)][:5]
        cache[key] = co_files
        return co_files

    def _fetch_candidates(
        self,
        query: str,
        repo_ids: Optional[List[str]],
        candidate_limit: int,
        profile: IntentProfile,
    ) -> Tuple[
        Dict[str, CodeChunk],
        Dict[str, int],
        Dict[str, int],
        Dict[str, List[str]],
    ]:
        dense_results = self.vector_store.search_vector(
            query,
            repo_ids=repo_ids,
            limit=candidate_limit,
            sig_weight=profile.sig_weight,
        )
        logger.debug(f"Dense vector retrieval returned {len(dense_results)} candidates")

        if profile.path_weight != 3.0:
            sparse_results = self.lexical_store.search_bm25(
                query,
                repo_ids=repo_ids,
                limit=candidate_limit,
                field_weights={"path": profile.path_weight},
            )
        else:
            sparse_results = self.lexical_store.search_bm25(
                query, repo_ids=repo_ids, limit=candidate_limit
            )
        logger.debug(
            f"BM25F lexical retrieval returned {len(sparse_results)} candidates"
        )

        chunk_map: Dict[str, CodeChunk] = {}
        dense_rank_map: Dict[str, int] = {}
        sparse_rank_map: Dict[str, int] = {}
        matched_terms_map: Dict[str, List[str]] = {}

        for rank, (chunk, _score) in enumerate(dense_results, start=1):
            chunk_map[chunk.chunk_id] = chunk
            dense_rank_map[chunk.chunk_id] = rank

        for rank, (chunk_id, _bm_score, terms) in enumerate(sparse_results, start=1):
            sparse_rank_map[chunk_id] = rank
            matched_terms_map[chunk_id] = terms
            if chunk_id not in chunk_map:
                chunk_obj = self.vector_store.get_chunk(chunk_id)
                if chunk_obj:
                    chunk_map[chunk_id] = chunk_obj

        return chunk_map, dense_rank_map, sparse_rank_map, matched_terms_map

    def _score_candidates(
        self,
        query: str,
        chunk_map: Dict[str, CodeChunk],
        dense_rank_map: Dict[str, int],
        sparse_rank_map: Dict[str, int],
        profile: IntentProfile,
        expanded_repos: Optional[Dict[str, Any]],
    ) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, float]]:
        eff_dense = self.dense_weight * profile.dense_weight_mult
        eff_sparse = self.sparse_weight * profile.sparse_weight_mult
        eff_test_penalty = (
            profile.override_test_penalty
            if profile.override_test_penalty is not None
            else self.test_penalty
        )
        eff_fixture_penalty = (
            profile.override_fixture_penalty
            if profile.override_fixture_penalty is not None
            else self.fixture_penalty
        )
        eff_doc_penalty = 1.0 if _DOC_INTENT_RE.search(query) else self.doc_penalty
        penalties = {
            ChunkClass.TEST: eff_test_penalty,
            ChunkClass.FIXTURE: eff_fixture_penalty,
            ChunkClass.NOISE: self.noise_penalty,
            ChunkClass.DOC: eff_doc_penalty,
        }

        base_scores: Dict[str, float] = {}
        post_mult: Dict[str, float] = {}
        prelim_scores: Dict[str, float] = {}
        recency_cache: Dict[Tuple[str, str], float] = {}

        for chunk_id, chunk in chunk_map.items():
            dense_r = dense_rank_map.get(chunk_id)
            sparse_r = sparse_rank_map.get(chunk_id)

            rrf = 0.0
            if dense_r is not None:
                rrf += eff_dense / (self.rrf_k + dense_r)
            if sparse_r is not None:
                rrf += eff_sparse / (self.rrf_k + sparse_r)

            if chunk.symbol_name:
                rrf += _symbol_match_boost(query, chunk.symbol_name)
                centrality = self.graph_store.get_symbol_centrality(
                    chunk.symbol_name, owning_repo=chunk.repo_id
                )
                rrf += min(0.006, max(0.0, centrality))

            rrf += self._safe_recency_bonus(
                chunk.repo_id, chunk.file_path, recency_cache
            )
            base_scores[chunk_id] = rrf

            mult = _compute_post_multiplier(
                chunk,
                penalties,
                self.hop_decay,
                expanded_repos,
            )
            post_mult[chunk_id] = mult
            prelim_scores[chunk_id] = rrf * mult

        return base_scores, post_mult, prelim_scores

    def _apply_stage3_rerank(
        self,
        query: str,
        prelim_ordered: List[Tuple[str, float]],
        chunk_map: Dict[str, CodeChunk],
        base_scores: Dict[str, float],
        post_mult: Dict[str, float],
        prelim_scores: Dict[str, float],
        top_k_int: int,
    ) -> List[Tuple[str, float]]:
        reranker = self._get_reranker()
        cap = _resolve_reranker_cap(reranker)
        selected_ids = [cid for cid, _ in prelim_ordered[:cap]]
        rerank_input = [(chunk_map[cid], base_scores[cid]) for cid in selected_ids]

        try:
            reranked_pairs: Any = reranker.rerank(
                query, rerank_input, top_k=len(rerank_input)
            )
        except Exception as exc:
            logger.warning(
                "Stage-3 reranker raised %s; falling back to Stage-2 RRF order.",
                type(exc).__name__,
            )
            reranked_pairs = rerank_input

        reranked_scored, seen_reranked = _collect_reranked_scores(
            reranked_pairs, chunk_map, post_mult
        )
        if not reranked_scored:
            reranked_scored = [(cid, prelim_scores[cid]) for cid in selected_ids]
            seen_reranked = set(selected_ids)
        else:
            reranked_scored.sort(key=lambda x: x[1], reverse=True)

        return _backfill_prelim_order(
            reranked_scored, seen_reranked, prelim_ordered, top_k_int
        )

    def _enrich_results(
        self,
        sorted_chunks: List[Tuple[str, float]],
        chunk_map: Dict[str, CodeChunk],
        dense_rank_map: Dict[str, int],
        sparse_rank_map: Dict[str, int],
        matched_terms_map: Dict[str, List[str]],
        expanded_repos: Optional[Dict[str, Any]],
    ) -> List[SearchResult]:
        results: List[SearchResult] = []
        co_change_cache: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for chunk_id, score in sorted_chunks:
            chunk = chunk_map[chunk_id]
            callers: List[Dict[str, Any]] = []
            callees: List[Dict[str, Any]] = []
            if chunk.symbol_name:
                callers = self.graph_store.get_callers(chunk.symbol_name, repo_id=None)[
                    :3
                ]
                callees = self.graph_store.get_callees(
                    chunk.symbol_name, repo_id=chunk.repo_id
                )[:3]

            co_changed = self._safe_co_changed_files(
                chunk.repo_id, chunk.file_path, co_change_cache
            )
            repo_relation, relation_dir, relation_hops = _extract_relation_provenance(
                chunk.repo_id, expanded_repos
            )
            results.append(
                SearchResult(
                    chunk=chunk,
                    score=round(score, 6),
                    dense_rank=dense_rank_map.get(chunk_id),
                    sparse_rank=sparse_rank_map.get(chunk_id),
                    matched_terms=matched_terms_map.get(chunk_id, []),
                    related_callers=callers,
                    related_callees=callees,
                    repo_relation=repo_relation,
                    relation_direction=relation_dir,
                    relation_hops=relation_hops,
                    co_changed_files=co_changed,
                )
            )
        return results

    def search(
        self,
        query: str,
        repo_ids: Optional[List[str]] = None,
        expanded_repos: Optional[Dict[str, Any]] = None,
        top_k: int = 8,
        rerank: Optional[bool] = None,
    ) -> List[SearchResult]:
        if not query or not query.strip():
            return []

        top_k_int = _normalize_top_k(top_k)
        profile = classify_query_intent(query)
        logger.debug(
            f"Executing hybrid search: query='{query}', intent={profile.intent.value}, "
            f"repo_filter={repo_ids}, expanded={expanded_repos}, top_k={top_k_int}"
        )

        candidate_limit = max(60, top_k_int * 8)
        chunk_map, dense_rank_map, sparse_rank_map, matched_terms_map = (
            self._fetch_candidates(query, repo_ids, candidate_limit, profile)
        )
        base_scores, post_mult, prelim_scores = self._score_candidates(
            query, chunk_map, dense_rank_map, sparse_rank_map, profile, expanded_repos
        )

        prelim_ordered = sorted(prelim_scores.items(), key=lambda x: x[1], reverse=True)
        if self._should_rerank(rerank) and prelim_ordered:
            sorted_chunks = self._apply_stage3_rerank(
                query,
                prelim_ordered,
                chunk_map,
                base_scores,
                post_mult,
                prelim_scores,
                top_k_int,
            )
        else:
            sorted_chunks = prelim_ordered[:top_k_int]

        return self._enrich_results(
            sorted_chunks,
            chunk_map,
            dense_rank_map,
            sparse_rank_map,
            matched_terms_map,
            expanded_repos,
        )
