"""
Comprehensive unit and integration tests for structural AST/infra chunking
and scope-aware / declarative symbol & dependency extraction.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from src.models.schema import ChunkType
from src.parser.langchain_chunker import (
    LANGCHAIN_SEPARATORS,
    LangChainCodeChunker,
    SupportedLanguage,
)
from src.parser.symbol_extractor import (
    SymbolExtractor,
    normalize_route_template,
    split_route_method,
)
from src.service import MultiRepoRAGService


class TestLangChainStructuralChunker(unittest.TestCase):
    def setUp(self):
        self.chunker = LangChainCodeChunker()

    def test_defaults_language_detection_and_overrides(self):
        self.assertEqual(self.chunker.chunk_size, 2000)
        self.assertEqual(self.chunker.chunk_overlap, 200)

        custom = LangChainCodeChunker(chunk_size=500, chunk_overlap=80)
        self.assertEqual(custom.chunk_size, 500)
        self.assertEqual(custom.chunk_overlap, 80)

        self.assertEqual(self.chunker.detect_language("policies/authz.rego"), "rego")
        self.assertEqual(self.chunker.detect_language("infra/main.tf"), "hcl")
        self.assertEqual(self.chunker.detect_language("infra/prod.tfvars"), "hcl")
        self.assertEqual(self.chunker.detect_language("infra/terragrunt.hcl"), "hcl")

        self.assertEqual(LANGCHAIN_SEPARATORS[SupportedLanguage.YAML.value][0], "\n---\n")
        self.assertIn(SupportedLanguage.REGO.value, LANGCHAIN_SEPARATORS)
        self.assertIn(SupportedLanguage.HCL.value, LANGCHAIN_SEPARATORS)

        # ~1,200-char function stays intact under default chunk_size=2000, splits under 500
        body_lines = [f"    step_{i} = compute_value(payload, {i})" for i in range(30)]
        py_code = "def process_pipeline(payload: dict) -> dict:\n" + "\n".join(body_lines) + "\n    return payload\n"
        self.assertGreater(len(py_code), 1000)
        self.assertLess(len(py_code), 1900)

        default_chunks = self.chunker.chunk_file("repo", "src/pipeline.py", py_code)
        self.assertEqual(len(default_chunks), 1)
        self.assertEqual(default_chunks[0].symbol_name, "process_pipeline")

        small_chunks = custom.chunk_file("repo", "src/pipeline.py", py_code)
        self.assertGreater(len(small_chunks), 1)
        for ch in small_chunks:
            self.assertEqual(ch.symbol_name, "process_pipeline")
            self.assertEqual(ch.chunk_type, ChunkType.FUNCTION)

    def test_python_ast_decorators_comments_hierarchy_and_post_class_function(self):
        code = '''"""Auth service module."""

import os
from typing import Optional

# File section divider (separated by blank line)

# Handles user session verification
# and enforces RBAC claims.
@service_component("auth")
class PaymentProcessor:
    """Handles billing."""
    DEFAULT_CURRENCY = "USD"

    # Validates card checksum
    @audit_log
    def process_charge(self, amount: float) -> bool:
        """Executes payment."""
        return amount > 0

    class NestedHelper:
        def helper_step(self) -> int:
            return 1

# Calculates regional tax after class definition
@cached_tax
def calculate_tax(subtotal: float) -> float:
    return subtotal * 0.08
'''
        chunks = self.chunker.chunk_file("backend", "src/billing.py", code)

        # Unique (start_line, end_line) & deterministic chunk_id
        spans = [(c.start_line, c.end_line) for c in chunks]
        self.assertEqual(len(spans), len(set(spans)))
        ids = [c.chunk_id for c in chunks]
        self.assertEqual(len(ids), len(set(ids)))

        cls_chunk = next(
            c for c in chunks if c.symbol_name == "PaymentProcessor" and c.chunk_type == ChunkType.CLASS
        )
        self.assertIsNone(cls_chunk.parent_symbol)
        self.assertIn("# Handles user session verification", cls_chunk.raw_content)
        self.assertNotIn("File section divider", cls_chunk.raw_content)
        self.assertIn('@service_component("auth")', cls_chunk.raw_content)
        self.assertIn('DEFAULT_CURRENCY = "USD"', cls_chunk.raw_content)
        self.assertIn("def process_charge(self, amount: float) -> bool: ...", cls_chunk.raw_content)
        self.assertIn("// [Context] Repository: backend | File: src/billing.py", cls_chunk.enriched_content)

        method_chunk = next(c for c in chunks if c.symbol_name == "process_charge")
        self.assertEqual(method_chunk.chunk_type, ChunkType.METHOD)
        self.assertEqual(method_chunk.parent_symbol, "PaymentProcessor")
        self.assertIn("# Validates card checksum", method_chunk.raw_content)
        self.assertIn("@audit_log", method_chunk.raw_content)

        nested_cls = next(c for c in chunks if c.symbol_name == "NestedHelper")
        self.assertEqual(nested_cls.chunk_type, ChunkType.CLASS)
        self.assertEqual(nested_cls.parent_symbol, "PaymentProcessor")

        nested_method = next(c for c in chunks if c.symbol_name == "helper_step")
        self.assertEqual(nested_method.chunk_type, ChunkType.METHOD)
        self.assertEqual(nested_method.parent_symbol, "NestedHelper")

        # Post-class top-level function MUST stay FUNCTION with parent_symbol=None
        tax_chunk = next(c for c in chunks if c.symbol_name == "calculate_tax")
        self.assertEqual(tax_chunk.chunk_type, ChunkType.FUNCTION)
        self.assertIsNone(tax_chunk.parent_symbol)
        self.assertIn("# Calculates regional tax", tax_chunk.raw_content)
        self.assertIn("@cached_tax", tax_chunk.raw_content)

    def test_python_ast_oversized_subdivision_module_blocks_and_syntax_fallback(self):
        small_chunker = LangChainCodeChunker(chunk_size=350, chunk_overlap=40)
        py_code = '''import fastapi

# Main application factory
app = fastapi.FastAPI(title="Auth API")
app.include_router(auth_router, prefix="/auth")

class BigService:
    def long_method(self, items: list) -> int:
        """Runs a multi-step reconciliation workflow."""
        total = 0
        for idx, item in enumerate(items):
            if item > 0:
                partial_alpha = item * 2 + idx
                total += partial_alpha
        step_two = total + 100
        step_three = step_two * 3
        step_four = step_three - 7
        return step_four
'''
        chunks = small_chunker.chunk_file("svc", "src/app.py", py_code)

        mod_chunks = [c for c in chunks if c.chunk_type == ChunkType.MODULE]
        self.assertGreaterEqual(len(mod_chunks), 1)
        self.assertIn("app = fastapi.FastAPI", mod_chunks[0].raw_content)

        method_chunks = [c for c in chunks if c.symbol_name == "long_method"]
        self.assertGreater(len(method_chunks), 1)
        self.assertIn("def long_method", method_chunks[0].raw_content)
        for mc in method_chunks:
            self.assertEqual(mc.chunk_type, ChunkType.METHOD)
            self.assertEqual(mc.parent_symbol, "BigService")
            self.assertEqual(mc.docstring, "Runs a multi-step reconciliation workflow.")

        # Unique spans even after subdivision
        spans = [(c.start_line, c.end_line) for c in chunks]
        self.assertEqual(len(spans), len(set(spans)))

        # Pure script with no classes/functions still emits a MODULE chunk
        script_chunks = self.chunker.chunk_file("svc", "scripts/seed.py", "print('seeded')\n")
        self.assertEqual(len(script_chunks), 1)
        self.assertEqual(script_chunks[0].chunk_type, ChunkType.MODULE)

        # Malformed Python falls back safely without raising
        bad_py = "def broken_func(x:\n    return x + 1\n\ndef ok_func():\n    return 2\n"
        fallback_chunks = self.chunker.chunk_file("svc", "src/broken.py", bad_py)
        self.assertGreaterEqual(len(fallback_chunks), 1)

    def test_brace_languages_attach_decorators_attributes_and_doc_comments(self):
        # TypeScript with JSDoc, multi-line decorator, and typed arrow component
        ts_code = """import { Controller } from '@nestjs/common';

