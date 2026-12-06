# Spec Delta

## MODIFIED Requirements

### Requirement: Tiered demotion during hybrid fusion

During Reciprocal Rank Fusion, the system SHALL fetch a deep per-arm candidate pool before applying class penalties and final ranking, and SHALL multiply each chunk's fused score by a class penalty before final ranking. The penalties SHALL satisfy `noise < fixture < test < source` with `source` equal to 1.0, and SHALL be configurable without code changes to the ranking pipeline structure. Demotion SHALL be a soft score adjustment, never a hard filter: non-source chunks remain eligible for results. When query-intent classification identifies an explicit test-lookup query, the system SHALL override effective test and fixture penalties to 1.0 so relevant test and fixture chunks compete without demotion.

#### Scenario: Source outranks an equally matched test

- **WHEN** a source chunk and a test chunk receive equal dense and sparse ranks for a query
- **THEN** the source chunk ranks above the test chunk in the final results

#### Scenario: A highly relevant test can still surface

- **WHEN** a test chunk strongly outranks all source chunks in both retrieval arms for a query
- **THEN** the test chunk MAY appear in the final results

#### Scenario: Penalty applies to the whole fused score

- **WHEN** a test chunk receives symbol-match and graph-centrality boosts
- **THEN** the class penalty multiplies the score after those boosts, dampening them as well

#### Scenario: Explicit test-lookup query removes test and fixture demotion

- **WHEN** a query classifies as an explicit test-lookup intent (such as `tests for create catalog` or `auth fixture`)
- **THEN** effective test and fixture penalties are overridden to `1.0` so equally ranked test and fixture chunks are not demoted relative to source chunks

## ADDED Requirements

### Requirement: Query-intent classification and adaptive fusion weighting

The retriever SHALL classify every non-empty search query in under `0.1 ms` using deterministic regex heuristics into one of five `QueryIntent` categories — `TEST_LOOKUP`, `INFRA_SCHEMA`, `EXACT_IDENTIFIER`, `CONCEPTUAL`, or `DEFAULT` (evaluated in that precedence order) — returning an `IntentProfile` containing `intent`, `dense_weight_mult`, `sparse_weight_mult`, `sig_weight`, `path_weight`, `override_test_penalty`, `override_fixture_penalty`, and `suggested_expand`.

`HybridRetriever.search()` SHALL compute `eff_dense = dense_weight * profile.dense_weight_mult`, `eff_sparse = sparse_weight * profile.sparse_weight_mult`, `eff_test_penalty`, and `eff_fixture_penalty` for RRF scoring, pass `sig_weight=profile.sig_weight` to `vector_store.search_vector`, and pass `field_weights={"path": profile.path_weight}` to `lexical_store.search_bm25` only when `profile.path_weight != 3.0`. Plain short code queries such as `create catalog` SHALL classify as `DEFAULT` with `dense_weight_mult=1.0`, `sparse_weight_mult=1.0`, `sig_weight=0.6`, `path_weight=3.0`, and no penalty overrides.

#### Scenario: Exact identifier query boosts sparse lexical weight and signature vector weighting

- **WHEN** a query contains a camelCase, PascalCase, snake_case, scoped (`::`), or dotted member identifier such as `getUserProfile` or `authenticate_user`
- **THEN** `classify_query_intent` returns `EXACT_IDENTIFIER` with `sparse_weight_mult > 1.0`, `dense_weight_mult < 1.0`, and `sig_weight > 0.6`

#### Scenario: Conceptual query boosts dense semantic weight and body/docstring weighting

- **WHEN** a query expresses a conceptual or architectural question (such as `how does authentication work` or `explain the retry architecture`)
- **THEN** `classify_query_intent` returns `CONCEPTUAL` with `dense_weight_mult > 1.0`, `sparse_weight_mult < 1.0`, and `sig_weight < 0.6`

#### Scenario: Infrastructure or schema query boosts lexical path weighting

- **WHEN** a query targets configuration, infrastructure, migration, or schema files (such as `kubernetes deployment yaml` or `sql schema migration`)
- **THEN** `classify_query_intent` returns `INFRA_SCHEMA` with `path_weight > 3.0` and `HybridRetriever.search()` passes `field_weights={"path": profile.path_weight}` to `search_bm25`

#### Scenario: Default query preserves baseline retrieval parameters

- **WHEN** a query is a plain multi-word or generic phrase such as `create catalog`
- **THEN** `classify_query_intent` returns `DEFAULT` (`sig_weight=0.6`, `path_weight=3.0`, `1.0` weight multipliers) and `HybridRetriever.search()` omits `field_weights` when calling `search_bm25`

#### Scenario: Test-lookup query clears test and fixture demotion and elevates test path weighting

- **WHEN** a query explicitly targets tests, specs, mocks, or fixtures (such as `pytest fixture for catalog`)
- **THEN** `classify_query_intent` returns `TEST_LOOKUP` with `override_test_penalty=1.0`, `override_fixture_penalty=1.0`, and `path_weight > 3.0`
