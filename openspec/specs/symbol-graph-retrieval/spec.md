# symbol-graph-retrieval Specification

## Purpose

Maintains precomputed exact-match symbol centrality scores, multi-tier qualified and partial symbol definition lookup, and unscoped call-hierarchy callee resolution with resilient concurrent SQLite access across indexed repositories.

## Requirements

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

### Requirement: Enclosing scope tracking for non-Python call edges

When extracting symbols and call edges from non-Python brace-delimited source files (`typescript`, `javascript`, `go`, `rust`, `java`, `csharp`), the symbol extractor SHALL strip string literals and line/block comments before brace-depth counting and call matching, track an enclosing class/struct/impl and function/method scope stack, recognize class/receiver/impl methods with `parent_symbol` populated, skip declaration-line self-calls, and attribute every `CallEdge.source_symbol` (including API client calls enclosed within a function/method) to the true innermost enclosing function or method name, falling back to `line_<N>` only for calls at top-level file scope.

#### Scenario: TypeScript, Go, Rust, Java, and C# methods record parent_symbol and enclosing caller

- **WHEN** a TypeScript class method, Go receiver method `func (s *Service) Verify()`, Rust `impl Service` method, or Java/C# class method invokes helper functions or API clients inside its body
- **THEN** the extracted method symbol sets `kind = "method"` and `parent_symbol` to its enclosing type, every outgoing `CallEdge` inside that method sets `source_symbol` to the method name rather than `line_<N>`, and no self-call edge is emitted for the declaration signature itself

#### Scenario: Comments, string literals, and top-level calls are handled accurately

- **WHEN** a brace-language file contains `{ }`, `fakeCall()` inside comments or string literals (or Rust `'a` lifetimes), alongside a genuine top-level call outside any function
- **THEN** commented/stringified braces and calls are ignored, Rust lifetimes do not corrupt string parsing, and only the genuine top-level call uses `source_symbol = "line_<N>"`

### Requirement: Declarative infrastructure and schema symbol extraction

The symbol extractor SHALL extract structured symbols and dependency edges from YAML (`yaml`), SQL (`sql`), Rego (`rego`), and Terraform/HCL (`hcl`) files: YAML manifests SHALL emit symbols for Kubernetes/Crossplane/ArgoCD `kind:metadata.name` resources and GitHub Actions `jobs:` entries alongside dependency edges for `compositionRef`, `compositeTypeRef`, `configMapRef`, and `secretRef`; SQL files SHALL emit symbols for `CREATE [OR REPLACE] (TABLE|VIEW|FUNCTION|PROCEDURE|INDEX|TYPE)` and `ALTER TABLE` targets alongside `SQL_FK` edges for `REFERENCES <table>` foreign keys; Rego files SHALL emit `rego_package` and `rego_rule` symbols alongside rule-to-rule call edges; and HCL/Terraform files SHALL emit `tf_resource`, `tf_data`, `tf_module`, `tf_variable`, and `tf_output` symbols (and block reference edges) without emitting spurious regex code-call edges from configuration or documentation files.

#### Scenario: Kubernetes, Crossplane, and GitHub Actions YAML emit resource symbols and reference edges

- **WHEN** a YAML file defines a Crossplane `Composition` with `compositeTypeRef`, a `Deployment` referencing `configMapRef` and `secretRef`, or a GitHub Actions workflow with named `jobs:`
- **THEN** the extractor emits `kind:metadata.name` and job symbols plus `CallEdge` records linking the manifest symbol to the referenced `compositionRef`, `compositeTypeRef`, `configMapRef`, and `secretRef` targets

#### Scenario: SQL DDL emits schema symbols and SQL_FK edges

- **WHEN** a `.sql` migration defines `CREATE TABLE orders (... user_id INT REFERENCES users(id))`, `CREATE OR REPLACE VIEW`, `CREATE FUNCTION`, `CREATE INDEX`, and `ALTER TABLE` statements
- **THEN** the extractor emits symbols for each DDL object and `CallEdge` entries with `edge_type = "SQL_FK"` from `orders` to `users`

