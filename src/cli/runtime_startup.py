"""
Pre-startup local runtime probing, interactive TTY runtime/model selection,
and managed oMLX child process lifecycle for the Code RAG CLI.
"""

import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from ..indexer.embeddings import normalize_omlx_base_url
from ..indexer.index_meta import IndexProvenanceStore
from ..service import resolve_data_dir
from .runtime_prompts import (
    _format_provenance_lines,
    _maybe_prompt_model,
    _prompt_provider_choice,
    _warn_if_provenance_differs,
)

logger = logging.getLogger("rag.cli.runtime_startup")

OMLX_APP_CLI_PATH = "/Applications/oMLX.app/Contents/MacOS/omlx-cli"
_MAX_PROBE_TIMEOUT = 1.0


def _normalize_ollama_host(
    host: Optional[str] = None, env: Optional[Mapping[str, str]] = None
) -> str:
    """Resolve and normalize an Ollama base URL."""
    env_map = os.environ if env is None else env
    raw: Optional[str] = None
    for candidate in (host, env_map.get("OLLAMA_HOST")):
        if isinstance(candidate, str) and candidate.strip():
            raw = candidate.strip()
            break
    if raw is None:
        raw = "http://localhost:11434"
    if "://" not in raw:
        raw = f"http://{raw}"
    return raw.rstrip("/")


def _normalize_omlx_with_env(
    host: Optional[str] = None, env: Optional[Mapping[str, str]] = None
) -> str:
    """Resolve oMLX base URL honoring an explicit env mapping before os.environ."""
    if isinstance(host, str) and host.strip():
        return normalize_omlx_base_url(host)
    if env is not None:
        for key in ("OMLX_HOST", "OMLX_BASE_URL"):
            candidate = env.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return normalize_omlx_base_url(candidate)
        return "http://127.0.0.1:8000/v1"
    return normalize_omlx_base_url(None)


def _fetch_json_get(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = _MAX_PROBE_TIMEOUT,
) -> Optional[Dict[str, Any]]:
    """Perform a short-timeout HTTP GET and return parsed JSON object or None."""
    bounded_timeout = min(max(float(timeout), 0.05), _MAX_PROBE_TIMEOUT)
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    if urllib.parse.urlsplit(req.full_url).scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {req.full_url}")
    try:
        with urllib.request.urlopen(req, timeout=bounded_timeout) as resp:  # nosec B310  # http/https scheme validated
            status = getattr(resp, "status", 200)
            if isinstance(status, int) and status != 200:
                return None
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _extract_omlx_models(data: Dict[str, Any]) -> List[str]:
    models = data.get("data", [])
    if not isinstance(models, list):
        return []
    result: List[str] = []
    for item in models:
        if isinstance(item, dict):
            mid = item.get("id") or item.get("name")
            if isinstance(mid, str) and mid.strip():
                result.append(mid.strip())
    return result


def _extract_ollama_models(data: Dict[str, Any]) -> List[str]:
    models = data.get("models", [])
    if not isinstance(models, list):
        return []
    result: List[str] = []
    for item in models:
        if isinstance(item, dict):
            name = item.get("name") or item.get("model")
            if isinstance(name, str) and name.strip():
                result.append(name.strip())
    return result


def _discover_omlx_binary() -> Optional[str]:
    found = shutil.which("omlx")
    if found:
        return found
    if os.path.isfile(OMLX_APP_CLI_PATH) and os.access(OMLX_APP_CLI_PATH, os.X_OK):
        return OMLX_APP_CLI_PATH
    return None


def probe_local_runtimes(
    omlx_host: Optional[str] = None,
    ollama_host: Optional[str] = None,
    omlx_api_key: Optional[str] = None,
    timeout: float = 1.0,
) -> Dict[str, Any]:
    """
    Fast loopback probing for local oMLX and Ollama runtimes plus CLI binary discovery.
    """
    omlx_base = normalize_omlx_base_url(omlx_host)
    raw_key = (
        omlx_api_key if omlx_api_key is not None else os.environ.get("OMLX_API_KEY")
    )
    api_key = raw_key.strip() if isinstance(raw_key, str) and raw_key.strip() else None
    omlx_headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    omlx_payload = _fetch_json_get(
        f"{omlx_base}/models", headers=omlx_headers, timeout=timeout
    )
    omlx_online = omlx_payload is not None
    omlx_models = _extract_omlx_models(omlx_payload) if omlx_payload is not None else []

    ollama_base = _normalize_ollama_host(ollama_host)
    ollama_payload = _fetch_json_get(f"{ollama_base}/api/tags", timeout=timeout)
    ollama_online = ollama_payload is not None
    ollama_models = (
        _extract_ollama_models(ollama_payload) if ollama_payload is not None else []
    )

    return {
        "omlx": {
            "online": omlx_online,
            "base_url": omlx_base,
            "models": omlx_models,
            "binary": _discover_omlx_binary(),
        },
        "ollama": {
            "online": ollama_online,
            "host": ollama_base,
            "models": ollama_models,
            "binary": shutil.which("ollama"),
        },
    }


