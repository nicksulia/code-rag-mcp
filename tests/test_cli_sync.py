import contextlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.cli.main import cmd_add, cmd_sync, cmd_update, main
from src.ingestion.repo_manager import GitOperationError, RepositoryOperationError
from src.instance_lock import InstanceLock, InstanceLockError
from src.models.schema import Repository, RepoSourceType


SECRET = "SENTINEL_SECRET"


class TestCLISync(unittest.TestCase):
    def setUp(self):
        self.service = Mock()
        self.repos = [
            Repository(repo_id=name, name=name, source_type=kind, url_or_path="https://user:" + SECRET + "@host/repo")
            for name, kind in (("first", RepoSourceType.GIT), ("middle", RepoSourceType.LOCAL), ("last", RepoSourceType.GIT))
        ]
        self.service.list_repositories.return_value = self.repos
        self.service.embedding_engine.dimension = 64
        self.service.embedding_engine.model = "subword"
        self.service.resolve_repo_ids.side_effect = lambda ids: ids
        self.service.repo_manager.get_repo.side_effect = lambda name: next((repo for repo in self.repos if repo.repo_id == name), None)
        self.args = SimpleNamespace(repo_id="all", all=False, interactive=False, force=False, local_only=False)
        self.success = {
            "status": "synced", "added_files": 1, "modified_files": 0,
            "total_chunks": 1, "total_symbols": 1, "embedding_dimension": 64,
            "elapsed_seconds": 0.1,
        }
        self.service.sync_repository.return_value = self.success

    def capture(self, callback):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = callback()
        text = out.getvalue() + err.getvalue()
        self.assertNotIn(SECRET, text)
        return code, text

    def test_bulk_success_mixed_and_total_failures_continue(self):
        for outcomes, counts, expected in (
            ([self.success] * 3, "3 succeeded, 0 failed", 0),
            ([self.success, GitOperationError("git_timeout", "fetch", "middle"), self.success], "2 succeeded, 1 failed", 1),
            ([RuntimeError(SECRET)] * 3, "0 succeeded, 3 failed", 1),
        ):
            self.service.sync_repository.reset_mock()
            self.service.sync_repository.side_effect = outcomes
            code, text = self.capture(lambda: cmd_sync(self.service, self.args))
            self.assertEqual(code, expected)
            self.assertIn(counts, text)
            self.assertEqual([call.kwargs["repo_id"] for call in self.service.sync_repository.call_args_list], ["first", "middle", "last"])

    def test_local_only_and_force_forward_independently(self):
        self.args.repo_id = "first"
        for force, mode in ((False, True), (True, True), (True, False)):
            self.args.force, self.args.local_only = force, mode
            self.service.sync_repository.return_value = {**self.success, "status": "indexed_local" if mode else "synced"}
            code, text = self.capture(lambda: cmd_sync(self.service, self.args))
            self.assertEqual(code, 0)
            options = self.service.sync_repository.call_args.kwargs
            self.assertEqual(options["force"], force)
            self.assertEqual(options["local_only"], mode)
            if mode:
                self.assertIn("Checkout Indexed (no remote update)", text)
                self.assertNotIn("Sync Complete", text)
            else:
                self.assertIn("Sync Complete", text)

    def test_local_only_mixed_selection_and_unknown_repo(self):
        self.args.local_only = True
        self.service.sync_repository.side_effect = [
            {**self.success, "status": "indexed_local"}, self.success,
            {**self.success, "status": "indexed_local"},
        ]
        self.assertEqual(self.capture(lambda: cmd_sync(self.service, self.args))[0], 0)
        self.assertTrue(all(call.kwargs["local_only"] for call in self.service.sync_repository.call_args_list))
        self.service.sync_repository.reset_mock()
        self.args.repo_id = "https://user:" + SECRET + "@other/missing"
        code, text = self.capture(lambda: cmd_sync(self.service, self.args))
        self.assertEqual(code, 1)
        self.assertIn("repository_not_found", text)
        self.service.sync_repository.assert_not_called()
        self.service.list_repositories.return_value = []
        self.assertEqual(self.capture(lambda: cmd_sync(self.service, self.args))[0], 1)

    def test_add_update_safe_failure_context_and_success(self):
        args = SimpleNamespace(
            repo_id="first", path="https://user:" + SECRET + "@host/repo",
            type="git", name=None, branch="main", no_sync=False, url=SECRET,
        )
        for command, operation in ((cmd_add, self.service.add_repository), (cmd_update, self.service.update_repository)):
            for saved in (False, True):
                error = RepositoryOperationError("git_authentication_failed", "fetch", "first", saved)
                operation.side_effect = error
                code, text = self.capture(lambda command=command: command(self.service, args))
                self.assertEqual(code, 1)
                self.assertIn("Configuration saved; execution failed" if saved else "Configuration was not saved", text)
            operation.side_effect = RuntimeError(SECRET)
            self.assertEqual(self.capture(lambda command=command: command(self.service, args))[0], 1)
            operation.side_effect = None
        self.service.add_repository.return_value = self.repos[0]
        self.assertEqual(self.capture(lambda: cmd_add(self.service, args))[0], 0)
        self.service.update_repository.return_value = {"repo": self.repos[0].to_dict(), "sync_result": self.success}
        self.assertEqual(self.capture(lambda: cmd_update(self.service, args))[0], 0)

    def test_entrypoint_cleanup_before_failed_exit_and_on_success(self):
        for argv, operation in (
            (["main.py", "sync", "--all", "--local-only", "--force"], "sync"),
            (["main.py", "add", "first", SECRET, "--type", "git"], "add"),
            (["main.py", "update", "first", "--url", SECRET], "update"),
        ):
            for fail in (False, True):
                self.service.shutdown.reset_mock()
                self.service.sync_repository.side_effect = [
                    self.success, GitOperationError("git_timeout", "fetch", "middle") if fail else self.success, self.success,
                ]
                self.service.add_repository.side_effect = RepositoryOperationError(config_saved=True) if fail else None
                self.service.update_repository.side_effect = RepositoryOperationError(config_saved=True) if fail else None
                self.service.add_repository.return_value = self.repos[0]
                self.service.update_repository.return_value = {"repo": self.repos[0].to_dict(), "sync_result": self.success}
                with self.subTest(operation=operation, fail=fail), patch.object(sys, "argv", argv), patch("src.cli.main.MultiRepoRAGService", return_value=self.service):
                    def invoke():
                        try:
                            main()
                        except SystemExit as error:
                            self.service.shutdown.assert_called_once()
                            return error.code
                        return 0
                    self.assertEqual(self.capture(invoke)[0], 1 if fail else 0)
                    self.service.shutdown.assert_called_once()

    def test_help_exposes_local_only_without_service_creation(self):
        with patch.object(sys, "argv", ["main.py", "sync", "--help"]), patch("src.cli.main.MultiRepoRAGService") as create:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
                main()
            self.assertEqual(caught.exception.code, 0)
            self.assertIn("--local-only", out.getvalue())
            create.assert_not_called()

    def test_assignment_flags_forward_omission_selection_and_clearing(self):
        self.service.add_repository.return_value = self.repos[0]
        self.service.update_repository.return_value = {"repo": self.repos[0].to_dict(), "sync_result": None}
        for argv, operation, assignment in (
            (["main.py", "add", "first", "git@fixture.invalid:first", "--type", "git", "--no-sync", "--ssh-key", "key-a"],
             self.service.add_repository, {"ssh_key_id": "key-a"}),
            (["main.py", "update", "first", "--no-sync", "--ssh-key", "key-a"],
             self.service.update_repository, {"ssh_key_id": "key-a"}),
            (["main.py", "update", "first", "--no-sync", "--system-ssh"],
             self.service.update_repository, {"ssh_key_id": None}),
            (["main.py", "update", "first", "--no-sync"], self.service.update_repository, None),
        ):
            with patch.object(sys, "argv", argv), patch("src.cli.main.MultiRepoRAGService", return_value=self.service):
                self.assertEqual(self.capture(main)[0], None)
            self.assertEqual(operation.call_args.kwargs["assignment"], assignment)
        with patch.object(sys, "argv", ["main.py", "update", "first", "--ssh-key", "key-a", "--system-ssh"]), patch("src.cli.main.MultiRepoRAGService") as create:
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                main()
            self.assertEqual(caught.exception.code, 2)
            create.assert_not_called()
    def test_invalid_interactive_selection_and_catalog_errors_are_safe(self):
        self.args.repo_id, self.args.interactive = None, True
        for selection in ("not-a-number", "99", "-1"):
            with patch("builtins.input", return_value=selection):
                self.assertEqual(self.capture(lambda: cmd_sync(self.service, self.args))[0], 1)
        self.service.sync_repository.assert_not_called()
        self.service.list_repositories.side_effect = RuntimeError(SECRET)
        self.assertEqual(self.capture(lambda: cmd_sync(self.service, self.args))[0], 1)
        self.service.list_repositories.side_effect = None
        self.args.repo_id, self.args.interactive = "first", False
        self.service.resolve_repo_ids.side_effect = RuntimeError(SECRET)
        self.assertEqual(self.capture(lambda: cmd_sync(self.service, self.args))[0], 1)


