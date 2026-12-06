import contextlib
import errno
import inspect
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.cli.main import (
    check_and_ensure_embedding_engine,
    cmd_cleanup,
    cmd_serve,
    cmd_unload,
    main,
)
from src.cli.runtime_startup import (
    ManagedRuntimeProcess,
    OMLX_APP_CLI_PATH,
    probe_local_runtimes,
    resolve_startup_runtime,
    should_run_interactive_selector,
)
from src.indexer.embeddings import (
    AdvancedSubwordNeuralEngine,
    OMLXEmbeddingEngine,
    OllamaEmbeddingEngine,
)
from src.indexer.index_meta import IndexProvenanceStore
from src.server.api import (
    DEFAULT_SERVER_PORT,
    resolve_server_port,
    start_server,
)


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


class TestServerPortAndConflict(unittest.TestCase):
    def test_default_port_is_8001_and_rag_port_precedence(self):
        self.assertEqual(DEFAULT_SERVER_PORT, 8001)
        self.assertEqual(
            inspect.signature(start_server).parameters["port"].default,
            8001,
        )

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_server_port(), 8001)
            self.assertEqual(resolve_server_port(8020), 8020)

        with patch.dict(os.environ, {"RAG_PORT": "   "}, clear=True):
            self.assertEqual(resolve_server_port(), 8001)

        with patch.dict(os.environ, {"RAG_PORT": "8010"}, clear=True):
            self.assertEqual(resolve_server_port(), 8010)
            self.assertEqual(resolve_server_port(8020), 8020)

    def test_invalid_ports_raise_value_error(self):
        for bad in ("0", "-1", "65536", "not-an-int"):
            with patch.dict(os.environ, {"RAG_PORT": bad}, clear=True):
                with self.assertRaises(ValueError) as ctx:
                    resolve_server_port()
                self.assertIn("RAG_PORT", str(ctx.exception))
                self.assertIn("1..65535", str(ctx.exception))

        for bad_cli in (0, -5, 70000, True):
            with self.assertRaises(ValueError):
                resolve_server_port(bad_cli)

        self.assertEqual(resolve_server_port(0, allow_zero=True), 0)
        with patch.dict(os.environ, {"RAG_PORT": "0"}, clear=True):
            with self.assertRaises(ValueError):
                resolve_server_port(None, allow_zero=True)

    def test_start_server_bind_conflict_fails_fast_without_incrementing(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        occupied_port = sock.getsockname()[1]

        service = MagicMock()
        service.repo_manager.has_ssh_keys.return_value = False

        try:
            with self.assertRaises(OSError) as ctx:
                start_server(
                    service,
                    host="127.0.0.1",
                    port=occupied_port,
                    web_dir=Path(tempfile.gettempdir()),
                )
            msg = str(ctx.exception)
            self.assertIn(f"127.0.0.1:{occupied_port}", msg)
            self.assertIn("--port", msg)
            self.assertIn("RAG_PORT", msg)
            self.assertNotIn(str(occupied_port + 1), msg)
        finally:
            sock.close()

    def test_cmd_serve_exits_nonzero_on_port_conflict_and_invalid_rag_port(self):
        service = MagicMock()
        service.repo_manager.has_ssh_keys.return_value = False
        service.embedding_engine = AdvancedSubwordNeuralEngine(dim=384)
        service.embedding_provider = "offline"
        service.embedding_runtime_state.return_value = {"policy": {"mode": "on_demand"}}
        service.get_stale_repo_ids.return_value = []

        args = SimpleNamespace(
            host="127.0.0.1",
            port=None,
            mcp_token=None,
            auto_pull=False,
        )

        with patch.dict(os.environ, {"RAG_PORT": "bad"}, clear=True):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = cmd_serve(service, args)
            self.assertEqual(code, 1)
            self.assertIn("RAG_PORT", err.getvalue())

        err_msg = (
            "Cannot bind HTTP server on 127.0.0.1:8001: port 8001 is already in use. "
            "Choose a different port with `--port <port>` or `RAG_PORT=<port>`."
        )
        with patch.dict(os.environ, {}, clear=True), patch(
            "src.cli.main.start_server",
            side_effect=OSError(errno.EADDRINUSE, err_msg),
        ) as mock_start:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cmd_serve(service, args)
            self.assertEqual(code, 1)
            self.assertEqual(mock_start.call_args.kwargs["port"], 8001)
            self.assertIn("8001", err.getvalue())
            self.assertIn("--port", err.getvalue())
            self.assertIn("RAG_PORT", err.getvalue())


class TestRuntimeSelectorGuardAndProbing(unittest.TestCase):
    def test_should_run_interactive_selector_rules(self):
        self.assertTrue(
            should_run_interactive_selector(
                command="serve",
                stdin_isatty=True,
                stdout_isatty=True,
                explicit_provider=None,
                non_interactive=False,
                env={},
            )
        )
        self.assertTrue(
            should_run_interactive_selector(
                command="serve",
                stdin_isatty=True,
                stdout_isatty=True,
                explicit_provider=None,
                non_interactive=False,
                env={"EMBEDDING_PROVIDER": "   "},
            )
        )

        disallowed_cases = [
            ("mcp", True, True, None, False, {}),
            ("search", True, True, None, False, {}),
            ("serve", False, True, None, False, {}),
            ("serve", True, False, None, False, {}),
            ("serve", True, True, "omlx", False, {}),
            ("serve", True, True, "ollama", False, {}),
            ("serve", True, True, None, True, {}),
            ("serve", True, True, None, False, {"EMBEDDING_PROVIDER": "offline"}),
        ]
        for case in disallowed_cases:
            with self.subTest(case=case):
                self.assertFalse(should_run_interactive_selector(*case))

    def test_probe_local_runtimes_extracts_models_auth_and_binaries(self):
        seen_requests = []

        def fake_urlopen(req, timeout=None):
            seen_requests.append((req.full_url, dict(req.headers), timeout))
            if req.full_url == "http://127.0.0.1:8000/v1/models":
                return _FakeHTTPResponse(
                    200,
                    {"data": [{"id": "Qwen3-Embedding-0.6B"}, {"id": "Qwen3-Reranker-0.6B"}]},
                )
            if req.full_url == "http://localhost:11434/api/tags":
                return _FakeHTTPResponse(
                    200,
                    {"models": [{"name": "qwen3-embedding:0.6b"}]},
                )
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch.dict(os.environ, {}, clear=True), patch(
            "urllib.request.urlopen", side_effect=fake_urlopen
        ), patch(
            "shutil.which",
            side_effect=lambda name: "/opt/homebrew/bin/omlx" if name == "omlx" else "/usr/local/bin/ollama",
        ):
            res = probe_local_runtimes(omlx_api_key="secret-tok", timeout=5.0)

        self.assertTrue(res["omlx"]["online"])
        self.assertEqual(res["omlx"]["base_url"], "http://127.0.0.1:8000/v1")
        self.assertEqual(
            res["omlx"]["models"], ["Qwen3-Embedding-0.6B", "Qwen3-Reranker-0.6B"]
        )
        self.assertEqual(res["omlx"]["binary"], "/opt/homebrew/bin/omlx")
        self.assertTrue(res["ollama"]["online"])
        self.assertEqual(res["ollama"]["host"], "http://localhost:11434")
        self.assertEqual(res["ollama"]["models"], ["qwen3-embedding:0.6b"])
        self.assertEqual(res["ollama"]["binary"], "/usr/local/bin/ollama")

        self.assertEqual(len(seen_requests), 2)
        self.assertEqual(seen_requests[0][1].get("Authorization"), "Bearer secret-tok")
        self.assertLessEqual(seen_requests[0][2], 1.0)
        self.assertLessEqual(seen_requests[1][2], 1.0)

    def test_probe_local_runtimes_app_fallback_and_offline_handling(self):
        with patch.dict(os.environ, {}, clear=True), patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError("connection refused"),
        ), patch("shutil.which", return_value=None), patch(
            "os.path.isfile", side_effect=lambda p: p == OMLX_APP_CLI_PATH
        ), patch("os.access", side_effect=lambda p, m: p == OMLX_APP_CLI_PATH):
            res = probe_local_runtimes(omlx_host="127.0.0.1:8080")

        self.assertFalse(res["omlx"]["online"])
        self.assertEqual(res["omlx"]["base_url"], "http://127.0.0.1:8080/v1")
        self.assertEqual(res["omlx"]["models"], [])
        self.assertEqual(res["omlx"]["binary"], OMLX_APP_CLI_PATH)
        self.assertFalse(res["ollama"]["online"])
        self.assertIsNone(res["ollama"]["binary"])