#### Scenario: Rego policies and Terraform blocks emit typed symbols without false noise

- **WHEN** a `.rego` policy defines `package authz.rbac` and rules calling helper rules, and a `.tf` file defines `resource`, `data`, `module`, `variable`, and `output` blocks
- **THEN** Rego extraction emits `rego_package` (`authz.rbac`), `rego_rule` symbols with `parent_symbol = "authz.rbac"`, and rule call edges, while HCL extraction emits `tf_resource`, `tf_data`, `tf_module`, `tf_variable`, and `tf_output` symbols

### Requirement: Cross-repo polyglot contract graph and impact tracing

The symbol extractor and graph store SHALL extract and link polyglot cross-repository contracts beyond naive flat route string matching:
- **Normalized Route Templates**: HTTP endpoint and client-call paths SHALL be normalized canonically (`normalize_route_template`) by stripping query strings, collapsing duplicate/trailing slashes, and normalizing path parameter placeholders (`:param`, `{param}`, `<param>`, `<type:param>`, `${expr}`) to `/{param}` while preserving static route segments.
- **Framework Router Prefix Composition**: Python FastAPI `APIRouter(prefix=...)` and TypeScript/JavaScript NestJS `@Controller(...)` with `@Get`/`@Post`/`@Put`/`@Delete`/`@Patch` decorators SHALL compose controller/router base prefixes with route method decorators into canonical `api_endpoint` symbols.
- **OpenAPI Specifications**: YAML and JSON OpenAPI documents declaring `paths:` and HTTP operations SHALL emit `api_endpoint` symbols with normalized route templates.
- **Async Event & Queue Contracts**: Event publisher and subscriber patterns (including Kafka, RabbitMQ, Redis Pub/Sub, SQS/SNS, EventEmitter, Celery, and BullMQ topic/channel publish/subscribe calls) SHALL emit `event_contract` symbols alongside `PUBLISHES_EVENT` and `CONSUMES_EVENT` edges linking enclosing functions/methods to canonical event/topic names.
- **Environment Configuration Wiring**: Infrastructure manifests (Kubernetes/Helm/Docker Compose `env:`/`envFrom:`/`environment:`) SHALL emit `env_config` symbols, and application code reading environment variables (`os.environ`, `os.getenv`, `process.env`, `os.Getenv`, `std::env::var`) SHALL emit `READS_ENV` edges targeting those variable names.
- **Database Schema & Query Lineage**: SQL queries and repository/ORM table accesses (`SELECT ... FROM`, `INSERT INTO`, `UPDATE`, `DELETE FROM`, ORM table annotations) SHALL emit `QUERIES_TABLE` edges targeting table symbols.

`GraphStore.get_cross_repo_api_links()` SHALL resolve cross-repository links across normalized HTTP route templates, OpenAPI endpoints, shared async event topics (`PUBLISHES_EVENT` -> `CONSUMES_EVENT`), environment wiring (`READS_ENV` -> `env_config`), and database table lineage (`QUERIES_TABLE` -> `sql_table`), preserving all 8 legacy return dictionary keys (`client_repo`, `client_file`, `client_symbol`, `api_route`, `client_line`, `server_repo`, `server_file`, `server_line`) on every entry alongside additive `contract_type` and `confidence` metadata.

The system SHALL provide `trace_cross_repo_impact(symbol_or_endpoint, depth=2)` (with traversal `depth` clamped to `[1, 4]` and exposed over `GET /api/v1/graph/impact`) performing cycle-safe breadth-first traversal across `CALLS`, `CROSS_REPO_API`, `PUBLISHES_EVENT`, `CONSUMES_EVENT`, `READS_ENV`, `QUERIES_TABLE`, `SQL_FK`, `YAML_REF`, and `TF_REF` edges and normalized contract links to return affected repositories, files, symbols, and hop edges.

#### Scenario: FastAPI router prefix and NestJS controller routes match normalized client calls