class _FakeHTTPResponse:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def getcode(self):
        return self.status

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _make_http_error(url: str, code: int, body: dict) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg="Error",
        hdrs={},
        fp=io.BytesIO(json.dumps(body).encode("utf-8")),
    )


class TestCLIDaemonProxy(unittest.TestCase):
    def _run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        exit_code = 0
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                main()
            except SystemExit as exc:
                exit_code = exc.code if isinstance(exc.code, int) else 1
        return exit_code, out.getvalue(), err.getvalue()

    def test_proxy_list_delegates_over_loopback_http(self):
        with tempfile.TemporaryDirectory() as data_dir:
            lock = InstanceLock(data_dir)
            self.assertTrue(lock.acquire())
            try:
                lock.set_http_endpoint("127.0.0.1", 8765)
                calls = []

                def fake_urlopen(req, timeout=None):
                    calls.append((req.get_method(), req.full_url))
                    if req.full_url.endswith("/api/v1/models/status"):
                        return _FakeHTTPResponse(200, {"residency": "released"})
                    if req.full_url.endswith("/api/v1/repos"):
                        return _FakeHTTPResponse(
                            200,
                            {
                                "repositories": [
                                    {
                                        "repo_id": "auth-svc",
                                        "status": "ready",
                                        "total_files": 12,
                                        "total_chunks": 44,
                                        "total_symbols": 19,
                                        "url_or_path": "/repos/auth-svc",
                                    }
                                ]
                            },
                        )
                    raise AssertionError(f"Unexpected URL: {req.full_url}")

                with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                    code, out, err = self._run_cli(["main.py", "--data-dir", data_dir, "list"])

                self.assertEqual(code, 0, err)
                self.assertIn("Indexed Repositories (1):", out)
                self.assertIn("auth-svc", out)
                self.assertEqual(
                    calls,
                    [
                        ("GET", "http://127.0.0.1:8765/api/v1/models/status"),
                        ("GET", "http://127.0.0.1:8765/api/v1/repos"),
                    ],
                )
            finally:
                lock.release()

    def test_proxy_search_supports_ipv6_loopback_and_scope(self):
        with tempfile.TemporaryDirectory() as data_dir:
            lock = InstanceLock(data_dir)
            self.assertTrue(lock.acquire())
            try:
                lock.set_http_endpoint("::1", 8766)
                seen_payloads = []
                seen_urls = []

                def fake_urlopen(req, timeout=None):
                    seen_urls.append(req.full_url)
                    if req.full_url.endswith("/api/v1/models/status"):
                        return _FakeHTTPResponse(200, {"residency": "loaded"})
                    if req.full_url.endswith("/api/v1/search"):
                        seen_payloads.append(json.loads(req.data.decode("utf-8")))
                        return _FakeHTTPResponse(
                            200,
                            {
                                "query": "verify_token",
                                "scope": {
                                    "primary": ["auth-svc"],
                                    "expanded": [
                                        {"repo_id": "shared-lib", "direction": "downstream", "hops": 1}
                                    ],
                                    "all_repo_ids": ["auth-svc", "shared-lib"],
                                },
                                "results": [
                                    {
                                        "score": 0.9123,
                                        "repo_relation": "primary",
                                        "related_callers": [
                                            {"source_repo": "gateway", "source_symbol": "login_handler"}
                                        ],
                                        "chunk": {
                                            "repo_id": "auth-svc",
                                            "file_path": "src/jwt.py",
                                            "start_line": 10,
                                            "end_line": 20,
                                            "symbol_name": "verify_token",
                                            "raw_content": "def verify_token(tok):\n    return True",
                                        },
                                    }
                                ],
                            },
                        )
                    raise AssertionError(f"Unexpected URL: {req.full_url}")

                with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                    code, out, err = self._run_cli(
                        [
                            "main.py",
                            "--data-dir",
                            data_dir,
                            "search",
                            "verify_token",
                            "--repo",
                            "auth-svc",
                            "--expand",
                            "downstream",
                            "--top-k",
                            "5",
                        ]
                    )

                self.assertEqual(code, 0, err)
                self.assertEqual(
                    seen_urls,
                    [
                        "http://[::1]:8766/api/v1/models/status",
                        "http://[::1]:8766/api/v1/search",
                    ],
                )
                self.assertEqual(
                    seen_payloads[0],
                    {
                        "query": "verify_token",
                        "repo_ids": ["auth-svc"],
                        "groups": None,
                        "expand": "downstream",
                        "expand_depth": 1,
                        "top_k": 5,
                    },
                )
                self.assertIn("Resolved Scope:", out)
                self.assertIn("shared-lib (downstream, 1h)", out)
                self.assertIn("verify_token", out)
                self.assertIn("gateway:login_handler", out)
            finally:
                lock.release()

    def test_proxy_sync_and_unload_delegate_and_handle_errors(self):
        with tempfile.TemporaryDirectory() as data_dir:
            lock = InstanceLock(data_dir)
            self.assertTrue(lock.acquire())
            try:
                lock.set_http_endpoint("127.0.0.1", 8767)
                sync_bodies = []

                def fake_urlopen(req, timeout=None):
                    if req.full_url.endswith("/api/v1/models/status"):
                        return _FakeHTTPResponse(200, {"residency": "released"})
                    if req.full_url.endswith("/api/v1/repos"):
                        return _FakeHTTPResponse(
                            200,
                            {
                                "repositories": [
                                    {"repo_id": "first", "name": "first", "total_files": 5},
                                    {"repo_id": "second", "name": "second", "total_files": 3},
                                ]
                            },
                        )
                    if req.full_url.endswith("/api/v1/repos/first/sync"):
                        sync_bodies.append(json.loads(req.data.decode("utf-8")))
                        return _FakeHTTPResponse(
                            200,
                            {
                                "status": "indexed_local",
                                "added_files": 2,
                                "modified_files": 1,
                                "total_chunks": 10,
                                "total_symbols": 4,
                                "embedding_dimension": 64,
                                "elapsed_seconds": 0.2,
                            },
                        )
                    if req.full_url.endswith("/api/v1/repos/second/sync"):
                        raise _make_http_error(
                            req.full_url,
                            504,
                            {"code": "git_timeout", "phase": "fetch", "error": "timeout"},
                        )
                    if req.full_url.endswith("/api/v1/models/unload"):
                        return _FakeHTTPResponse(
                            200, {"success": True, "unloaded": {"embedding_unloaded": True, "busy": False}}
                        )
                    raise AssertionError(f"Unexpected URL: {req.full_url}")

                with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                    code_single, out_single, err_single = self._run_cli(
                        ["main.py", "--data-dir", data_dir, "sync", "first", "--local-only", "--force"]
                    )
                    code_all, out_all, err_all = self._run_cli(
                        ["main.py", "--data-dir", data_dir, "sync", "--all"]
                    )
                    code_unload, out_unload, err_unload = self._run_cli(
                        ["main.py", "--data-dir", data_dir, "unload"]
                    )

                self.assertEqual(code_single, 0, err_single)
                self.assertEqual(sync_bodies[0], {"force": True, "local_only": True})
                self.assertIn("Checkout Indexed (no remote update): first", out_single)
                self.assertIn("1 succeeded, 0 failed", out_single)

                self.assertEqual(code_all, 1)
                self.assertIn("1 succeeded, 1 failed", out_all)
                self.assertIn("git_timeout", err_all)

                self.assertEqual(code_unload, 0, err_unload)
                self.assertIn("Model unload complete", out_unload)

                # Verify 409 busy unload path
                def fake_busy(req, timeout=None):
                    if req.full_url.endswith("/api/v1/models/status"):
                        return _FakeHTTPResponse(200, {"residency": "loaded"})
                    if req.full_url.endswith("/api/v1/models/unload"):
                        raise _make_http_error(
                            req.full_url,
                            409,
                            {"success": False, "busy": True, "active_operations": 2},
                        )
                    raise AssertionError(f"Unexpected URL: {req.full_url}")

                with patch("urllib.request.urlopen", side_effect=fake_busy):
                    code_busy, out_busy, _ = self._run_cli(
                        ["main.py", "--data-dir", data_dir, "unload"]
                    )
                self.assertEqual(code_busy, 0)
                self.assertIn("Embedding model is busy (2 operation(s) in flight)", out_busy)
            finally:
                lock.release()

    def test_unreachable_stale_non_loopback_and_non_proxy_commands_fail_with_lock_error(self):
        with tempfile.TemporaryDirectory() as data_dir:
            lock = InstanceLock(data_dir)
            self.assertTrue(lock.acquire())
            try:
                # 1. No HTTP endpoint recorded -> no urlopen call, exit 1 with InstanceLockError
                with patch("urllib.request.urlopen") as mock_open:
                    code, out, _ = self._run_cli(["main.py", "--data-dir", data_dir, "list"])
                self.assertEqual(code, 1)
                self.assertIn("already owns the data directory", out)
                mock_open.assert_not_called()

                # 2. Non-loopback host -> rejected without urlopen call
                for bad_host in ("0.0.0.0", "::", "192.168.1.42"):
                    lock.set_http_endpoint(bad_host, 8765)
                    with patch("urllib.request.urlopen") as mock_open:
                        code, out, _ = self._run_cli(["main.py", "--data-dir", data_dir, "list"])
                    self.assertEqual(code, 1)
                    self.assertIn("already owns the data directory", out)
                    mock_open.assert_not_called()

                # 3. Unreachable loopback daemon -> falls back to InstanceLockError
                lock.set_http_endpoint("127.0.0.1", 8765)
                with patch(
                    "urllib.request.urlopen",
                    side_effect=urllib.error.URLError("Connection refused"),
                ):
                    code, out, _ = self._run_cli(["main.py", "--data-dir", data_dir, "search", "foo"])
                self.assertEqual(code, 1)
                self.assertIn("already owns the data directory", out)

                # 4. Non-200 status probe -> falls back to InstanceLockError
                with patch(
                    "urllib.request.urlopen",
                    side_effect=_make_http_error(
                        "http://127.0.0.1:8765/api/v1/models/status", 503, {"error": "down"}
                    ),
                ):
                    code, out, _ = self._run_cli(["main.py", "--data-dir", data_dir, "unload"])
                self.assertEqual(code, 1)
                self.assertIn("already owns the data directory", out)

                # 5. serve and mcp MUST preserve single-instance enforcement even when daemon is live
                for non_proxy_argv in (
                    ["main.py", "--data-dir", data_dir, "serve"],
                    ["main.py", "--data-dir", data_dir, "mcp"],
                    ["main.py", "--data-dir", data_dir, "group", "list"],
                ):
                    with patch("urllib.request.urlopen") as mock_open:
                        code, out, _ = self._run_cli(non_proxy_argv)
                    self.assertEqual(code, 1)
                    self.assertIn("already owns the data directory", out)
                    mock_open.assert_not_called()
            finally:
                lock.release()


if __name__ == "__main__":
    unittest.main()
