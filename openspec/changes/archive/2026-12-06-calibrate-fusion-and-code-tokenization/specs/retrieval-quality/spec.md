# Spec Delta

## MODIFIED Requirements

### Requirement: Tiered demotion during hybrid fusion

During Reciprocal Rank Fusion, the system SHALL fetch a deep per-arm candidate pool before applying class penalties and final ranking, and SHALL multiply each chunk's fused score by a class penalty before final ranking. The penalties SHALL satisfy `noise < fixture < test < source` with `source` equal to 1.0, and SHALL be configurable without code changes to the ranking pipeline structure. Demotion SHALL be a soft score adjustment, never a hard filter: non-source chunks remain eligible for results.

#### Scenario: Source outranks an equally matched test

- **WHEN** a source chunk and a test chunk receive equal dense and sparse ranks for a query
- **THEN** the source chunk ranks above the test chunk in the final results

#### Scenario: A highly relevant test can still surface

- **WHEN** a test chunk strongly outranks all source chunks in both retrieval arms for a query
- **THEN** the test chunk MAY appear in the final results

#### Scenario: Penalty applies to the whole fused score

- **WHEN** a test chunk receives symbol-match and graph-centrality boosts
- **THEN** the class penalty multiplies the score after those boosts, dampening them as well

## ADDED Requirements

### Requirement: Calibrated graph centrality and token-boundary symbol boost

During Reciprocal Rank Fusion, the system SHALL compute symbol-name boosts using exact or token-boundary matching rather than unanchored bidirectional substring checks: exact stripped case-insensitive equality between query and symbol name SHALL add `0.010`, and whole-word token matches within a multi-word query SHALL add `0.008` only when the symbol name is compound (contains `_` or internal uppercase characters) or has at least 6 characters. Graph centrality added during fusion SHALL be clamped to `[0.0, 0.006]` so boosts act as tie-breakers calibrated against RRF base scores rather than overpowering rank order, and final result slicing SHALL use the validated positive integer `top_k` value.

#### Scenario: Short generic symbol does not receive false boost in multi-word query

- **WHEN** a multi-word query contains common words such as `get` or `id` alongside domain terms
- **THEN** a chunk whose symbol name is `get` or `id` receives no symbol-name boost

#### Scenario: Compound or long symbol receives token-boundary boost

- **WHEN** a multi-word query contains the whole token `create_catalog`, `CreateCatalog`, or `authenticate`
- **THEN** a chunk with that matching `symbol_name` receives the `+0.008` token-boundary boost, while queries such as `create catalog` (split into separate words) do not falsely boost `create_catalog` or `CreateCatalog`

#### Scenario: Exact single-symbol query receives full calibrated symbol boost

- **WHEN** the stripped query matches a chunk's `symbol_name` case-insensitively in full
- **THEN** that chunk receives the `+0.010` exact symbol boost

#### Scenario: Graph centrality boost is capped within RRF tie-breaker range

- **WHEN** a chunk's symbol reports centrality above `0.006` (including mocked or legacy values)
- **THEN** the fusion loop clamps the applied centrality boost to `[0.0, 0.006]`

#### Scenario: Final results honor validated top_k limit

- **WHEN** search is invoked with a valid integer, string integer, or non-positive `top_k`
- **THEN** final results are truncated using the normalized positive integer limit rather than the raw caller argument

### Requirement: Deep candidate pool before class demotion

Each retrieval arm (dense vector similarity and sparse BM25F lexical search) SHALL fetch a candidate pool of at least `max(60, top_k * 8)` chunks prior to Reciprocal Rank Fusion and path-class demotion so non-source saturation in top raw ranks does not prevent relevant source chunks from entering the penalized ranking pool.

#### Scenario: Relevant source chunk beyond rank 24 surfaces above demoted tests

- **WHEN** top raw arm results up to rank 25 are dominated by test chunks and a relevant source chunk appears deeper within the `max(60, top_k * 8)` pool
- **THEN** the source chunk is included in RRF fusion and can outrank demoted test chunks in the top-`k` results

#### Scenario: Requested top_k scales candidate pool proportionally

- **WHEN** search is requested with `top_k = 12`
- **THEN** each retrieval arm is queried with a candidate limit of `96` (`max(60, 12 * 8)`)
