# Spec Delta

## Purpose

Maintains precomputed exact-match symbol centrality scores, multi-tier qualified and partial symbol definition lookup, and unscoped call-hierarchy callee resolution with resilient concurrent SQLite access across indexed repositories.

## ADDED Requirements

### Requirement: Precomputed symbol centrality

The symbol graph store SHALL maintain a persisted `centrality_score` column on symbol records (migrated idempotently for existing databases) and recompute scores on repository synchronization whenever symbols or call edges are added, modified, or deleted. Centrality computation SHALL match call targets exclusively by exact symbol name or qualified `parent_symbol.name` (without unanchored `LIKE` substring scans), evaluate `min(0.006, ln(1 + total_calls) * 0.0015 * cross_mult)` where `cross_mult` is `1.6` if callers exist from at least one external repository and `1.0` otherwise, and serve persisted scores during search with an exact-match call-edge fallback when edges exist without symbol definition rows.

#### Scenario: Precomputed centrality reflects cross-repo exact callers

- **WHEN** a symbol `authenticate_user` in `auth-service` is called by external repositories via exact `target_symbol` edges and centrality is recomputed
- **THEN** its persisted `centrality_score` equals `min(0.006, ln(1 + total_calls) * 0.0015 * 1.6)` and is returned by centrality lookups

#### Scenario: Short symbol names do not inherit unrelated substring call counts

- **WHEN** edges exist targeting `get_user_profile` while a symbol named `get` has no exact callers
- **THEN** centrality for `get` evaluates to `0.0`

#### Scenario: Edge-only targets resolve via exact-match fallback

- **WHEN** call edges exist for a target symbol without a corresponding symbol definition row
- **THEN** centrality lookup falls back to an exact-match indexed query on `call_edges.target_symbol` and returns the calibrated score

#### Scenario: Synchronization updates centrality after symbol or edge changes

- **WHEN** repository synchronization adds, modifies, or deletes files affecting graph symbols or edges
- **THEN** symbol centrality scores are recomputed at the end of synchronization

### Requirement: Qualified and partial symbol lookup

Symbol definition lookup SHALL resolve symbol names using a three-tier strategy, scoped by `repo_id` when provided: first exact `name` match; second qualified `Parent.member` match against `parent_symbol` and `name`; and third case-insensitive partial match bounded to at most 25 symbol records.

#### Scenario: Qualified ClassName.method query resolves method definition

- **WHEN** symbol lookup is called with `AuthService.verify_token`
- **THEN** the lookup resolves the method symbol where `parent_symbol = 'AuthService'` and `name = 'verify_token'`

#### Scenario: Partial case-insensitive query returns bounded definitions

- **WHEN** symbol lookup is called with a partial or mixed-case name such as `verify_tok` or `AUTHSERVICE` that has no exact or qualified match
- **THEN** the lookup returns matching symbols via case-insensitive partial matching capped at 25 results

#### Scenario: Exact match takes precedence over partial matches

- **WHEN** a symbol named `login` exists alongside `login_handler` and lookup queries `login`
- **THEN** only exact matches for `login` are returned without mixing in partial matches

### Requirement: Unscoped call hierarchy callee resolution

When call-hierarchy or symbol-info lookup is invoked without `repo_id`, the system SHALL resolve outgoing callees using the resolved symbol definitions' `(name, repo_id)` pairs (deduplicated across definitions) or fall back to unscoped edge matching by symbol name when no definition rows exist, rather than returning an empty callee list.

#### Scenario: Unscoped symbol info returns deduplicated callees from resolved definitions

- **WHEN** `get_symbol_info` is called without `repo_id` for a symbol whose definition calls downstream functions
- **THEN** `callees` includes deduplicated outgoing call edges from each resolved `(name, repo_id)` definition

#### Scenario: Unscoped callee lookup falls back when no definition rows exist

- **WHEN** `get_symbol_info` is called without `repo_id` for a source symbol present only in `call_edges`
- **THEN** outgoing callees are queried across repositories using the optional `repo_id = None` path