class TestManagedRuntimeProcess(unittest.TestCase):
    def test_start_polls_until_ready_and_stop_cleans_owned_process(self):
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        attempts = {"count": 0}

        def fake_urlopen(req, timeout=None):
            attempts["count"] += 1
            if attempts["count"] < 2:
                raise urllib.error.URLError("not ready yet")
            return _FakeHTTPResponse(200, {"data": [{"id": "Qwen3-Embedding-0.6B"}]})

        mgr = ManagedRuntimeProcess(
            binary="/usr/local/bin/omlx",
            base_url="http://127.0.0.1:8123",
            probe_interval=0.01,
        )
        with patch("subprocess.Popen", return_value=fake_proc) as popen, patch(
            "urllib.request.urlopen", side_effect=fake_urlopen
        ):
            ok = mgr.start(timeout=2.0)

        self.assertTrue(ok)
        self.assertTrue(mgr.owned_by_us)
        self.assertEqual(mgr.command, ["/usr/local/bin/omlx", "serve", "--port", "8123"])
        self.assertEqual(popen.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertGreaterEqual(attempts["count"], 2)

        # Force kill fallback on wait timeout
        fake_proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="omlx", timeout=5.0), None]
        mgr.stop()
        fake_proc.terminate.assert_called_once()
        fake_proc.kill.assert_called_once()
        self.assertFalse(mgr.owned_by_us)
        self.assertIsNone(mgr.process)

    def test_early_exit_fails_fast_and_unowned_process_never_stopped(self):
        dead_proc = MagicMock()
        dead_proc.poll.return_value = 1
        dead_proc.returncode = 1

        mgr = ManagedRuntimeProcess(
            binary="/usr/local/bin/omlx",
            base_url="http://127.0.0.1:8000",
            probe_interval=0.25,
        )
        with patch("subprocess.Popen", return_value=dead_proc), patch(
            "urllib.request.urlopen"
        ) as urlopen:
            ok = mgr.start(timeout=15.0)

        self.assertFalse(ok)
        self.assertFalse(mgr.owned_by_us)
        self.assertIsNone(mgr.process)
        urlopen.assert_not_called()

        # External process not owned by us must never be terminated
        external_proc = MagicMock()
        mgr.process = external_proc
        mgr.owned_by_us = False
        mgr.stop()
        external_proc.terminate.assert_not_called()
        external_proc.kill.assert_not_called()

    def test_start_timeout_terminates_spawned_child(self):
        slow_proc = MagicMock()
        slow_proc.poll.return_value = None

        mgr = ManagedRuntimeProcess(
            binary="/usr/local/bin/omlx",
            base_url="http://127.0.0.1:8000",
            probe_interval=0.01,
        )
        with patch("subprocess.Popen", return_value=slow_proc), patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError("still booting"),
        ):
            ok = mgr.start(timeout=0.05)

        self.assertFalse(ok)
        self.assertFalse(mgr.owned_by_us)
        self.assertIsNone(mgr.process)
        slow_proc.terminate.assert_called_once()