export function helperOne() {
  return 1;
}

/**
 * Handles user endpoints and class metadata.
 */
@Controller({
  path: '/users',
})
export class UserController {
  getUsers() {
    return [];
  }
}

/** Renders profile view. */
export const UserProfileView: React.FC = () => {
  return null;
};
"""
        ts_chunks = self.chunker.chunk_file("web", "src/UserController.tsx", ts_code)
        helper_chunk = next(c for c in ts_chunks if c.symbol_name == "helperOne")
        ctrl_chunk = next(c for c in ts_chunks if c.symbol_name == "UserController")
        arrow_chunk = next(c for c in ts_chunks if c.symbol_name == "UserProfileView")

        self.assertNotIn("@Controller", helper_chunk.raw_content)
        self.assertNotIn("Handles user endpoints", helper_chunk.raw_content)
        self.assertEqual(ctrl_chunk.chunk_type, ChunkType.CLASS)
        self.assertIn("Handles user endpoints", ctrl_chunk.raw_content)
        self.assertIn("@Controller({", ctrl_chunk.raw_content)
        self.assertEqual(arrow_chunk.chunk_type, ChunkType.FUNCTION)
        self.assertIn("Renders profile view.", arrow_chunk.raw_content)

        # Oversized Java class splits methods with Javadoc + @GetMapping attached to each method
        java_chunker = LangChainCodeChunker(chunk_size=260, chunk_overlap=30)
        java_code = """/**
 * REST endpoint controller.
 */
@RestController
public class OrderController {
    /**
     * Fetches single order.
     */
    @GetMapping("/orders/{id}")
    public String getOrder(String id) {
        return service.findById(id) + "_ok";
    }

    /**
     * Creates a new order record.
     */
    @PostMapping("/orders")
    public String createOrder(String body) {
        return service.create(body) + "_created";
    }
}
"""
        java_chunks = java_chunker.chunk_file("java-svc", "OrderController.java", java_code)
        get_chunk = next(c for c in java_chunks if "getOrder" in c.raw_content)
        post_chunk = next(c for c in java_chunks if "createOrder" in c.raw_content)
        self.assertIn("@GetMapping", get_chunk.raw_content)
        self.assertNotIn("@PostMapping", get_chunk.raw_content)
        self.assertIn("Creates a new order record.", post_chunk.raw_content)
        self.assertIn("@PostMapping", post_chunk.raw_content)

        # Go receiver method & doc comments
        go_code = """package auth

// Session holds active token info.
type Session struct {
    ID string
}

// Verify checks token validity for the session.
func (s *Session) Verify(token string) bool {
    return len(token) > 0
}
"""
        go_chunks = self.chunker.chunk_file("go-svc", "session.go", go_code)
        verify_chunk = next(c for c in go_chunks if c.symbol_name == "Verify")
        self.assertEqual(verify_chunk.chunk_type, ChunkType.METHOD)
        self.assertEqual(verify_chunk.parent_symbol, "Session")
        self.assertIn("// Verify checks token validity", verify_chunk.raw_content)

        # Rust doc comments & #[derive(...)] attributes
        rust_code = """/// Configuration for server startup.
