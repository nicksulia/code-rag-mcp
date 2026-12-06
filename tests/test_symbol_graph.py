"""
Unit tests for SymbolExtractor and GraphStore.
"""

import math
import sqlite3
import tempfile
import unittest
import shutil
from pathlib import Path
from src.models.schema import Symbol, CallEdge
from src.parser.symbol_extractor import SymbolExtractor
from src.indexer.graph_store import GraphStore
from src.service import MultiRepoRAGService


class TestSymbolGraph(unittest.TestCase):
    def setUp(self):
        self.test_dir = Path("./test_data_graph")
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir)
        self.graph_store = GraphStore(data_dir=str(self.test_dir))
        self.extractor = SymbolExtractor()

    def tearDown(self):
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir)

    def test_extract_and_query_symbols(self):
        py_code = """
class AuthService:
    def verify_token(self, token: str):
        return True

@app.post("/api/v1/auth/login")
def login_handler():
    return AuthService().verify_token("abc")
"""
        symbols, edges = self.extractor.extract_symbols_and_edges(
            "auth-svc", "src/auth.py", py_code, "python"
        )
        self.graph_store.add_symbols_and_edges(symbols, edges)

        # Check symbol definitions
        defs = self.graph_store.get_symbol_definition("verify_token")
        self.assertTrue(len(defs) > 0)
        self.assertEqual(defs[0].repo_id, "auth-svc")

        # Check endpoints
        endpoint_defs = self.graph_store.get_symbol_definition(
            "POST /api/v1/auth/login"
        )
        self.assertTrue(len(endpoint_defs) > 0)

    def test_cross_repo_api_linkage(self):
        server_code = """
@app.post("/api/v1/auth/login")
def login(): pass
"""
        client_code = """
export async function loginUser() {
    return await apiClient.post("/api/v1/auth/login", {});
}
"""
        s_syms, s_edges = self.extractor.extract_symbols_and_edges(
            "backend-repo", "src/routes.py", server_code, "python"
        )
        c_syms, c_edges = self.extractor.extract_symbols_and_edges(
            "frontend-repo", "src/api.ts", client_code, "typescript"
        )

        self.graph_store.add_symbols_and_edges(s_syms + c_syms, s_edges + c_edges)
        links = self.graph_store.get_cross_repo_api_links()

        self.assertTrue(len(links) >= 1)
        self.assertEqual(links[0]["client_repo"], "frontend-repo")
        self.assertEqual(links[0]["server_repo"], "backend-repo")

    def test_wal_mode_and_idempotent_legacy_migration(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "graph.db"
            # Create a legacy symbols table WITHOUT centrality_score
            conn = sqlite3.connect(str(db_path))
            conn.execute("""
                CREATE TABLE symbols (
                    symbol_id TEXT PRIMARY KEY,
                    repo_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    line_number INTEGER NOT NULL,
                    signature TEXT,
                    docstring TEXT,
                    parent_symbol TEXT
                )
            """)
            conn.execute("""
                INSERT INTO symbols (
                    symbol_id, repo_id, name, kind, file_path, line_number, signature, docstring, parent_symbol
                ) VALUES ('r:f:fn', 'repo-a', 'legacy_fn', 'function', 'src/a.py', 1, 'def legacy_fn()', NULL, NULL)
            """)
            conn.commit()
            conn.close()

            # Initialize GraphStore twice against legacy DB (must be idempotent)
            store = GraphStore(data_dir=tmp_dir)
            store_again = GraphStore(data_dir=tmp_dir)

            conn = sqlite3.connect(str(db_path))
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            cols = {row[1] for row in conn.execute("PRAGMA table_info(symbols)").fetchall()}
            conn.close()

            self.assertEqual(journal_mode.lower(), "wal")
            self.assertIn("centrality_score", cols)

            # Verify 9-column projection unpacks cleanly into Symbol
            defs = store_again.get_symbol_definition("legacy_fn")
            self.assertEqual(len(defs), 1)
            self.assertEqual(defs[0].name, "legacy_fn")
            self.assertEqual(defs[0].repo_id, "repo-a")

    def test_recompute_centrality_exact_and_reset_on_delete(self):
        syms = [
            Symbol(
                symbol_id="auth:a.py:authenticate_user",
                repo_id="auth-service",
                name="authenticate_user",
                kind="function",
                file_path="src/a.py",
                line_number=10,
            ),
            Symbol(
                symbol_id="auth:a.py:get",
                repo_id="auth-service",
                name="get",
                kind="function",
                file_path="src/a.py",
                line_number=20,
            ),
            Symbol(
                symbol_id="auth:a.py:AuthService.verify_token",
                repo_id="auth-service",
                name="verify_token",
                kind="method",
                file_path="src/a.py",
                line_number=30,
                parent_symbol="AuthService",
            ),
        ]
        edges = [
            # Exact external calls to authenticate_user
            CallEdge("e1", "web-client", "api.ts", "login", "auth-service", None, "authenticate_user", "CALLS", 5),
            CallEdge("e2", "mobile-app", "auth.dart", "login", "auth-service", None, "authenticate_user", "CALLS", 8),
            # Substring-only target should NOT contaminate short symbol 'get'
            CallEdge("e3", "web-client", "api.ts", "profile", "auth-service", None, "get_user_profile", "CALLS", 12),
            # Qualified target matching AuthService.verify_token
            CallEdge("e4", "auth-service", "routes.py", "handle", "auth-service", None, "AuthService.verify_token", "CALLS", 15),
        ]
        self.graph_store.add_symbols_and_edges(syms, edges)
        self.graph_store.recompute_centrality()

        expected_auth = min(0.006, math.log(1.0 + 2) * 0.0015 * 1.6)
        self.assertAlmostEqual(
            self.graph_store.get_symbol_centrality("authenticate_user", owning_repo="auth-service"),
            expected_auth,
            places=6,
        )
        # Short symbol `get` must remain 0.0
        self.assertEqual(
            self.graph_store.get_symbol_centrality("get", owning_repo="auth-service"),
            0.0,
        )
        # Qualified method receives internal exact score
        expected_verify = min(0.006, math.log(1.0 + 1) * 0.0015 * 1.0)
        self.assertAlmostEqual(
            self.graph_store.get_symbol_centrality("AuthService.verify_token", owning_repo="auth-service"),
            expected_verify,
            places=6,
        )

        # Delete callers and recompute: score must reset to 0.0
        self.graph_store.delete_repo_data("web-client")
        self.graph_store.delete_repo_data("mobile-app")
        self.graph_store.recompute_centrality()
        self.assertEqual(
            self.graph_store.get_symbol_centrality("authenticate_user", owning_repo="auth-service"),
            0.0,
        )

    def test_tiered_symbol_definition_lookup_and_optional_callees(self):
        syms = [
            Symbol("r1:a:AuthService", "repo-1", "AuthService", "class", "src/auth.py", 1),
            Symbol("r1:a:AuthService.verify_token", "repo-1", "verify_token", "method", "src/auth.py", 5, parent_symbol="AuthService"),
            Symbol("r1:a:login", "repo-1", "login", "function", "src/auth.py", 15),
            Symbol("r1:a:login_handler", "repo-1", "login_handler", "function", "src/auth.py", 25),
            Symbol("r1:a:verifyXtok", "repo-1", "verifyXtok", "function", "src/auth.py", 35),
            Symbol("r1:a:rate%50", "repo-1", "rate%50", "function", "src/auth.py", 40),
            Symbol("r1:a:rateXYZ50", "repo-1", "rateXYZ50", "function", "src/auth.py", 45),
            Symbol("r2:b:AuthService.verify_token", "repo-2", "verify_token", "method", "src/other.py", 3, parent_symbol="AuthService"),
        ]
        # Add 30 extra partial matches to verify LIMIT 25 cap in Tier 3
        for idx in range(30):
            syms.append(
                Symbol(f"r1:m:bulk_token_{idx}", "repo-1", f"bulk_token_{idx}", "function", "src/bulk.py", idx + 1)
            )
        edges = [
            CallEdge("e1", "repo-1", "src/auth.py", "verify_token", None, None, "decode_jwt", "CALLS", 7),
            CallEdge("e2", "repo-2", "src/other.py", "verify_token", None, None, "check_hmac", "CALLS", 5),
        ]
        self.graph_store.add_symbols_and_edges(syms, edges)

        # Tier 1: exact takes precedence over partial (must return only 'login', not 'login_handler')
        exact_login = self.graph_store.get_symbol_definition("login")
        self.assertEqual([s.name for s in exact_login], ["login"])

        # Tier 2: qualified ClassName.method with and without repo_id
        qual_all = self.graph_store.get_symbol_definition("AuthService.verify_token")
        self.assertEqual({s.repo_id for s in qual_all}, {"repo-1", "repo-2"})
        qual_scoped = self.graph_store.get_symbol_definition("AuthService.verify_token", repo_id="repo-1")
        self.assertEqual(len(qual_scoped), 1)
        self.assertEqual(qual_scoped[0].repo_id, "repo-1")
        self.assertEqual(qual_scoped[0].parent_symbol, "AuthService")

        # Tier 3: case-insensitive partial + escaped underscore/% + LIMIT 25
        partial_tok = self.graph_store.get_symbol_definition("verify_tok")
        self.assertEqual({s.name for s in partial_tok}, {"verify_token"})
        self.assertNotIn("verifyXtok", {s.name for s in partial_tok})

        partial_pct = self.graph_store.get_symbol_definition("rate%5")
        self.assertEqual([s.name for s in partial_pct], ["rate%50"])

        partial_upper = self.graph_store.get_symbol_definition("AUTHSERVICE")
        self.assertTrue(any(s.name == "AuthService" for s in partial_upper))

        bounded = self.graph_store.get_symbol_definition("bulk_token")
        self.assertEqual(len(bounded), 25)

        # Optional repo_id in get_callees
        unscoped_callees = self.graph_store.get_callees("verify_token", repo_id=None)
        self.assertEqual({c["target_symbol"] for c in unscoped_callees}, {"decode_jwt", "check_hmac"})
        scoped_callees = self.graph_store.get_callees("verify_token", repo_id="repo-1")
        self.assertEqual([c["target_symbol"] for c in scoped_callees], ["decode_jwt"])

    def test_service_sync_recomputes_centrality_and_unscoped_symbol_info(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            repo_auth = Path(tmp_dir) / "repo_auth"
            repo_caller = Path(tmp_dir) / "repo_caller"
            repo_auth.mkdir()
            repo_caller.mkdir()

            (repo_auth / "auth.py").write_text(
                "def decode_jwt(tok):\n    return tok\n\n"
                "class AuthService:\n"
                "    def verify_token(self, tok):\n"
                "        return decode_jwt(tok)\n",
                encoding="utf-8",
            )
            (repo_caller / "client.py").write_text(
                "def run_login(svc, tok):\n"
                "    return svc.verify_token(tok)\n",
                encoding="utf-8",
            )

            svc = MultiRepoRAGService(
                data_dir=str(data_dir),
                embedding_provider="subword",
                allow_multi_instance=True,
            )
            svc.add_repository("auth-svc", "Auth", "local", str(repo_auth), auto_sync=True)
            svc.add_repository("caller-svc", "Caller", "local", str(repo_caller), auto_sync=True)

            # Sync should compute non-zero cross-repo centrality for verify_token
            expected = min(0.006, math.log(1.0 + 1) * 0.0015 * 1.6)
            self.assertAlmostEqual(
                svc.graph_store.get_symbol_centrality("verify_token", owning_repo="auth-svc"),
                expected,
                places=6,
            )

            # Unscoped get_symbol_info returns callees for unqualified and qualified lookups
            info_unscoped = svc.get_symbol_info("verify_token")
            self.assertGreaterEqual(len(info_unscoped["definitions"]), 1)
            self.assertEqual([c["target_symbol"] for c in info_unscoped["callees"]], ["decode_jwt"])

            info_qualified = svc.get_symbol_info("AuthService.verify_token")
            self.assertEqual(len(info_qualified["definitions"]), 1)
            self.assertEqual([c["target_symbol"] for c in info_qualified["callees"]], ["decode_jwt"])

            # Edge-only symbol with no definition row falls back to unscoped get_callees
            svc.graph_store.add_symbols_and_edges(
                [],
                [CallEdge("edge-only-1", "ext-repo", "ext.py", "orphan_caller", None, None, "helper_target", "CALLS", 4)],
            )
            info_edge_only = svc.get_symbol_info("orphan_caller")
            self.assertEqual(info_edge_only["definitions"], [])
            self.assertEqual([c["target_symbol"] for c in info_edge_only["callees"]], ["helper_target"])

            # Duplicate callee across two classes in same repo is deduplicated when unscoped
            (repo_auth / "extra.py").write_text(
                "class BackupAuth:\n"
                "    def verify_token(self, tok):\n"
                "        return decode_jwt(tok)\n",
                encoding="utf-8",
            )
            svc.sync_repository("auth-svc")
            info_multi = svc.get_symbol_info("verify_token")
            self.assertEqual(len(info_multi["definitions"]), 2)
            # 2 definitions in auth-svc must not double-count the 2 call-site edges into 4
            self.assertEqual(len(info_multi["callees"]), 2)
            self.assertEqual({c["line_number"] for c in info_multi["callees"]}, {3, 6})
            self.assertTrue(all(c["target_symbol"] == "decode_jwt" for c in info_multi["callees"]))

            # Deleting caller file and re-syncing recomputes centrality back to 0.0
            (repo_caller / "client.py").unlink()
            svc.sync_repository("caller-svc")
            self.assertEqual(
                svc.graph_store.get_symbol_centrality("verify_token", owning_repo="auth-svc"),
                0.0,
            )

            # Re-add caller and verify delete_repository also resets centrality back to 0.0
            (repo_caller / "client.py").write_text(
                "def run_login(svc, tok):\n"
                "    return svc.verify_token(tok)\n",
                encoding="utf-8",
            )
            svc.sync_repository("caller-svc")
            self.assertAlmostEqual(
                svc.graph_store.get_symbol_centrality("verify_token", owning_repo="auth-svc"),
                expected,
                places=6,
            )
            svc.delete_repository("caller-svc")
            self.assertEqual(
                svc.graph_store.get_symbol_centrality("verify_token", owning_repo="auth-svc"),
                0.0,
            )

    def test_polyglot_cross_repo_contract_links_and_legacy_keys(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            store = GraphStore(data_dir=tmp_dir)
            ext = SymbolExtractor()

            # Repo 1: FastAPI router prefix + event publisher + env reader + ORM
            s1, e1 = ext.extract_symbols_and_edges(
                "orders-api",
                "routes.py",
                """import os
from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/orders")

class OrderRecord:
    __tablename__ = "orders"

@router.get("/{order_id}")
def get_order(order_id: str):
    dsn = os.environ["ORDERS_DB_URL"]
    producer.send("order.fetched", {"id": order_id, "dsn": dsn})
    return "SELECT id FROM orders WHERE id = %s"
""",
                "python",
            )
            # Repo 2: TS client with template literal & query string + NestJS controller
            s2, e2 = ext.extract_symbols_and_edges(
                "web-portal",
                "client.ts",
                """export async function loadOrder(orderId: string) {
  return await apiClient.get(`/api/v1/orders/${orderId}?expand=items`);
}
export async function wrongVerb(orderId: string) {
  return await apiClient.post(`/api/v1/orders/${orderId}`, {});
}
""",
                "typescript",
            )
            # Repo 3: NestJS worker consuming event + OpenAPI YAML
            s3, e3 = ext.extract_symbols_and_edges(
                "analytics-worker",
                "consumer.ts",
                """@OnEvent('order.fetched')
export class OrderAnalytics {
  track() { return 1; }
}
""",
                "typescript",
            )
            s4, e4 = ext.extract_symbols_and_edges(
                "infra-specs",
                "compose.yaml",
                """services:
  orders:
    environment:
      ORDERS_DB_URL: postgres://db:5432/orders
""",
                "yaml",
            )
            s5, e5 = ext.extract_symbols_and_edges(
                "db-schema",
                "001.sql",
                """CREATE TABLE orders (id INT PRIMARY KEY);""",
                "sql",
            )

            store.add_symbols_and_edges(
                s1 + s2 + s3 + s4 + s5,
                e1 + e2 + e3 + e4 + e5,
            )

            links = store.get_cross_repo_api_links()
            required_legacy_keys = {
                "client_repo",
                "client_file",
                "client_symbol",
                "api_route",
                "client_line",
                "server_repo",
                "server_file",
                "server_line",
            }
            for lnk in links:
                self.assertTrue(required_legacy_keys.issubset(lnk.keys()))
                self.assertIn("contract_type", lnk)
                self.assertIn("confidence", lnk)

            # Verb-matched GET links loadOrder -> get_order, NOT wrongVerb POST
            http_links = [l for l in links if l["contract_type"] == "http_api"]
            self.assertEqual(len(http_links), 1)
            self.assertEqual(http_links[0]["client_symbol"], "loadOrder")
            self.assertEqual(http_links[0]["server_repo"], "orders-api")
            self.assertEqual(http_links[0]["api_route"], "/api/v1/orders/{param}")

            # Async event link
            ev_links = [l for l in links if l["contract_type"] == "async_event"]
            self.assertTrue(
                any(
                    l["client_repo"] == "orders-api"
                    and l["server_repo"] == "analytics-worker"
                    and l["api_route"] == "order.fetched"
                    for l in ev_links
                )
            )

            # Env config link
            env_links = [l for l in links if l["contract_type"] == "env_config"]
            self.assertTrue(
                any(
                    l["client_repo"] == "orders-api"
                    and l["server_repo"] == "infra-specs"
                    and l["api_route"] == "ORDERS_DB_URL"
                    for l in env_links
                )
            )

            # DB table lineage link
            db_links = [l for l in links if l["contract_type"] == "db_table"]
            self.assertTrue(
                any(
                    l["client_repo"] == "orders-api"
                    and l["server_repo"] == "db-schema"
                    and l["api_route"] == "orders"
                    for l in db_links
                )
            )

    def test_trace_cross_repo_impact_clamping_cycles_and_service_isolation(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "data"
            repo_api = Path(tmp_dir) / "repo_api"
            repo_client = Path(tmp_dir) / "repo_client"
            repo_worker = Path(tmp_dir) / "repo_worker"
            for p in (repo_api, repo_client, repo_worker):
                p.mkdir()

            (repo_api / "routes.py").write_text(
                """from fastapi import APIRouter
router = APIRouter(prefix="/api/v1/orders")

def helper_a():
    return helper_b()

def helper_b():
    return helper_a()

@router.post("/{order_id}")
def create_order(order_id: str):
    helper_a()
    producer.send("order.created", {"id": order_id})
    return {"ok": True}
""",
                encoding="utf-8",
            )
            (repo_client / "api.ts").write_text(
                """export async function submitOrder(id: string) {
  return await apiClient.post(`/api/v1/orders/${id}`, {});
}
""",
                encoding="utf-8",
            )
            (repo_worker / "worker.py").write_text(
                """@kafka_consumer("order.created")
def on_order_created(msg):
    return msg
""",
                encoding="utf-8",
            )

            svc = MultiRepoRAGService(
                data_dir=str(data_dir),
                embedding_provider="subword",
                allow_multi_instance=True,
            )
            try:
                svc.add_repository("api-svc", "API", "local", str(repo_api), auto_sync=True)
                svc.add_repository("web-ui", "Web", "local", str(repo_client), auto_sync=True)
                svc.add_repository("worker-svc", "Worker", "local", str(repo_worker), auto_sync=True)

                # Depth clamping: 0 -> 1, 9 -> 4
                imp_low = svc.trace_cross_repo_impact("/api/v1/orders/42", depth=0)
                self.assertEqual(imp_low["depth"], 1)
                self.assertIn("api-svc", imp_low["affected_repos"])
                self.assertIn("web-ui", imp_low["affected_repos"])

                imp_high = svc.trace_cross_repo_impact("POST /api/v1/orders/{id}", depth=9)
                self.assertEqual(imp_high["depth"], 4)
                node_names = {n["name"] for n in imp_high["nodes"]}
                self.assertIn("submitOrder", node_names)
                self.assertIn("create_order", node_names)
                self.assertIn("helper_a", node_names)
                self.assertIn("helper_b", node_names)
                self.assertIn("order.created", node_names)
                self.assertIn("on_order_created", node_names)
                self.assertEqual(set(imp_high["affected_repos"]), {"api-svc", "web-ui", "worker-svc"})

                # Service trace_cross_repo_impact must not enter embedding_session
                called = []
                orig_session = svc.embedding_session
                svc.embedding_session = lambda *a, **kw: called.append(a) or orig_session(*a, **kw)
                svc.trace_cross_repo_impact("order.created", depth=2)
                self.assertEqual(called, [])
            finally:
                svc.shutdown()


if __name__ == "__main__":
    unittest.main()
