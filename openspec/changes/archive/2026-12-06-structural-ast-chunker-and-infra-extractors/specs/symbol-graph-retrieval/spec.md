# Spec Delta

## ADDED Requirements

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