#[derive(Debug, Clone)]
pub(crate) struct ServerConfig {
    pub port: u16,
}

/// Runs HTTP listener.
#[inline]
pub async fn start_server(cfg: ServerConfig) -> u16 {
    cfg.port
}
"""
        rust_chunks = self.chunker.chunk_file("rs-svc", "src/lib.rs", rust_code)
        cfg_chunk = next(c for c in rust_chunks if c.symbol_name == "ServerConfig")
        srv_chunk = next(c for c in rust_chunks if c.symbol_name == "start_server")
        self.assertEqual(cfg_chunk.chunk_type, ChunkType.STRUCT)
        self.assertIn("#[derive(Debug, Clone)]", cfg_chunk.raw_content)
        self.assertIn("/// Configuration for server startup.", cfg_chunk.raw_content)
        self.assertNotIn("#[inline]", cfg_chunk.raw_content)
        self.assertEqual(srv_chunk.chunk_type, ChunkType.FUNCTION)
        self.assertIn("#[inline]", srv_chunk.raw_content)

        # C# XML doc comments & [Attribute] attachment
        cs_code = """namespace AuthApp {
    public class Helper {
        public void Ping() {}
    }
}

/// <summary>Handles user requests.</summary>
[ApiController]
[Route("api/users")]
public class UsersController {
    public string Get() { return "ok"; }
}
"""
        cs_chunks = self.chunker.chunk_file("cs-svc", "UsersController.cs", cs_code)
        cs_ctrl = next(c for c in cs_chunks if c.symbol_name == "UsersController")
        self.assertEqual(cs_ctrl.chunk_type, ChunkType.CLASS)
        self.assertIn("/// <summary>Handles user requests.</summary>", cs_ctrl.raw_content)
        self.assertIn("[ApiController]", cs_ctrl.raw_content)
        self.assertIn('[Route("api/users")]', cs_ctrl.raw_content)

        # Fixture UserProfile.tsx typed arrow function
        fixture_tsx = (
            Path(__file__).resolve().parent.parent
            / "fixtures"
            / "repo_web_client"
            / "src"
            / "components"
            / "UserProfile.tsx"
        ).read_text(encoding="utf-8")
        tsx_chunks = self.chunker.chunk_file(
            "web-client", "src/components/UserProfile.tsx", fixture_tsx
        )
        up_chunk = next(c for c in tsx_chunks if c.symbol_name == "UserProfileView")
        self.assertEqual(up_chunk.chunk_type, ChunkType.FUNCTION)

    def test_yaml_helm_github_actions_sql_rego_and_hcl_chunking(self):
        # Multi-document YAML + Helm template directives + nested template metadata
        yaml_doc = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: auth-service
spec:
  replicas: {{ .Values.replicas }}
  template:
    metadata:
      name: pod-template-ignored
---
{{- if .Values.service.enabled }}
apiVersion: v1
kind: Service
metadata:
  name: auth-service-svc
{{- end }}
"""
        yaml_chunks = self.chunker.chunk_file("infra", "k8s/auth.yaml", yaml_doc)
        self.assertEqual(len(yaml_chunks), 2)
        self.assertEqual(yaml_chunks[0].chunk_type, ChunkType.CONFIG)
        self.assertEqual(yaml_chunks[0].symbol_name, "Deployment:auth-service")
        self.assertEqual(yaml_chunks[1].chunk_type, ChunkType.CONFIG)
        self.assertEqual(yaml_chunks[1].symbol_name, "Service:auth-service-svc")

        # GitHub Actions workflow split per job when exceeding chunk_size
        gha_chunker = LangChainCodeChunker(chunk_size=180, chunk_overlap=20)
        gha_yaml = """name: CI Pipeline
on: [push]
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: ruff check src/
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pytest tests/ -q
"""
        gha_chunks = gha_chunker.chunk_file("ci", ".github/workflows/ci.yml", gha_yaml)
        gha_syms = [c.symbol_name for c in gha_chunks if c.symbol_name]
        self.assertIn("lint", gha_syms)
        self.assertIn("test", gha_syms)
        test_job = next(c for c in gha_chunks if c.symbol_name == "test")
        self.assertEqual(test_job.chunk_type, ChunkType.CONFIG)
        self.assertEqual(test_job.parent_symbol, "CI Pipeline")

        # SQL DDL chunking
        sql_doc = """-- Core users table
CREATE TABLE public.users (
    id SERIAL PRIMARY KEY,
    email TEXT NOT NULL
);

CREATE OR REPLACE VIEW active_users AS
SELECT id, email
FROM public.users;

ALTER TABLE orders ADD COLUMN user_id INT;
"""
        sql_chunks = self.chunker.chunk_file("db", "migrations/001.sql", sql_doc)
        self.assertEqual(len(sql_chunks), 3)
        self.assertEqual(sql_chunks[0].symbol_name, "users")
        self.assertEqual(sql_chunks[0].chunk_type, ChunkType.STRUCT)
        self.assertIn("-- Core users table", sql_chunks[0].raw_content)
        self.assertEqual(sql_chunks[1].symbol_name, "active_users")
        self.assertIn("SELECT id, email", sql_chunks[1].raw_content)
        self.assertEqual(sql_chunks[2].symbol_name, "orders")

        # Rego policy chunking
        rego_doc = """package authz.rbac

import future.keywords.if

default allow = false

# Allow admins full access
allow if {
    is_admin(input.user)
}

is_admin(user) if {
    user.role == "admin"
}
"""
        rego_chunks = self.chunker.chunk_file("policy", "authz.rego", rego_doc)
        pkg_chunk = next(c for c in rego_chunks if c.chunk_type == ChunkType.MODULE)
        self.assertEqual(pkg_chunk.symbol_name, "authz.rbac")
        def_chunk = next(c for c in rego_chunks if c.chunk_type == ChunkType.CONFIG)
        self.assertEqual(def_chunk.symbol_name, "allow")
        self.assertEqual(def_chunk.parent_symbol, "authz.rbac")
        rule_chunk = next(c for c in rego_chunks if c.symbol_name == "is_admin")
        self.assertEqual(rule_chunk.chunk_type, ChunkType.FUNCTION)
        self.assertEqual(rule_chunk.parent_symbol, "authz.rbac")

        # HCL / Terraform chunking
        hcl_doc = """# Primary region variable
variable "region" {
  type = string
}

module "vpc" {
  source = "./modules/vpc"
}

resource "aws_s3_bucket" "assets" {
  bucket = "app-assets"
}

data "aws_caller_identity" "current" {}

output "bucket_arn" {
  value = aws_s3_bucket.assets.arn
}
"""
        hcl_chunks = self.chunker.chunk_file("infra", "main.tf", hcl_doc)
        hcl_syms = {c.symbol_name: c.chunk_type for c in hcl_chunks}
        self.assertEqual(hcl_syms.get("var.region"), ChunkType.CONFIG)
        self.assertEqual(hcl_syms.get("module.vpc"), ChunkType.CONFIG)
        self.assertEqual(hcl_syms.get("aws_s3_bucket.assets"), ChunkType.CONFIG)
        self.assertEqual(hcl_syms.get("data.aws_caller_identity.current"), ChunkType.CONFIG)
        self.assertEqual(hcl_syms.get("output.bucket_arn"), ChunkType.CONFIG)