- **WHEN** a FastAPI module defines `router = APIRouter(prefix="/api/v1/orders")` with `@router.get("/{order_id}")` (or a NestJS controller `@Controller('api/v1/orders')` with `@Get(':id')`), and another repository calls `apiClient.get(\`/api/v1/orders/${orderId}?expand=items\`)`
- **THEN** both sides normalize to `GET /api/v1/orders/{param}` / `/api/v1/orders/{param}` and `get_cross_repo_api_links()` links the client repository and symbol to the server repository and handler while preserving all 8 legacy keys

#### Scenario: OpenAPI paths and async event contracts link across repositories

- **WHEN** an OpenAPI spec declares `paths: /v2/invoices/{invoiceId}: post:`, a producer service publishes `"invoice.created"`, and a worker service consumes `"invoice.created"`
- **THEN** `SymbolExtractor` emits the `api_endpoint` and `event_contract` symbols plus `PUBLISHES_EVENT`/`CONSUMES_EVENT` edges, and `get_cross_repo_api_links()` reports both HTTP/OpenAPI and async event cross-repo contract links with `contract_type` metadata

#### Scenario: Environment configuration wiring and database table lineage link across repos

- **WHEN** an infrastructure YAML manifest declares environment variable `BILLING_QUEUE_URL`, an application service reads `os.environ["BILLING_QUEUE_URL"]`, a SQL migration defines `CREATE TABLE invoices (...)`, and a repository service queries `SELECT * FROM invoices`
- **THEN** `READS_ENV` and `QUERIES_TABLE` edges connect across repositories and appear in cross-repo contract and impact queries

#### Scenario: Impact tracing traverses bounded multi-hop contracts without cycles

- **WHEN** `trace_cross_repo_impact` is invoked for a symbol or endpoint with `depth=2` or an out-of-range depth such as `0` or `9`
- **THEN** depth is clamped to `[1, 4]`, cyclic edges do not cause infinite traversal, and the result reports upstream/downstream/cross-repo impacted nodes and edges up to the clamped hop depth

### Requirement: Query-seeded Personalized PageRank repository map

The system SHALL provide deterministic, zero-LLM contextual chunk breadcrumbs and query-seeded Personalized PageRank (PPR) repository maps:
- During repository synchronization, each chunk's body embedding input SHALL include a deterministic contextual breadcrumb (`build_contextual_prefix`) containing repository ID, file path, enclosing class/module scope, top imports, and 1-hop file/graph neighbor symbols while preserving `CodeChunk` and `chunks_meta` schema compatibility and exact baseline behavior for direct `VectorStore` callers without contextual prefixes.
- `compute_ppr_repo_map` (exposed via `MultiRepoRAGService.get_repo_map` and `GET /api/v1/repo-map`) SHALL run Personalized PageRank over the persisted `symbols` and `call_edges` graph seeded by query-matching symbols and file paths (falling back to architectural degree priors when `query` is omitted or matches no seed), group top-ranked definitions by repository and file with signatures and relationship context, and bound the rendered `repo_map` text cleanly within a configurable `token_budget` without activating the embedding model runtime.

#### Scenario: Query-seeded PPR repo map prioritizes relevant symbols within token budget

- **WHEN** a repository map is requested with a query matching symbols or file paths in the indexed symbol graph and a `token_budget`
- **THEN** PPR propagates higher rank from the query-seeded nodes to connected callers, callees, and sibling definitions, formats a repository/file outline respecting `token_budget`, and executes without loading the embedding model

#### Scenario: Empty or unseeded repo map returns gracefully

- **WHEN** `get_repo_map` is invoked with no query, no matching query terms, or an empty symbol graph
- **THEN** the endpoint/service returns a valid structured response containing architectural priors (or an empty `repo_map` when no symbols are indexed) without raising errors or loading the embedding model

#### Scenario: Deterministic contextual breadcrumbs enrich body vectors without schema breakage

- **WHEN** a repository is synchronized through `MultiRepoRAGService`
- **THEN** indexed chunks carry deterministic `build_contextual_prefix` context into dense body embeddings during both initial indexing and `reembed_repo` while retaining existing `chunks_meta` columns and `CodeChunk` compatibility
