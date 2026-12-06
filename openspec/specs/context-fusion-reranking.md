# Specification: Context Fusion, RRF Reranking & Packaging

## Status: ACTIVE
## Domain: Context Engineering

> For detailed normative requirements and test scenarios, see [retrieval-quality/spec.md](retrieval-quality/spec.md).

---

## 1. Overview
The Context Fusion engine merges results from dual-vector dense search, field-weighted SQLite FTS5 BM25F lexical search, and graph expansion using Reciprocal Rank Fusion (RRF) with deterministic query-intent adaptation, calibrated tie-breaker boosts, path-class demotion, and optional Stage-3 local cross-encoder reranking (`oMLX`, `Ollama`, or optional CPU ONNX). It packages snippets into compact, token-budgeted context windows with exact file citations, line ranges, caller/callee metadata, and Git co-change context.

---

## 2. Requirements

### 2.1 Reciprocal Rank Fusion (RRF) & Adaptive Weighting
- Classify every query in `< 0.1 ms` into `TEST_LOOKUP`, `INFRA_SCHEMA`, `EXACT_IDENTIFIER`, `CONCEPTUAL`, or `DEFAULT` to adapt dense/sparse multipliers, signature vector weight, lexical path weight, and test/fixture penalty overrides.
- Compute score for chunk $d$:
  $$RRF(d) = \sum_{m \in M} \frac{w_m}{k + \text{rank}_m(d)}$$
  where $M = \{\text{dense}, \text{sparse}\}$, $k = 60$, baseline $w_{\text{dense}} = 1.0$, $w_{\text{sparse}} = 0.85$.
- Apply calibrated token-boundary symbol name boost: `+0.010` on exact stripped case-insensitive match, or `+0.008` on whole-word token match for compound (`_` or internal uppercase) or long (`len >= 6`) symbol names.
- Apply precomputed exact-match code graph centrality boost clamped to `[0.0, 0.006]`.
- Apply bounded Git recency tie-breaker (`<= 0.0005`) when persisted `file_activity` exists.
- Apply optional opt-in Stage-3 local cross-encoder reranking (`rerank=true` or `RERANKER_ENABLED`) over at most `30` fused candidates within `15s` via `oMLX`, `Ollama`, or optional CPU ONNX, falling back cleanly to Stage-2 RRF order on error or timeout.
- Apply a multiplicative path-class penalty after fusion/reranking (see `retrieval-quality/spec.md`): `test` `0.65`, `fixture` `0.5`, `noise` `0.4`, `source` `1.0` (`Example*` symbols in test files and `examples/` paths rank as `source`; `TEST_LOOKUP` queries override test/fixture penalties to `1.0`).
- Apply multiplicative hop decay for chunks from expanded repositories.

