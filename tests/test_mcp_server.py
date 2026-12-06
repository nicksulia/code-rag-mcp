"""
Unit tests for Model Context Protocol (MCP) server JSON-RPC tools.
"""

import unittest
import shutil
import json
import tempfile
from pathlib import Path
from src.service import MultiRepoRAGService
from src.mcp.server import MCPServer
from test_ssh_keys import generate_key
from unittest.mock import call, patch


class TestMCPServer(unittest.TestCase):
    def setUp(self):
        self.test_dir = Path("./test_data_mcp")
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir)

        self.service = MultiRepoRAGService(data_dir=str(self.test_dir))
        self.mcp = MCPServer(service=self.service, data_dir=str(self.test_dir))

        # Register sample repositories
        self.service.repo_manager.register_repo(
            "repo-a", "Repo A", "local", "/tmp/repo-a"
        )
        self.service.repo_manager.register_repo(
            "repo-b", "Repo B", "local", "/tmp/repo-b"
        )
        self.service.repo_manager.register_repo(
            "repo-c", "Repo C", "local", "/tmp/repo-c"
        )

    def tearDown(self):
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir)

    def _call_tool(self, name: str, arguments: dict = None):
        req = {
            "jsonrpc": "2.0",
            "id": 100,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
        res = self.mcp.handle_request(req)
        return res["result"]

    def test_mcp_initialize_and_tools_list(self):
        init_req = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        res = self.mcp.handle_request(init_req)
        self.assertEqual(res["result"]["serverInfo"]["name"], "multi-repo-code-rag")

        tools_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        res = self.mcp.handle_request(tools_req)
        tools = res["result"]["tools"]
        tool_names = [t["name"] for t in tools]
        self.assertIn("search_codebases", tool_names)
        self.assertIn("manage_repository_relations", tool_names)
        self.assertIn("get_repository_relations", tool_names)
        self.assertIn("read_file", tool_names)
        schema = next(tool["inputSchema"] for tool in tools if tool["name"] == "update_repository")
        self.assertEqual(schema["properties"]["ssh_key_id"]["type"], ["string", "null"])
        self.assertFalse(any("ssh_key" in name for name in tool_names))

    def test_assignment_metadata_and_omitted_null_string_update_semantics(self):
        profile = self.service.repo_manager.register_ssh_key(
            "Fixture", str(generate_key(self.test_dir.resolve() / "fixture-key")),
        )
        self.service.add_repository("ssh", "SSH", "git", "git@fixture.invalid:repo", auto_sync=False,
                                    assignment={"ssh_key_id": profile["key_id"]})
        for values, expected in (
            ({"ssh_key_id": profile["key_id"]}, profile["key_id"]),
            ({}, profile["key_id"]), ({"ssh_key_id": None}, None),
        ):
            response = self._call_tool("update_repository", {"repo_id": "ssh", "auto_sync": False, **values})
            self.assertFalse(response.get("isError", False), response)
            data = json.loads(response["content"][0]["text"])
            self.assertEqual(data["repo"]["ssh_key_id"], expected)
            self.assertNotIn(profile["private_key_path"], repr(response))
        for value in (False, 1, [], {}, ""):
            with patch.object(self.service, "embedding_session") as session:
                response = self._call_tool("update_repository", {"repo_id": "ssh", "ssh_key_id": value})
                self.assertTrue(response["isError"])
                self.assertEqual(json.loads(response["content"][0]["text"])["code"], "ssh_assignment_invalid")
                session.assert_not_called()
        listed = self._call_tool("list_repositories")
        self.assertNotIn(profile["private_key_path"], repr(listed))
        self.assertIn("ssh_key_id", repr(listed))

    def test_initialize_protocol_version_negotiation(self):
        # Supported 2025-03-26 is echoed back
        res = self.mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            }
        )
        self.assertEqual(res["result"]["protocolVersion"], "2025-03-26")

        # Unknown versions fall back to the server's preferred version
        res = self.mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": "1999-01-01"},
            }
        )
        self.assertEqual(res["result"]["protocolVersion"], "2025-03-26")

        # 2024-11-05 clients get a response identical to pre-negotiation behavior
        res = self.mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            }
        )
        self.assertEqual(
            res["result"],
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "multi-repo-code-rag", "version": "1.0.0"},
            },
        )

    def test_manage_repository_relations_groups(self):
        # 1. Create group
        res = self._call_tool(
            "manage_repository_relations",
            {"action": "create_group", "group": "platform", "repos": ["repo-a"]},
        )
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertEqual(data["group"]["name"], "platform")
        self.assertEqual(data["group"]["members"], ["repo-a"])

        # 2. Add to group
        res = self._call_tool(
            "manage_repository_relations",
            {"action": "add_to_group", "group": "platform", "repos": ["repo-b"]},
        )
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertEqual(sorted(data["group"]["members"]), ["repo-a", "repo-b"])

        # 3. Unknown group error
        res = self._call_tool(
            "manage_repository_relations",
            {"action": "add_to_group", "group": "non-existent", "repos": ["repo-a"]},
        )
        self.assertTrue(res.get("isError"))

        # 4. Remove from group
        res = self._call_tool(
            "manage_repository_relations",
            {"action": "remove_from_group", "group": "platform", "repos": ["repo-a"]},
        )
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertTrue(data["success"])

        # 5. Delete group
        res = self._call_tool(
            "manage_repository_relations",
            {"action": "delete_group", "group": "platform"},
        )
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertTrue(data["success"])

    def test_manage_repository_relations_dependencies_and_cycles(self):
        # 1. Add dependency repo-a -> repo-b
        res = self._call_tool(
            "manage_repository_relations",
            {"action": "add_dependency", "repo": "repo-a", "depends_on": "repo-b"},
        )
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertEqual(data["dependency"]["repo_id"], "repo-a")
        self.assertEqual(data["dependency"]["depends_on_repo_id"], "repo-b")

        # 2. Add dependency repo-b -> repo-c
        res = self._call_tool(
            "manage_repository_relations",
            {"action": "add_dependency", "repo": "repo-b", "depends_on": "repo-c"},
        )
        self.assertNotIn("isError", res)

        # 3. Cycle rejection: repo-c -> repo-a
        res = self._call_tool(
            "manage_repository_relations",
            {"action": "add_dependency", "repo": "repo-c", "depends_on": "repo-a"},
        )
        self.assertTrue(res.get("isError"))
        self.assertIn("cycle", res["content"][0]["text"])

        # 4. Get relations for single repo
        res = self._call_tool("get_repository_relations", {"repo": "repo-a"})
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertEqual(data["dependencies"], ["repo-b"])

        # 5. Get relations for whole graph
        res = self._call_tool("get_repository_relations", {})
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertIn("groups", data)
        self.assertIn("dependencies", data)

        # 6. Remove dependency
        res = self._call_tool(
            "manage_repository_relations",
            {"action": "remove_dependency", "repo": "repo-a", "depends_on": "repo-b"},
        )
        self.assertNotIn("isError", res)

    def test_read_file_tool(self):
        # On-disk fixture repo so reads can succeed.
        repo_root = self.test_dir / "fixture-repo"
        (repo_root / "src").mkdir(parents=True)
        (repo_root / "src" / "hello.py").write_text("print('hello')\n")
        self.service.repo_manager.register_repo(
            "repo-f", "Repo F", "local", str(repo_root)
        )

        # 1. Successful read returns {repo_id, file_path, content}
        res = self._call_tool(
            "read_file", {"repo_id": "repo-f", "path": "src/hello.py"}
        )
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertEqual(data["repo_id"], "repo-f")
        self.assertEqual(data["file_path"], "src/hello.py")
        self.assertEqual(data["content"], "print('hello')\n")

        # 2. Missing arguments are rejected naming the argument
        res = self._call_tool("read_file", {"path": "src/hello.py"})
        self.assertTrue(res.get("isError"))
        self.assertIn("repo_id", res["content"][0]["text"])

        res = self._call_tool("read_file", {"repo_id": "repo-f"})
        self.assertTrue(res.get("isError"))
        self.assertIn("path", res["content"][0]["text"])

        # 3. Unknown repository returns a structured not-found result
        res = self._call_tool(
            "read_file", {"repo_id": "nope", "path": "src/hello.py"}
        )
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertIn("error", data)
        self.assertNotIn("content", data)

        # 4. Nonexistent file returns a structured not-found result
        res = self._call_tool(
            "read_file", {"repo_id": "repo-f", "path": "src/missing.py"}
        )
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertIn("error", data)
        self.assertNotIn("content", data)

        # 5. Path escape is rejected as not-found without leaking content
        (self.test_dir / "secret.txt").write_text("top secret")
        res = self._call_tool(
            "read_file", {"repo_id": "repo-f", "path": "../secret.txt"}
        )
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertIn("error", data)
        self.assertNotIn("content", data)

    def test_search_relation_arguments(self):
        self.service.repo_manager.create_group("core", ["repo-a", "repo-b"])
        self.service.repo_manager.add_dependency("repo-a", "repo-c")

        # 1. Unchanged pre-existing call
        res = self._call_tool(
            "search_codebases", {"query": "auth", "repos": ["repo-a"]}
        )
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertIn("results", data)
        self.assertNotIn("scope", data)

        # 2. Search scoped to group with expansion
        res = self._call_tool(
            "search_codebases",
            {
                "query": "auth",
                "groups": ["core"],
                "expand": "upstream",
                "expand_depth": 1,
            },
        )
        self.assertNotIn("isError", res)
        data = json.loads(res["content"][0]["text"])
        self.assertIn("scope", data)
        self.assertEqual(sorted(data["scope"]["primary"]), ["repo-a", "repo-b"])
        self.assertIn("repo-c", [e["repo_id"] for e in data["scope"]["expanded"]])

    def test_selective_embedding_session_activation(self):
        repo_root = self.test_dir / "repo-a-dir"
        repo_root.mkdir()
        (repo_root / "app.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
        svc = MultiRepoRAGService(
            data_dir=str(self.test_dir / "sel_data"),
            embedding_provider="subword",
            allow_multi_instance=True,
        )
        self.addCleanup(svc.shutdown)
        svc.add_repository("repo-a", "Repo A", "local", str(repo_root), auto_sync=True)
        mcp = MCPServer(service=svc)

        non_embedding_calls = [
            ("list_repositories", {}),
            ("read_file", {"repo_id": "repo-a", "path": "app.py"}),
            ("get_symbol_definition", {"symbol_name": "alpha"}),
            ("get_call_hierarchy", {"symbol_name": "alpha"}),
            ("get_cross_repo_api_links", {}),
            ("trace_cross_repo_impact", {"symbol_or_endpoint": "alpha"}),
            ("get_repo_map", {"query": "alpha"}),
            ("manage_repository_relations", {"action": "create_group", "group": "g1", "repos": ["repo-a"]}),
            ("get_repository_relations", {"repo": "repo-a"}),
            ("update_repository", {"repo_id": "repo-a", "name": "Renamed", "auto_sync": False}),
        ]
        for tool_name, args in non_embedding_calls:
            with patch.object(svc, "embedding_session", wraps=svc.embedding_session) as sess:
                res = mcp.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": args},
                    }
                )["result"]
                self.assertFalse(res.get("isError", False), (tool_name, res))
                sess.assert_not_called()

        for tool_name, args in (
            ("search_codebases", {"query": "alpha"}),
            ("sync_repository", {"repo_id": "repo-a"}),
            ("update_repository", {"repo_id": "repo-a", "name": "SyncedAgain", "auto_sync": True}),
        ):
            with patch.object(svc, "embedding_session", wraps=svc.embedding_session) as sess:
                res = mcp.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": args},
                    }
                )["result"]
                self.assertFalse(res.get("isError", False), (tool_name, res))
                self.assertEqual(sess.call_args_list[0], call(f"mcp:{tool_name}"))

    def test_compact_search_payload_and_new_mcp_tools(self):
        tools = self.mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        by_name = {t["name"]: t for t in tools}
        self.assertIn("trace_cross_repo_impact", by_name)
        self.assertIn("get_repo_map", by_name)
        search_props = by_name["search_codebases"]["inputSchema"]["properties"]
        self.assertIn("token_budget", search_props)
        self.assertIn("session_id", search_props)
        self.assertIn("diversify", search_props)

        repo_root = self.test_dir / "compact_repo"
        repo_root.mkdir()
        (repo_root / "orders.py").write_text(
            "def validate_order(oid):\n    return oid\n\n"
            "def create_order(oid):\n    return validate_order(oid)\n",
            encoding="utf-8",
        )
        svc = MultiRepoRAGService(
            data_dir=str(self.test_dir / "compact_data"),
            embedding_provider="subword",
            allow_multi_instance=True,
        )
        self.addCleanup(svc.shutdown)
        svc.add_repository("orders", "Orders", "local", str(repo_root), auto_sync=True)
        mcp = MCPServer(service=svc)

        # Search payload uses compact JSON and omits enriched_content by default
        res = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "search_codebases",
                    "arguments": {"query": "create_order", "session_id": "mcp-s1", "diversify": True, "token_budget": 800},
                },
            }
        )["result"]
        raw_text = res["content"][0]["text"]
        self.assertNotIn("\n  ", raw_text)
        parsed = json.loads(raw_text)
        self.assertTrue(len(parsed["results"]) >= 1)
        self.assertNotIn("enriched_content", parsed["results"][0]["chunk"])
        self.assertIn("raw_content", parsed["results"][0]["chunk"])

        # Repeat search in same session emits compact already-seen stub
        res2 = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "search_codebases",
                    "arguments": {"query": "create_order", "session_id": "mcp-s1"},
                },
            }
        )["result"]
        parsed2 = json.loads(res2["content"][0]["text"])
        self.assertTrue(any(r.get("already_seen_in_session") for r in parsed2["results"]))

        # trace_cross_repo_impact validation and execution
        err_res = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "trace_cross_repo_impact", "arguments": {"symbol_or_endpoint": "   "}},
            }
        )["result"]
        self.assertTrue(err_res["isError"])
        self.assertIn("symbol_or_endpoint", err_res["content"][0]["text"])

        imp_res = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {"name": "trace_cross_repo_impact", "arguments": {"symbol_or_endpoint": "create_order", "depth": 2}},
            }
        )["result"]
        self.assertFalse(imp_res.get("isError", False))
        imp_data = json.loads(imp_res["content"][0]["text"])
        self.assertEqual(imp_data["depth"], 2)
        self.assertIn("orders", imp_data["affected_repos"])

        # get_repo_map execution
        map_res = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {"name": "get_repo_map", "arguments": {"query": "create_order", "repos": ["orders"], "token_budget": 500}},
            }
        )["result"]
        self.assertFalse(map_res.get("isError", False))
        map_data = json.loads(map_res["content"][0]["text"])
        self.assertIn("create_order", map_data["repo_map"])
        self.assertLessEqual(map_data["estimated_tokens"], 500)