class TestResolveStartupRuntime(unittest.TestCase):
    def _base_args(self, **overrides):
        defaults = {
            "command": "serve",
            "embedding_provider": None,
            "embedding_model": None,
            "omlx_host": None,
            "ollama_host": None,
            "omlx_api_key": None,
            "non_interactive": False,
            "auto_start_runtime": False,
        }
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def test_interactive_omlx_with_provenance_warning_and_model_choice(self):
        with tempfile.TemporaryDirectory() as data_dir:
            IndexProvenanceStore(data_dir).record(
                "repo-a", "ollama", "qwen3-embedding:0.6b", 1024
            )
            probe_data = {
                "omlx": {
                    "online": True,
                    "base_url": "http://127.0.0.1:8000/v1",
                    "models": ["custom-embed", "Qwen3-Embedding-0.6B"],
                    "binary": "/usr/local/bin/omlx",
                },
                "ollama": {
                    "online": True,
                    "host": "http://localhost:11434",
                    "models": ["qwen3-embedding:0.6b"],
                    "binary": "/usr/local/bin/ollama",
                },
            }
            lines = []
            inputs = iter(["1", "1"])

            with patch(
                "src.cli.runtime_startup.probe_local_runtimes",
                return_value=probe_data,
            ):
                res = resolve_startup_runtime(
                    self._base_args(),
                    data_dir=data_dir,
                    env={},
                    input_fn=lambda _: next(inputs),
                    output_fn=lines.append,
                    stdin_isatty=True,
                    stdout_isatty=True,
                )

            self.assertEqual(res["provider"], "omlx")
            self.assertEqual(res["model"], "custom-embed")
            self.assertIsNone(res["managed_process"])
            joined = "\n".join(lines)
            self.assertIn("ollama/qwen3-embedding:0.6b", joined)
            self.assertIn("Provenance warning", joined)
            self.assertIn("re-embedding", joined)

    def test_interactive_autostart_omlx_and_eof_cancellation(self):
        with tempfile.TemporaryDirectory() as data_dir:
            stopped_probe = {
                "omlx": {
                    "online": False,
                    "base_url": "http://127.0.0.1:8000/v1",
                    "models": [],
                    "binary": "/usr/local/bin/omlx",
                },
                "ollama": {
                    "online": False,
                    "host": "http://localhost:11434",
                    "models": [],
                    "binary": None,
                },
            }
            ready_probe = {
                "omlx": {
                    "online": True,
                    "base_url": "http://127.0.0.1:8000/v1",
                    "models": ["Qwen3-Embedding-0.6B", "Qwen3-Embedding-4B"],
                    "binary": "/usr/local/bin/omlx",
                },
                "ollama": stopped_probe["ollama"],
            }
            lines = []
            inputs = iter(["1", ""])

            with patch(
                "src.cli.runtime_startup.probe_local_runtimes",
                side_effect=[stopped_probe, ready_probe],
            ), patch.object(
                ManagedRuntimeProcess, "start", return_value=True
            ) as mock_start:
                res = resolve_startup_runtime(
                    self._base_args(),
                    data_dir=data_dir,
                    env={},
                    input_fn=lambda _: next(inputs),
                    output_fn=lines.append,
                    stdin_isatty=True,
                    stdout_isatty=True,
                )

            mock_start.assert_called_once_with(timeout=15.0)
            self.assertEqual(res["provider"], "omlx")
            self.assertEqual(res["model"], "Qwen3-Embedding-0.6B")
            self.assertIsInstance(res["managed_process"], ManagedRuntimeProcess)

            # EOFError cancels cleanly without crashing
            with patch(
                "src.cli.runtime_startup.probe_local_runtimes",
                return_value=stopped_probe,
            ), self.assertRaises(SystemExit) as caught:
                resolve_startup_runtime(
                    self._base_args(),
                    data_dir=data_dir,
                    env={},
                    input_fn=MagicMock(side_effect=EOFError),
                    output_fn=lines.append,
                    stdin_isatty=True,
                    stdout_isatty=True,
                )
            self.assertEqual(caught.exception.code, 1)

    def test_mcp_and_non_interactive_never_prompt(self):
        with tempfile.TemporaryDirectory() as data_dir:
            input_mock = MagicMock(side_effect=AssertionError("must not prompt"))
            output_mock = MagicMock(side_effect=AssertionError("must not output"))

            res_mcp = resolve_startup_runtime(
                self._base_args(command="mcp"),
                data_dir=data_dir,
                env={"EMBEDDING_PROVIDER": "omlx", "AUTO_START_RUNTIME": "1"},
                input_fn=input_mock,
                output_fn=output_mock,
                stdin_isatty=True,
                stdout_isatty=True,
            )
            self.assertEqual(res_mcp["provider"], "omlx")
            self.assertIsNone(res_mcp["managed_process"])
            input_mock.assert_not_called()
            output_mock.assert_not_called()

            # Non-interactive serve with AUTO_START_RUNTIME=1 starts oMLX headlessly
            stopped_probe = {
                "omlx": {
                    "online": False,
                    "base_url": "http://127.0.0.1:8000/v1",
                    "models": [],
                    "binary": "/usr/local/bin/omlx",
                },
                "ollama": {
                    "online": False,
                    "host": "http://localhost:11434",
                    "models": [],
                    "binary": None,
                },
            }
            lines = []
            with patch(
                "src.cli.runtime_startup.probe_local_runtimes",
                return_value=stopped_probe,
            ), patch.object(ManagedRuntimeProcess, "start", return_value=True):
                res_headless = resolve_startup_runtime(
                    self._base_args(
                        command="serve",
                        embedding_provider="omlx",
                        non_interactive=True,
                    ),
                    data_dir=data_dir,
                    env={"AUTO_START_RUNTIME": "1"},
                    input_fn=input_mock,
                    output_fn=lines.append,
                    stdin_isatty=False,
                    stdout_isatty=False,
                )
            self.assertEqual(res_headless["provider"], "omlx")
            self.assertIsInstance(res_headless["managed_process"], ManagedRuntimeProcess)
            input_mock.assert_not_called()