def should_run_interactive_selector(
    command: Optional[str],
    stdin_isatty: bool,
    stdout_isatty: bool,
    explicit_provider: Optional[str],
    non_interactive: bool,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """
    Return True only for an interactive TTY `serve` invocation without pinned provider.
    """
    env_map = os.environ if env is None else env
    if command != "serve":
        return False
    if not bool(stdin_isatty) or not bool(stdout_isatty):
        return False
    if bool(non_interactive):
        return False
    if explicit_provider is not None:
        return False
    if (env_map.get("EMBEDDING_PROVIDER") or "").strip():
        return False
    return True


class ManagedRuntimeProcess:
    """Lifecycle wrapper for an oMLX server spawned by the CLI."""

    def __init__(
        self,
        binary: str,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        probe_interval: float = 0.25,
    ):
        self.binary = binary
        self.base_url = normalize_omlx_base_url(base_url)
        self.api_key = (
            api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
        )
        self.probe_interval = max(0.01, float(probe_interval))
        self.process: Optional[subprocess.Popen] = None
        self.owned_by_us: bool = False
        self.command: Optional[List[str]] = None

    def _extract_port(self) -> int:
        parsed = urllib.parse.urlsplit(self.base_url)
        if parsed.port is not None:
            return int(parsed.port)
        return 443 if parsed.scheme == "https" else 8000

    def _probe_models_ready(self) -> bool:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        return (
            _fetch_json_get(
                f"{self.base_url}/models", headers=headers, timeout=_MAX_PROBE_TIMEOUT
            )
            is not None
        )

    def start(self, timeout: float = 15.0) -> bool:
        """
        Spawn `[binary, "serve", "--port", str(port)]` and poll `/models` until ready.
        """
        if not self.binary:
            return False

        port = self._extract_port()
        cmd = [self.binary, "serve", "--port", str(port)]
        self.command = cmd
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            logger.warning(f"Failed to launch managed oMLX process {cmd}: {exc}")
            self.process = None
            self.owned_by_us = False
            return False

        self.process = proc
        self.owned_by_us = True
        deadline = time.monotonic() + max(0.0, float(timeout))
        try:
            while True:
                if proc.poll() is not None:
                    logger.warning(
                        f"Managed oMLX process exited early with code {proc.returncode}"
                    )
                    self.process = None
                    self.owned_by_us = False
                    return False

                if self._probe_models_ready():
                    return True

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(self.probe_interval, remaining))
        except BaseException:
            self.stop()
            raise

        logger.warning(
            f"Timed out after {timeout}s waiting for oMLX readiness at {self.base_url}/models"
        )
        self.stop()
        return False

    def stop(self) -> None:
        """Terminate the managed child process only if owned by this CLI instance."""
        if not self.owned_by_us or self.process is None:
            return
        proc = self.process
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
        except Exception as exc:
            logger.debug(f"Error while stopping managed oMLX process: {exc}")
        finally:
            self.owned_by_us = False
            self.process = None


def _read_provenance_safely(data_dir: str) -> Dict[str, Dict[str, Any]]:
    try:
        resolved_dir = resolve_data_dir(data_dir)
        data = IndexProvenanceStore(resolved_dir).all()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _start_managed_omlx(
    binary: str,
    base_url: str,
    api_key: Optional[str],
    output_fn: Callable[[str], None],
) -> Optional[ManagedRuntimeProcess]:
    proc = ManagedRuntimeProcess(binary=binary, base_url=base_url, api_key=api_key)
    output_fn(f"🚀 Starting oMLX runtime ({binary}) at {proc.base_url}...")
    if proc.start(timeout=15.0):
        output_fn(f"✅ oMLX runtime ready at {proc.base_url}.")
        return proc
    output_fn(
        "⚠️  Could not start oMLX runtime within 15s; continuing without managed runtime."
    )
    return None