class TestGetFileContentContainment(unittest.TestCase):
    """Unit tests for repository-root containment in service.get_file_content()."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.service = MultiRepoRAGService(data_dir=self.temp_dir)

        # Secret file outside the repo root, one level up from it.
        self.outside_dir = Path(self.temp_dir) / "outside"
        self.outside_dir.mkdir()
        (self.outside_dir / "secret.txt").write_text("top secret")

        self.repo_root = self.outside_dir / "repo-f"
        (self.repo_root / "src").mkdir(parents=True)
        (self.repo_root / "src" / "hello.py").write_text("print('hello')\n")

        self.service.repo_manager.register_repo(
            "repo-f", "Repo F", "local", str(self.repo_root)
        )

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_nested_path_inside_root_still_reads(self):
        content = self.service.get_file_content("repo-f", "src/hello.py")
        self.assertEqual(content, "print('hello')\n")

    def test_parent_escape_returns_none(self):
        self.assertIsNone(self.service.get_file_content("repo-f", "../secret.txt"))
        self.assertIsNone(self.service.get_file_content("repo-f", "../../etc/passwd"))

    def test_absolute_path_returns_none(self):
        self.assertIsNone(self.service.get_file_content("repo-f", "/etc/passwd"))
        self.assertIsNone(
            self.service.get_file_content(
                "repo-f", str(self.outside_dir / "secret.txt")
            )
        )

    def test_unknown_repo_returns_none(self):
        self.assertIsNone(self.service.get_file_content("nope", "src/hello.py"))


if __name__ == "__main__":
    unittest.main()
