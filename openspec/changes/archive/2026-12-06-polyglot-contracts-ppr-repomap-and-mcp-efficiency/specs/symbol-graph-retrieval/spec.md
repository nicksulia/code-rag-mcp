# Spec Delta

## ADDED Requirements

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