class TestCLIRuntimeFlagsAndCleanup(unittest.TestCase):
    def _run_cli(self, argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        patch_env = patch.dict(os.environ, env, clear=True) if env is not None else contextlib.nullcontext()
        with patch_env, patch.object(sys, "argv", argv), contextlib.redirect_stdout(
            out
        ), contextlib.redirect_stderr(err):
            try:
                main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_omitted_embedding_provider_honors_env_var(self):
        fake_service = MagicMock()
        fake_service.list_repositories.return_value = []

        for expected_provider in ("omlx", "offline"):
            with patch("src.cli.main.MultiRepoRAGService", return_value=fake_service) as svc_cls:
                code, out, err = self._run_cli(
                    ["main.py", "list"],
                    env={"EMBEDDING_PROVIDER": expected_provider},
                )
            self.assertEqual(code, 0, err)
            self.assertEqual(
                svc_cls.call_args.kwargs["embedding_provider"], expected_provider
            )
            self.assertIn("No repositories registered.", out)

    def test_mcp_command_never_runs_selector_or_writes_stdout(self):
        fake_service = MagicMock()
        fake_service.data_dir = "/tmp/rag-mcp-test"

        with patch("src.cli.main.MultiRepoRAGService", return_value=fake_service) as svc_cls, patch(
            "src.cli.main.resolve_startup_runtime",
            side_effect=AssertionError("mcp must not invoke resolve_startup_runtime"),
        ), patch("src.cli.main.run_mcp_server") as run_mcp:
            code, out, err = self._run_cli(
                ["main.py", "--embedding-provider", "omlx", "--reranker-provider", "onnx", "mcp"],
                env={},
            )

        self.assertEqual(code, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(svc_cls.call_args.kwargs["embedding_provider"], "omlx")
        self.assertEqual(svc_cls.call_args.kwargs["reranker_provider"], "onnx")
        run_mcp.assert_called_once_with(data_dir="/tmp/rag-mcp-test")
        fake_service.shutdown.assert_called_once()

    def test_serve_stops_managed_process_in_finally_on_bind_error(self):
        fake_service = MagicMock()
        fake_service.embedding_engine = AdvancedSubwordNeuralEngine(dim=384)
        fake_service.embedding_provider = "omlx"
        fake_service.embedding_runtime_state.return_value = {"policy": {"mode": "on_demand"}}
        fake_service.get_stale_repo_ids.return_value = []

        managed = MagicMock(spec=ManagedRuntimeProcess)
        startup_res = {
            "provider": "omlx",
            "model": "Qwen3-Embedding-0.6B",
            "omlx_host": "http://127.0.0.1:8000",
            "ollama_host": None,
            "managed_process": managed,
        }

        with patch("src.cli.main.resolve_startup_runtime", return_value=startup_res) as mock_startup, patch(
            "src.cli.main.MultiRepoRAGService", return_value=fake_service
        ) as svc_cls, patch(
            "src.cli.main.start_server",
            side_effect=OSError(errno.EADDRINUSE, "port 8001 is already in use (--port / RAG_PORT)"),
        ) as mock_start:
            code, _, err = self._run_cli(
                [
                    "main.py",
                    "--omlx-host",
                    "http://127.0.0.1:8000",
                    "--omlx-api-key",
                    "k1",
                    "serve",
                    "--non-interactive",
                ],
                env={},
            )

        self.assertEqual(code, 1)
        self.assertTrue(mock_startup.call_args.args[0].non_interactive)
        self.assertEqual(mock_start.call_args.kwargs["port"], 8001)
        self.assertEqual(svc_cls.call_args.kwargs["omlx_host"], "http://127.0.0.1:8000")
        self.assertEqual(svc_cls.call_args.kwargs["omlx_api_key"], "k1")
        self.assertIn("8001", err)
        fake_service.shutdown.assert_called_once()
        managed.stop.assert_called_once()

        # Global --non-interactive before subcommand is not overwritten by serve subparser
        with patch("src.cli.main.resolve_startup_runtime", return_value=startup_res) as mock_startup, patch(
            "src.cli.main.MultiRepoRAGService", return_value=fake_service
        ), patch("src.cli.main.start_server", return_value=None):
            code, _, err = self._run_cli(
                ["main.py", "--non-interactive", "serve"],
                env={},
            )
        self.assertEqual(code, 0, err)
        self.assertTrue(mock_startup.call_args.args[0].non_interactive)

    def test_check_and_ensure_and_unload_messages_for_all_runtimes(self):
        # 1. oMLX ready
        omlx_engine = OMLXEmbeddingEngine(base_url="http://127.0.0.1:8000")
        svc = MagicMock(embedding_engine=omlx_engine, embedding_provider="omlx")
        with patch.object(
            omlx_engine,
            "ensure_model_ready",
            return_value={"ok": True, "dimension": 1024},
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                check_and_ensure_embedding_engine(svc)
        self.assertIn("oMLX Embedding Model Ready", out.getvalue())
        self.assertIn("dim=1024", out.getvalue())

        # 2. oMLX offline
        with patch.object(
            omlx_engine, "ensure_model_ready", return_value={"ok": False}
        ), patch.object(omlx_engine, "is_server_online", return_value=False):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                check_and_ensure_embedding_engine(svc)
        self.assertIn("oMLX Connection Notice", out.getvalue())

        # 3. Offline CPU encoder without Ollama text
        offline_engine = AdvancedSubwordNeuralEngine(dim=384)
        svc_off = MagicMock(embedding_engine=offline_engine, embedding_provider="offline")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            check_and_ensure_embedding_engine(svc_off)
        self.assertIn("Offline CPU Encoder Ready", out.getvalue())
        self.assertNotIn("Ollama", out.getvalue())

        # 4. Ollama ready still works
        ollama_engine = OllamaEmbeddingEngine()
        svc_ol = MagicMock(embedding_engine=ollama_engine, embedding_provider="ollama")
        with patch.object(
            ollama_engine,
            "ensure_model_ready",
            return_value={"ok": True, "dimension": 1024},
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                check_and_ensure_embedding_engine(svc_ol)
        self.assertIn("Ollama Embedding Model Ready", out.getvalue())

        # 5. cmd_unload does not hardcode Ollama when provider is omlx/offline
        svc.unload_models.return_value = {"embedding_unloaded": True, "busy": False}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cmd_unload(svc, SimpleNamespace())
        self.assertIn("omlx", out.getvalue())
        self.assertNotIn("Ollama", out.getvalue())

    def test_cleanup_subcommand_and_dry_run_formatting(self):
        fake_service = MagicMock()
        fake_service.cleanup_legacy_artifacts.return_value = {
            "dry_run": True,
            "candidates": [
                {"path": "/tmp/data/vectors.db", "size_bytes": 2 * 1024 * 1024},
                {"path": "/tmp/data/lexical.db", "size_bytes": 512 * 1024},
            ],
            "removed": [],
            "reclaimed_bytes": (2 * 1024 * 1024) + (512 * 1024),
        }

        with patch("src.cli.main.MultiRepoRAGService", return_value=fake_service):
            code, out, err = self._run_cli(["main.py", "cleanup", "--dry-run"], env={})
        self.assertEqual(code, 0, err)
        fake_service.cleanup_legacy_artifacts.assert_called_once_with(dry_run=True)
        self.assertIn("Dry run", out)
        self.assertIn("2.50 MB", out)
        self.assertIn("/tmp/data/vectors.db", out)
        self.assertIn("/tmp/data/lexical.db", out)

        fake_service.cleanup_legacy_artifacts.reset_mock()
        fake_service.cleanup_legacy_artifacts.return_value = {
            "dry_run": False,
            "candidates": [],
            "removed": [{"path": "/tmp/data/vectors.db", "size_bytes": 2048}],
            "reclaimed_bytes": 2048,
        }
        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            code = cmd_cleanup(fake_service, SimpleNamespace(dry_run=False))
        self.assertEqual(code, 0)
        self.assertIn("Removed 1 orphaned legacy v1 artifact", out_buf.getvalue())
        self.assertIn("2.00 KB", out_buf.getvalue())

        fake_service.cleanup_legacy_artifacts.return_value = {
            "dry_run": False,
            "candidates": [],
            "removed": [],
            "reclaimed_bytes": 0,
        }
        out_empty = io.StringIO()
        with contextlib.redirect_stdout(out_empty):
            code = cmd_cleanup(fake_service, SimpleNamespace(dry_run=False))
        self.assertEqual(code, 0)
        self.assertIn("No orphaned legacy v1 artifacts found", out_empty.getvalue())

    def test_cleanup_cli_real_disk_dry_run_preserves_files_then_removes(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            vec_conn = sqlite3.connect(str(root / "vectors_v2.db"))
            try:
                vec_conn.execute("CREATE TABLE chunks_meta (chunk_id TEXT PRIMARY KEY)")
                vec_conn.execute("CREATE TABLE chunk_vectors (chunk_id TEXT PRIMARY KEY)")
                vec_conn.commit()
            finally:
                vec_conn.close()
            lex_conn = sqlite3.connect(str(root / "bm25f_v2.db"))
            try:
                lex_conn.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(body_tokens)")
                lex_conn.execute("CREATE TABLE fts_chunk_map (chunk_id TEXT PRIMARY KEY)")
                lex_conn.commit()
            finally:
                lex_conn.close()
            (root / "catalog.db").write_bytes(b"active")
            (root / "vectors.db").write_bytes(b"v" * 2048)
            (root / "lexical.db").write_bytes(b"l" * 1024)

            code_dry, out_dry, err_dry = self._run_cli(
                ["main.py", "--data-dir", tmpdir, "cleanup", "--dry-run"], env={}
            )
            self.assertEqual(code_dry, 0, err_dry)
            self.assertIn("Dry run", out_dry)
            self.assertIn("3.00 KB", out_dry)
            self.assertTrue((root / "vectors.db").exists())
            self.assertTrue((root / "lexical.db").exists())

            code_real, out_real, err_real = self._run_cli(
                ["main.py", "--data-dir", tmpdir, "cleanup"], env={}
            )
            self.assertEqual(code_real, 0, err_real)
            self.assertIn("Removed 2 orphaned legacy v1 artifact(s)", out_real)
            self.assertIn("3.00 KB", out_real)
            self.assertFalse((root / "vectors.db").exists())
            self.assertFalse((root / "lexical.db").exists())
            for active in ("vectors_v2.db", "bm25f_v2.db", "catalog.db"):
                self.assertTrue((root / active).exists())


if __name__ == "__main__":
    unittest.main()