class TestScopeAwareAndDeclarativeSymbolExtractor(unittest.TestCase):
    def setUp(self):
        self.extractor = SymbolExtractor()

    def test_strip_comments_and_strings_handles_rust_lifetimes_and_multiline(self):
        rust_code = """// fake() { }
pub struct Holder<'a, 'static_ref> {
    name: &'a str,
    tag: char,
}
/* multi-line {
   fake_block_call()
*/
fn use_holder<'a>(h: &'a Holder<'a, 'a>) -> char {
    let s = "ignored_call() { }";
    let c = '\\n';
    real_call(h.name)
}
"""
        stripped = self.extractor._strip_comments_and_strings(rust_code, "rust")
        self.assertEqual(len(stripped.splitlines()), len(rust_code.splitlines()))
        self.assertNotIn("fake(", stripped)
        self.assertNotIn("fake_block_call", stripped)
        self.assertNotIn("ignored_call", stripped)
        self.assertIn("'a", stripped)
        self.assertIn("real_call", stripped)

    def test_brace_scope_stack_methods_callers_and_top_level_fallback(self):
        ts_code = """export class AuthClient {
  async verifySession(token: string): Promise<boolean> {
    // fakeCommentCall()
    const label = "fakeStringCall()";
    return validateJwt(token);
  }
}

export const UserProfileView: React.FC = () => {
  return renderView();
};

bootstrapApp();
"""
        syms, edges = self.extractor.extract_symbols_and_edges(
            "web", "src/auth.ts", ts_code, "typescript"
        )
        sym_map = {(s.name, s.kind): s for s in syms}
        self.assertIn(("verifySession", "method"), sym_map)
        self.assertEqual(sym_map[("verifySession", "method")].parent_symbol, "AuthClient")
        self.assertIn(("UserProfileView", "function"), sym_map)

        edge_pairs = {(e.source_symbol, e.target_symbol) for e in edges}
        self.assertIn(("verifySession", "validateJwt"), edge_pairs)
        self.assertIn(("UserProfileView", "renderView"), edge_pairs)
        self.assertIn(("line_13", "bootstrapApp"), edge_pairs)
        # No declaration self-calls or comment/string calls
        targets = {e.target_symbol for e in edges}
        self.assertNotIn("verifySession", targets)
        self.assertNotIn("fakeCommentCall", targets)
        self.assertNotIn("fakeStringCall", targets)

        # Go receiver method & Rust impl method
        go_code = """type Service struct {}
func (s *Service) Verify(tok string) bool {
    return checkToken(tok)
}
"""
        g_syms, g_edges = self.extractor.extract_symbols_and_edges(
            "go-svc", "svc.go", go_code, "go"
        )
        g_verify = next(s for s in g_syms if s.name == "Verify")
        self.assertEqual(g_verify.kind, "method")
        self.assertEqual(g_verify.parent_symbol, "Service")
        self.assertIn(("Verify", "checkToken"), {(e.source_symbol, e.target_symbol) for e in g_edges})

        rust_code = """pub struct Validator<'a> { key: &'a str }
impl<'a> Validator<'a> {
    pub fn check(&self, tok: &'a str) -> bool {
        verify_hmac(tok, self.key)
    }
}
"""
        r_syms, r_edges = self.extractor.extract_symbols_and_edges(
            "rs-svc", "val.rs", rust_code, "rust"
        )
        r_check = next(s for s in r_syms if s.name == "check")
        self.assertEqual(r_check.kind, "method")
        self.assertEqual(r_check.parent_symbol, "Validator")
        self.assertIn(("check", "verify_hmac"), {(e.source_symbol, e.target_symbol) for e in r_edges})

        # C# Allman braces
        cs_code = """public class OrderService
{
    public void PlaceOrder(string id)
    {
        PersistOrder(id);
    }
}
"""
        cs_syms, cs_edges = self.extractor.extract_symbols_and_edges(
            "cs-svc", "OrderService.cs", cs_code, "csharp"
        )
        cs_place = next(s for s in cs_syms if s.name == "PlaceOrder")
        self.assertEqual(cs_place.kind, "method")
        self.assertEqual(cs_place.parent_symbol, "OrderService")
        self.assertIn(("PlaceOrder", "PersistOrder"), {(e.source_symbol, e.target_symbol) for e in cs_edges})

    def test_api_signatures_use_enclosing_function_scope(self):
        ts_client = """export async function loginUser(creds: any) {
  return await apiClient.post("/api/v1/auth/login", creds);
}
const ping = apiClient.get("/api/v1/health");
"""
        _, ts_edges = self.extractor.extract_symbols_and_edges(
            "web", "src/client.ts", ts_client, "typescript"
        )
        api_edges = {e.target_symbol: e.source_symbol for e in ts_edges if e.edge_type == "CROSS_REPO_API"}
        self.assertEqual(api_edges.get("/api/v1/auth/login"), "loginUser")
        self.assertEqual(api_edges.get("/api/v1/health"), "line_4")

        py_client = """def fetch_me():
    return client.get("/api/v1/users/me")
"""
        _, py_edges = self.extractor.extract_symbols_and_edges(
            "cli", "client.py", py_client, "python"
        )
        py_api = {e.target_symbol: e.source_symbol for e in py_edges if e.edge_type == "CROSS_REPO_API"}
        self.assertEqual(py_api.get("/api/v1/users/me"), "fetch_me")

    def test_yaml_sql_rego_hcl_and_non_code_routing(self):
        # YAML K8s/Crossplane/GitHub Actions
        yaml_doc = """apiVersion: apiextensions.crossplane.io/v1
kind: Composition
metadata:
  name: pg-aws
spec:
  compositeTypeRef:
    apiVersion: db.example.org/v1alpha1
    kind: XPostgreSQLInstance
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: api-server
spec:
  template:
    spec:
      containers:
        - envFrom:
            - configMapRef:
                name: api-config
            - secretRef:
                name: db-secret
          env:
            - name: EXTRA
              valueFrom:
                secretKeyRef:
                  name: jwt-key
---
apiVersion: db.example.org/v1alpha1
kind: XPostgreSQLInstance
metadata:
  name: primary-db
spec:
  compositionRef:
    name: pg-aws
---
name: Deploy
on: [push]
jobs:
  deploy_prod:
    runs-on: ubuntu-latest
"""
        y_syms, y_edges = self.extractor.extract_symbols_and_edges(
            "infra", "manifests.yaml", yaml_doc, "yaml"
        )
        y_sym_names = {s.name: s.kind for s in y_syms}
        self.assertEqual(y_sym_names["Composition:pg-aws"], "k8s_resource")
        self.assertEqual(y_sym_names["Deployment:api-server"], "k8s_resource")
        self.assertEqual(y_sym_names["deploy_prod"], "github_job")

        y_edge_set = {(e.source_symbol, e.target_symbol, e.edge_type) for e in y_edges}
        self.assertIn(("Composition:pg-aws", "XPostgreSQLInstance", "YAML_REF"), y_edge_set)
        self.assertIn(("Deployment:api-server", "ConfigMap:api-config", "YAML_REF"), y_edge_set)
        self.assertIn(("Deployment:api-server", "Secret:db-secret", "YAML_REF"), y_edge_set)
        self.assertIn(("Deployment:api-server", "Secret:jwt-key", "YAML_REF"), y_edge_set)
        self.assertIn(("XPostgreSQLInstance:primary-db", "Composition:pg-aws", "YAML_REF"), y_edge_set)

        # SQL DDL & SQL_FK
        sql_doc = """-- REFERENCES fake_comment(id)
CREATE TABLE users (id INT PRIMARY KEY);
CREATE TABLE orders (
    id INT PRIMARY KEY,
    note TEXT DEFAULT 'REFERENCES fake_str(id)',
    user_id INT REFERENCES users(id)
);
CREATE OR REPLACE VIEW v_orders AS SELECT * FROM orders;
CREATE FUNCTION calc_total() RETURNS INT AS $$ SELECT 1; $$ LANGUAGE SQL;
CREATE INDEX idx_orders_user ON orders(user_id);
ALTER TABLE orders ADD COLUMN org_id INT REFERENCES orgs(id);
"""
        s_syms, s_edges = self.extractor.extract_symbols_and_edges(
            "db", "schema.sql", sql_doc, "sql"
        )
        s_kinds = [(s.name, s.kind) for s in s_syms]
        self.assertIn(("users", "sql_table"), s_kinds)
        self.assertIn(("orders", "sql_table"), s_kinds)
        self.assertIn(("v_orders", "sql_view"), s_kinds)
        self.assertIn(("calc_total", "sql_function"), s_kinds)
        self.assertIn(("idx_orders_user", "sql_index"), s_kinds)
        s_fk_set = {(e.source_symbol, e.target_symbol, e.edge_type) for e in s_edges}
        self.assertIn(("orders", "users", "SQL_FK"), s_fk_set)
        self.assertIn(("orders", "orgs", "SQL_FK"), s_fk_set)
        self.assertNotIn(("orders", "fake_comment", "SQL_FK"), s_fk_set)
        self.assertNotIn(("orders", "fake_str", "SQL_FK"), s_fk_set)

        # Rego symbols & rule edges
        rego_doc = """package authz.rbac

default allow = false

allow if {
    has_role(input.user, "admin")
    is_active_session
}

is_active_session if {
    count(input.tokens) > 0
}
"""
        rg_syms, rg_edges = self.extractor.extract_symbols_and_edges(
            "pol", "rbac.rego", rego_doc, "rego"
        )
        rg_map = {(s.name, s.kind): s for s in rg_syms}
        self.assertIn(("authz.rbac", "rego_package"), rg_map)
        self.assertIn(("allow", "rego_rule"), rg_map)
        self.assertEqual(rg_map[("is_active_session", "rego_rule")].parent_symbol, "authz.rbac")
        rg_calls = {(e.source_symbol, e.target_symbol) for e in rg_edges}
        self.assertIn(("allow", "has_role"), rg_calls)
        self.assertIn(("allow", "is_active_session"), rg_calls)
        self.assertNotIn(("is_active_session", "count"), rg_calls)

        # HCL / Terraform symbols & TF_REF edges
        hcl_doc = """variable "region" {
  type = string
}
module "vpc" {
  source = "./vpc"
}
data "aws_caller_identity" "current" {}
resource "aws_s3_bucket" "assets" {
  bucket = "${var.region}-assets"
}
output "bucket_id" {
  value = aws_s3_bucket.assets.id
  depends_on = [module.vpc, data.aws_caller_identity.current]
}
"""
        tf_syms, tf_edges = self.extractor.extract_symbols_and_edges(
            "tf", "main.tf", hcl_doc, "hcl"
        )
        tf_kinds = {s.name: s.kind for s in tf_syms}
        self.assertEqual(tf_kinds["var.region"], "tf_variable")
        self.assertEqual(tf_kinds["module.vpc"], "tf_module")
        self.assertEqual(tf_kinds["data.aws_caller_identity.current"], "tf_data")
        self.assertEqual(tf_kinds["aws_s3_bucket.assets"], "tf_resource")
        self.assertEqual(tf_kinds["output.bucket_id"], "tf_output")
        tf_refs = {(e.source_symbol, e.target_symbol, e.edge_type) for e in tf_edges}
        self.assertIn(("aws_s3_bucket.assets", "var.region", "TF_REF"), tf_refs)
        self.assertIn(("output.bucket_id", "aws_s3_bucket.assets", "TF_REF"), tf_refs)
        self.assertIn(("output.bucket_id", "module.vpc", "TF_REF"), tf_refs)
        self.assertIn(("output.bucket_id", "data.aws_caller_identity.current", "TF_REF"), tf_refs)

        # Non-code languages produce zero false edges
        for non_code_lang, body in (
            ("markdown", "# Title\nCall foo(bar) inside docs.\n"),
            ("json", '{"note": "run(123)"}'),
            ("toml", 'title = "call(1)"'),
            ("text", "some prose(here)"),
        ):
            syms_nc, edges_nc = self.extractor.extract_symbols_and_edges(
                "docs", "readme", body, non_code_lang
            )
            self.assertEqual(syms_nc, [])
            self.assertEqual(edges_nc, [])

    def test_route_normalization_fastapi_nestjs_and_openapi_contracts(self):
        # Canonical route normalization & verb splitting
        self.assertEqual(
            normalize_route_template("https://svc.internal/api/v1/orders/:id/?expand=items#top"),
            "/api/v1/orders/{param}",
        )
        self.assertEqual(
            normalize_route_template("/api//v1/orders/${orderId}?x=1"),
            "/api/v1/orders/{param}",
        )
        self.assertEqual(
            normalize_route_template("/api/v1/users/<int:user_id>/items/{itemId:uuid}/"),
            "/api/v1/users/{param}/items/{param}",
        )
        self.assertEqual(
            split_route_method("post /api/v1/orders/:id"),
            ("POST", "/api/v1/orders/{param}"),
        )

        # FastAPI APIRouter prefix + include_router
        py_fastapi = """from fastapi import APIRouter, FastAPI
app = FastAPI()
router = APIRouter(prefix="/api/v1/orders")

@router.get("/{order_id}")
async def get_order(order_id: str):
    return {"id": order_id}

@router.post("")
def create_order():
    return {}
"""
        fa_syms, _ = self.extractor.extract_symbols_and_edges(
            "orders-py", "routes.py", py_fastapi, "python"
        )
        fa_eps = {s.name for s in fa_syms if s.kind == "api_endpoint"}
        self.assertIn("GET /api/v1/orders/{param}", fa_eps)
        self.assertIn("POST /api/v1/orders", fa_eps)

        # NestJS @Controller + multi-line @Controller({ path }) + template literal client call
        ts_nest = """@Controller('api/v1/orders')
export class OrdersController {
  @Get(':id')
  findOne(id: string) { return id; }

  @Post()
  create() { return {}; }
}

@Controller({
  path: '/v2/users',
})
export class UsersController {
  @Patch(':userId')
  update() { return {}; }
}

export async function loadOrder(orderId: string) {
  await fetch(`/api/v1/orders/${orderId}`, { method: 'GET' });
  return apiClient.get(`/api/v1/orders/${orderId}?expand=items`);
}
"""
        ns_syms, ns_edges = self.extractor.extract_symbols_and_edges(
            "orders-ts", "orders.controller.ts", ts_nest, "typescript"
        )
        ns_eps = {s.name for s in ns_syms if s.kind == "api_endpoint"}
        self.assertIn("GET /api/v1/orders/{param}", ns_eps)
        self.assertIn("POST /api/v1/orders", ns_eps)
        self.assertIn("PATCH /v2/users/{param}", ns_eps)
        api_edges = [e for e in ns_edges if e.edge_type == "CROSS_REPO_API"]
        self.assertTrue(
            any(
                e.source_symbol == "loadOrder"
                and e.target_symbol == "/api/v1/orders/{param}"
                for e in api_edges
            )
        )

        # OpenAPI YAML & JSON (and non-OpenAPI JSON stays empty)
        openapi_yaml = """openapi: 3.0.3
info:
  title: Billing API
paths:
  /v2/invoices/{invoiceId}:
    post:
      summary: Create invoice
    get:
      summary: Get invoice
"""
        oa_y_syms, _ = self.extractor.extract_symbols_and_edges(
            "spec-repo", "openapi.yaml", openapi_yaml, "yaml"
        )
        oa_y_eps = {s.name for s in oa_y_syms if s.kind == "api_endpoint"}
        self.assertEqual(
            oa_y_eps,
            {"POST /v2/invoices/{param}", "GET /v2/invoices/{param}"},
        )

        openapi_json = """{
  "swagger": "2.0",
  "basePath": "/v2",
  "paths": {
    "/invoices/{id}": {
      "delete": { "operationId": "deleteInvoice" }
    }
  }
}"""
        oa_j_syms, oa_j_edges = self.extractor.extract_symbols_and_edges(
            "spec-json", "swagger.json", openapi_json, "json"
        )
        self.assertEqual([s.name for s in oa_j_syms], ["DELETE /v2/invoices/{param}"])
        self.assertEqual(oa_j_edges, [])

        non_oa_syms, non_oa_edges = self.extractor.extract_symbols_and_edges(
            "docs", "package.json", '{"name": "demo", "scripts": {"test": "run(1)"}}', "json"
        )
        self.assertEqual((non_oa_syms, non_oa_edges), ([], []))

    def test_polyglot_event_env_and_table_contract_extractors(self):
        py_worker = """import os

class InvoiceModel:
    __tablename__ = "invoices"

def publish_invoice(producer, invoice_id):
    queue_url = os.environ["BILLING_QUEUE_URL"]
    producer.send("invoice.created", {"id": invoice_id, "url": queue_url})
    return "SELECT id FROM line_items WHERE invoice_id = %s"

@kafka_consumer("invoice.created")
def handle_invoice(msg):
    secret = os.getenv("JWT_SECRET")
    return secret
"""
        syms, edges = self.extractor.extract_symbols_and_edges(
            "billing", "worker.py", py_worker, "python"
        )
        ev_syms = {s.name for s in syms if s.kind == "event_contract"}
        self.assertIn("invoice.created", ev_syms)
        edge_set = {(e.source_symbol, e.target_symbol, e.edge_type) for e in edges}
        self.assertIn(("publish_invoice", "invoice.created", "PUBLISHES_EVENT"), edge_set)
        self.assertIn(("handle_invoice", "invoice.created", "CONSUMES_EVENT"), edge_set)
        self.assertIn(("publish_invoice", "BILLING_QUEUE_URL", "READS_ENV"), edge_set)
        self.assertIn(("handle_invoice", "JWT_SECRET", "READS_ENV"), edge_set)
        self.assertIn(("InvoiceModel", "invoices", "QUERIES_TABLE"), edge_set)
        self.assertIn(("publish_invoice", "line_items", "QUERIES_TABLE"), edge_set)

        ts_worker = """@OnEvent('invoice.created')
export class InvoiceConsumer {
  async handleCreated() {
    const dsn = process.env.BILLING_QUEUE_URL;
    await prisma.invoices.findMany();
    return dsn;
  }
}
"""
        ts_syms, ts_edges = self.extractor.extract_symbols_and_edges(
            "ts-worker", "consumer.ts", ts_worker, "typescript"
        )
        self.assertIn("invoice.created", {s.name for s in ts_syms if s.kind == "event_contract"})
        ts_edge_set = {(e.source_symbol, e.target_symbol, e.edge_type) for e in ts_edges}
        self.assertTrue(any(t == "invoice.created" and et == "CONSUMES_EVENT" for _, t, et in ts_edge_set))
        self.assertIn(("handleCreated", "BILLING_QUEUE_URL", "READS_ENV"), ts_edge_set)
        self.assertIn(("handleCreated", "invoices", "QUERIES_TABLE"), ts_edge_set)

        compose_yaml = """services:
  billing:
    image: billing:latest
    environment:
      BILLING_QUEUE_URL: amqp://mq:5672
      - JWT_SECRET=dev
"""
        y_syms, _ = self.extractor.extract_symbols_and_edges(
            "infra", "docker-compose.yml", compose_yaml, "yaml"
        )
        env_names = {s.name for s in y_syms if s.kind == "env_config"}
        self.assertEqual(env_names, {"BILLING_QUEUE_URL", "JWT_SECRET"})

        sql_dml = """CREATE TABLE invoices (id INT PRIMARY KEY);
SELECT id FROM invoices JOIN customers ON invoices.customer_id = customers.id;
INSERT INTO audit_log (msg) VALUES ('SELECT * FROM fake_table');
"""
        _, sql_edges = self.extractor.extract_symbols_and_edges(
            "db", "queries.sql", sql_dml, "sql"
        )
        sql_tbls = {e.target_symbol for e in sql_edges if e.edge_type == "QUERIES_TABLE"}
        self.assertEqual(sql_tbls, {"invoices", "customers", "audit_log"})


class TestMixedRepoServiceIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="code_rag_p1_3_"))
        self.data_dir = self.tmp_dir / "data"
        self.repo_dir = self.tmp_dir / "platform_repo"
        (self.repo_dir / "src").mkdir(parents=True)
        (self.repo_dir / "web").mkdir(parents=True)
        (self.repo_dir / "k8s").mkdir(parents=True)
        (self.repo_dir / "db").mkdir(parents=True)
        (self.repo_dir / "policy").mkdir(parents=True)
        (self.repo_dir / "infra").mkdir(parents=True)

        (self.repo_dir / "src" / "auth.py").write_text(
            '''# Token issuer
@service_bean
class TokenIssuer:
    def issue(self, user_id: str) -> str:
        return sign_jwt(user_id)

def sign_jwt(user_id: str) -> str:
    return f"jwt:{user_id}"
''',
            encoding="utf-8",
        )
        (self.repo_dir / "web" / "client.ts").write_text(
            '''export class AuthWebClient {
  async login(user: string) {
    return await apiClient.post("/api/v1/login", { user });
  }
}
''',
            encoding="utf-8",
        )
        (self.repo_dir / "k8s" / "deploy.yaml").write_text(
            '''apiVersion: v1
kind: ConfigMap
metadata:
  name: auth-config
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: auth-service
spec:
  template:
    spec:
      containers:
        - envFrom:
            - configMapRef:
                name: auth-config
''',
            encoding="utf-8",
        )
        (self.repo_dir / "db" / "schema.sql").write_text(
            '''CREATE TABLE users (id INT PRIMARY KEY);
CREATE TABLE sessions (id INT PRIMARY KEY, user_id INT REFERENCES users(id));
''',
            encoding="utf-8",
        )
        (self.repo_dir / "policy" / "authz.rego").write_text(
            '''package authz.core
allow if {
    is_valid_user(input.user)
}
is_valid_user(u) if {
    u.active == true
}
''',
            encoding="utf-8",
        )
        (self.repo_dir / "infra" / "storage.tf").write_text(
            '''variable "env" { type = string }
resource "aws_s3_bucket" "audit_logs" {
  bucket = "${var.env}-audit-logs"
}
''',
            encoding="utf-8",
        )

        self.service = MultiRepoRAGService(
            data_dir=str(self.data_dir),
            embedding_provider="subword",
            allow_multi_instance=True,
        )
        self.service.add_repository(
            "platform", "Platform Monorepo", "local", str(self.repo_dir), auto_sync=True
        )

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_mixed_repo_graph_and_hybrid_retrieval(self):
        # Symbol definitions across languages
        self.assertEqual(len(self.service.graph_store.get_symbol_definition("sign_jwt")), 1)
        self.assertEqual(len(self.service.graph_store.get_symbol_definition("AuthWebClient.login")), 1)
        self.assertEqual(len(self.service.graph_store.get_symbol_definition("Deployment:auth-service")), 1)
        self.assertEqual(len(self.service.graph_store.get_symbol_definition("sessions")), 1)
        self.assertEqual(len(self.service.graph_store.get_symbol_definition("is_valid_user")), 1)
        self.assertEqual(len(self.service.graph_store.get_symbol_definition("aws_s3_bucket.audit_logs")), 1)

        # Graph relationships via get_symbol_info
        cfg_info = self.service.get_symbol_info("ConfigMap:auth-config")
        self.assertEqual(
            [c["source_symbol"] for c in cfg_info["callers"]],
            ["Deployment:auth-service"],
        )

        users_info = self.service.get_symbol_info("users")
        self.assertTrue(
            any(c["source_symbol"] == "sessions" and c["edge_type"] == "SQL_FK" for c in users_info["callers"])
        )

        env_info = self.service.get_symbol_info("var.env")
        self.assertTrue(
            any(c["source_symbol"] == "aws_s3_bucket.audit_logs" and c["edge_type"] == "TF_REF" for c in env_info["callers"])
        )

        # HybridRetriever aligns CodeChunk.symbol_name with GraphStore callers/callees
        tf_results = self.service.search("aws_s3_bucket.audit_logs", top_k=5)
        self.assertTrue(any(r.chunk.symbol_name == "aws_s3_bucket.audit_logs" for r in tf_results))
        bucket_res = next(r for r in tf_results if r.chunk.symbol_name == "aws_s3_bucket.audit_logs")
        self.assertTrue(any(c["target_symbol"] == "var.env" for c in bucket_res.related_callees))

        k8s_results = self.service.search("Deployment:auth-service", top_k=5)
        self.assertTrue(any(r.chunk.symbol_name == "Deployment:auth-service" for r in k8s_results))
        dep_res = next(r for r in k8s_results if r.chunk.symbol_name == "Deployment:auth-service")
        self.assertTrue(any(c["target_symbol"] == "ConfigMap:auth-config" for c in dep_res.related_callees))

        # Cross-repo API client edge from authClient.ts attributes to loginUser / fetchCurrentProfile
        root_dir = Path(__file__).resolve().parent.parent
        auth_client = (
            root_dir / "fixtures" / "repo_web_client" / "src" / "api" / "authClient.ts"
        ).read_text(encoding="utf-8")
        _, client_edges = SymbolExtractor().extract_symbols_and_edges(
            "web-client", "src/api/authClient.ts", auth_client, "typescript"
        )
        api_map = {e.target_symbol: e.source_symbol for e in client_edges if e.edge_type == "CROSS_REPO_API"}
        self.assertEqual(api_map.get("/api/v1/auth/login"), "loginUser")
        self.assertEqual(api_map.get("/api/v1/users/me"), "fetchCurrentProfile")


if __name__ == "__main__":
    unittest.main()