def _extract_startup_options(
    args: Any,
    env_map: Mapping[str, str],
    stdin_isatty: Optional[bool],
    stdout_isatty: Optional[bool],
) -> Dict[str, Any]:
    omlx_host = getattr(args, "omlx_host", None)
    ollama_host = getattr(args, "ollama_host", None)
    omlx_api_key = getattr(args, "omlx_api_key", None)
    auto_start_env = (env_map.get("AUTO_START_RUNTIME") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    return {
        "command": getattr(args, "command", None),
        "explicit_provider": getattr(args, "embedding_provider", None),
        "explicit_model": getattr(args, "embedding_model", None),
        "omlx_host": omlx_host,
        "ollama_host": ollama_host,
        "non_interactive": bool(getattr(args, "non_interactive", False)),
        "auto_start": bool(getattr(args, "auto_start_runtime", False))
        or auto_start_env,
        "stdin_isatty": (
            bool(getattr(sys.stdin, "isatty", lambda: False)())
            if stdin_isatty is None
            else bool(stdin_isatty)
        ),
        "stdout_isatty": (
            bool(getattr(sys.stdout, "isatty", lambda: False)())
            if stdout_isatty is None
            else bool(stdout_isatty)
        ),
        "effective_omlx_host": _normalize_omlx_with_env(omlx_host, env=env_map),
        "effective_ollama_host": _normalize_ollama_host(ollama_host, env=env_map),
        "effective_api_key": (
            omlx_api_key if omlx_api_key is not None else env_map.get("OMLX_API_KEY")
        ),
    }


def _resolve_non_interactive_runtime(
    opts: Dict[str, Any],
    env_map: Mapping[str, str],
    output_fn: Callable[[str], None],
) -> Dict[str, Any]:
    provider = (
        (opts["explicit_provider"] or env_map.get("EMBEDDING_PROVIDER") or "ollama")
        .strip()
        .lower()
    )
    managed_process: Optional[ManagedRuntimeProcess] = None
    if opts["command"] == "serve" and provider == "omlx" and opts["auto_start"]:
        probe = probe_local_runtimes(
            omlx_host=opts["effective_omlx_host"],
            ollama_host=opts["effective_ollama_host"],
            omlx_api_key=opts["effective_api_key"],
        )
        omlx_info = probe["omlx"]
        if not omlx_info["online"] and omlx_info["binary"]:
            managed_process = _start_managed_omlx(
                binary=omlx_info["binary"],
                base_url=omlx_info["base_url"],
                api_key=opts["effective_api_key"],
                output_fn=output_fn,
            )
    return {
        "provider": provider,
        "model": opts["explicit_model"],
        "omlx_host": opts["omlx_host"],
        "ollama_host": opts["ollama_host"],
        "managed_process": managed_process,
    }


def _ensure_interactive_omlx(
    omlx_info: Dict[str, Any],
    opts: Dict[str, Any],
    output_fn: Callable[[str], None],
) -> Tuple[Dict[str, Any], Optional[ManagedRuntimeProcess]]:
    if omlx_info["online"] or not omlx_info["binary"]:
        return omlx_info, None
    managed_process = _start_managed_omlx(
        binary=omlx_info["binary"],
        base_url=omlx_info["base_url"],
        api_key=opts["effective_api_key"],
        output_fn=output_fn,
    )
    if managed_process is None:
        return omlx_info, None
    refreshed = probe_local_runtimes(
        omlx_host=opts["effective_omlx_host"],
        ollama_host=opts["effective_ollama_host"],
        omlx_api_key=opts["effective_api_key"],
    )
    return refreshed["omlx"], managed_process


def resolve_startup_runtime(
    args: Any,
    data_dir: str,
    env: Optional[Mapping[str, str]] = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    stdin_isatty: Optional[bool] = None,
    stdout_isatty: Optional[bool] = None,
) -> Dict[str, Any]:
    """Resolve runtime provider, model, host overrides, and optional managed oMLX process."""
    env_map = os.environ if env is None else env
    opts = _extract_startup_options(args, env_map, stdin_isatty, stdout_isatty)
    if not should_run_interactive_selector(
        command=opts["command"],
        stdin_isatty=opts["stdin_isatty"],
        stdout_isatty=opts["stdout_isatty"],
        explicit_provider=opts["explicit_provider"],
        non_interactive=opts["non_interactive"],
        env=env_map,
    ):
        return _resolve_non_interactive_runtime(opts, env_map, output_fn)

    provenance = _read_provenance_safely(data_dir)
    probe = probe_local_runtimes(
        omlx_host=opts["effective_omlx_host"],
        ollama_host=opts["effective_ollama_host"],
        omlx_api_key=opts["effective_api_key"],
    )
    output_fn("\n" + "=" * 65)
    output_fn(" 🔌 Pre-Startup Embedding Runtime Selector")
    output_fn("=" * 65)
    for line in _format_provenance_lines(provenance):
        output_fn(line)

    managed_process: Optional[ManagedRuntimeProcess] = None
    prompt_ctx = {
        "explicit_model": opts["explicit_model"],
        "env_map": env_map,
        "provenance": provenance,
        "input_fn": input_fn,
        "output_fn": output_fn,
    }
    try:
        selected_provider = _prompt_provider_choice(probe, input_fn, output_fn)
        _warn_if_provenance_differs(provenance, selected_provider, None, output_fn)
        selected_model = opts["explicit_model"]
        if selected_provider == "omlx":
            omlx_info, managed_process = _ensure_interactive_omlx(
                probe["omlx"], opts, output_fn
            )
            selected_model = _maybe_prompt_model("omlx", omlx_info, prompt_ctx)
        elif selected_provider == "ollama":
            selected_model = _maybe_prompt_model("ollama", probe["ollama"], prompt_ctx)
    except (KeyboardInterrupt, EOFError, ValueError):
        if managed_process is not None:
            managed_process.stop()
        output_fn("\nStartup cancelled.")
        raise SystemExit(1)

    return {
        "provider": selected_provider,
        "model": selected_model,
        "omlx_host": opts["omlx_host"],
        "ollama_host": opts["ollama_host"],
        "managed_process": managed_process,
    }
