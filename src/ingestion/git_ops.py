"""Checked noninteractive Git execution and checkout management."""

import json
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..models.schema import Repository, RepoSourceType
from .errors import GitOperationError, RepositoryOperationError
from .ssh_support import (
    GitContext,
    Identity,
    SSHError,
    inspect_private_key,
    run_checked,
)

logger = logging.getLogger("rag.repository")

_GIT_DIAGNOSTIC_SIGNATURES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "git_host_key_failed",
        (
            "host key verification failed",
            "remote host identification has changed",
            "no matching host key",
        ),
    ),
    (
        "git_authentication_failed",
        (
            "permission denied (publickey",
            "authentication failed",
            "could not read username",
            "could not read password",
            "access denied",
            "terminal prompts disabled",
        ),
    ),
    (
        "git_connection_failed",
        (
            "could not resolve host",
            "could not resolve hostname",
            "connection refused",
            "network is unreachable",
            "connection timed out",
            "connection reset",
        ),
    ),
)

_COMMIT_HASH_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class _GitRunRequest:
    arguments: list[str]
    phase: str
    cwd: Path | None
    repo_id: str | None
    context: GitContext | None
    run_checked_fn: Callable[..., subprocess.CompletedProcess[Any]]


def _classify_git_diagnostic(diagnostic: str) -> str:
    """Classify stderr diagnostics into a safe fixed Git error code."""
    lowered = diagnostic[:8192].lower()
    for code, patterns in _GIT_DIAGNOSTIC_SIGNATURES:
        if any(pattern in lowered for pattern in patterns):
            return code
    return "git_command_failed"


def _validate_managed_ssh(
    env: dict[str, str], identity: Identity, req: _GitRunRequest
) -> None:
    if (
        env.get("GIT_SSH_COMMAND")
        or env.get("GIT_SSH")
        or env.get("GIT_SSH_VARIANT", "ssh") != "ssh"
    ):
        raise RepositoryOperationError(
            "ssh_override_conflict", "ssh_configuration", req.repo_id
        )
    try:
        override = req.run_checked_fn(
            ["git", "config", "--get", "core.sshCommand"],
            cwd=str(req.cwd) if req.cwd else None,
            check=False,
            timeout=15,
            env=env,
        )
        if override.returncode not in (0, 1):
            raise RepositoryOperationError(
                "ssh_config_unsupported", "ssh_configuration", req.repo_id
            )
        if override.returncode == 0:
            raise RepositoryOperationError(
                "ssh_override_conflict", "ssh_configuration", req.repo_id
            )
        inspect_private_key(identity.private_key_path, identity.fingerprint)
    except SSHError as err:
        raise RepositoryOperationError(
            err.code, "ssh_validation", req.repo_id
        ) from None
    except subprocess.TimeoutExpired:
        raise RepositoryOperationError("git_timeout", req.phase, req.repo_id) from None
    except OSError:
        raise RepositoryOperationError(
            "git_unavailable", req.phase, req.repo_id
        ) from None
    env["GIT_ALLOW_PROTOCOL"] = "ssh"


def _prepare_git_env(req: _GitRunRequest) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/usr/bin/false",
            "SSH_ASKPASS": "/usr/bin/false",
            "SSH_ASKPASS_REQUIRE": "never",
            "GCM_INTERACTIVE": "never",
        }
    )
    identity = req.context.identity if req.context else None
    if req.context is not None and not req.context.ssh_allowed:
        if identity is not None:
            raise RepositoryOperationError(
                "ssh_http_forbidden", "http_policy", req.repo_id
            )
        env["GIT_ALLOW_PROTOCOL"] = "https:http:file:git"
    if identity is not None:
        _validate_managed_ssh(env, identity, req)
    if req.phase == "inspect_checkout":
        # Partial checkouts must not fetch objects while inspecting cached HEAD.
        env["GIT_NO_LAZY_FETCH"] = "1"
        env["GIT_ALLOW_PROTOCOL"] = ""
    return env


def _configure_ssh_launcher(
    directory: Path, env: dict[str, str], identity: Identity | None
) -> None:
    if identity is not None:
        profile_file = directory / "profile.json"
        profile_data = {
            "private_key_path": identity.private_key_path,
            "fingerprint": identity.fingerprint,
        }
        profile_file.write_text(json.dumps(profile_data), encoding="utf-8")
        profile_file.chmod(0o600)
        launcher = Path(__file__).with_name("ssh_support.py").resolve()
        env["GIT_SSH_COMMAND"] = shlex.join(
            [sys.executable, "-I", str(launcher), str(directory)]
        )
        env["GIT_SSH_VARIANT"] = "ssh"
        return

    if env.get("GIT_SSH_COMMAND") or env.get("GIT_SSH"):
        return
    if os.name == "posix":
        fallback = directory / "system-ssh"
        fallback.write_text(
            '#!/bin/sh\nexec ssh -o BatchMode=yes -o StrictHostKeyChecking=yes "$@"\n',
            encoding="ascii",
        )
        fallback.chmod(0o700)
        env.pop("GIT_SSH_COMMAND", None)
        # Git's core.sshCommand takes precedence over GIT_SSH.
        env["GIT_SSH"] = str(fallback)
        return
    env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes"


def _translate_called_process_error(
    error: subprocess.CalledProcessError, directory: Path, req: _GitRunRequest
) -> GitOperationError:
    raw = error.stderr or ""
    diag = (
        raw[:8192].decode("utf-8", errors="replace")
        if isinstance(raw, bytes)
        else raw[:8192]
    )
    code = _classify_git_diagnostic(diag)
    phase_err = req.phase
    identity = req.context.identity if req.context else None
    error_file = directory / "error"
    if error_file.exists():
        code = error_file.read_text(encoding="ascii")
        phase_err = (
            "ssh_validation" if code.startswith("ssh_key") else "ssh_configuration"
        )
    elif (
        req.context is not None
        and not req.context.ssh_allowed
        and "transport 'ssh' not allowed" in diag.lower()
    ):
        code, phase_err = "ssh_http_forbidden", "http_policy"
    elif identity is not None and re.search(
        r"transport '.+' not allowed", diag.lower()
    ):
        code, phase_err = "ssh_config_unsupported", "ssh_configuration"
    missing_branch = (
        req.phase == "checkout"
        and code == "git_command_failed"
        and re.search(r"pathspec '.+?' did not match any file\(s\) known to git", diag)
        is not None
    )
    return GitOperationError(
        code, phase_err, req.repo_id, error.returncode, missing_branch=missing_branch
    )


def _translate_os_error(error: OSError, req: _GitRunRequest) -> GitOperationError:
    missing = isinstance(
        error, (FileNotFoundError, PermissionError)
    ) and error.filename in (None, "git")
    return GitOperationError(
        "git_unavailable" if missing else "git_command_failed", req.phase, req.repo_id
    )


def run_git(
    arguments: list[str],
    phase: str,
    cwd: Path | None = None,
    repo_id: str | None = None,
    context: GitContext | None = None,
    **options: Any,
) -> subprocess.CompletedProcess[Any]:
    """Run checked noninteractive Git with bounded timeouts and SSH isolation."""
    run_checked_fn = options.pop("run_checked_fn", run_checked)
    if options:
        unexpected = ", ".join(sorted(options))
        raise TypeError(f"Unexpected keyword argument(s): {unexpected}")
    req = _GitRunRequest(arguments, phase, cwd, repo_id, context, run_checked_fn)
    env = _prepare_git_env(req)
    identity = context.identity if context else None
    timeout = 120 if phase in {"clone", "fetch", "pull"} else 15
    safe_error: GitOperationError | None = None
    with tempfile.TemporaryDirectory(prefix="rag-git-") as temporary:
        directory = Path(temporary)
        _configure_ssh_launcher(directory, env, identity)
        try:
            return run_checked_fn(
                ["git", *arguments],
                cwd=str(cwd) if cwd is not None else None,
                check=True,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                env=env,
                start_new_session=True,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.CalledProcessError as error:
            safe_error = _translate_called_process_error(error, directory, req)
        except subprocess.TimeoutExpired:
            safe_error = GitOperationError("git_timeout", phase, repo_id)
        except OSError as error:
            safe_error = _translate_os_error(error, req)
    logger.error(
        "Git failed: repo=%s phase=%s code=%s exit=%s",
        safe_error.repo_id,
        safe_error.phase,
        safe_error.code,
        safe_error.exit_code,
    )
    raise safe_error from None


def run_local_git_readonly(
    root_path: Path, arguments: list[str]
) -> subprocess.CompletedProcess[str]:
    """Execute a strictly local read-only Git command without credential prompts."""
    env = os.environ.copy()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "",
            "GIT_NO_LAZY_FETCH": "1",
        }
    )
    return subprocess.run(
        ["git", *arguments],
        cwd=str(root_path),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=15,
        env=env,
        encoding="utf-8",
        errors="replace",
    )


def _parse_nul_diff_tokens(
    tokens: list[str],
) -> list[tuple[str, str, str | None]] | None:
    records: list[tuple[str, str, str | None]] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if not status:
            return None
        kind = status[0]
        if kind in ("R", "C"):
            if idx + 1 >= len(tokens):
                return None
            records.append((status, tokens[idx], tokens[idx + 1]))
            idx += 2
        elif kind in ("A", "M", "T", "D"):
            if idx >= len(tokens):
                return None
            records.append((status, tokens[idx], None))
            idx += 1
        else:
            return None
    return records


def _parse_line_diff_records(
    stdout: str,
) -> list[tuple[str, str, str | None]] | None:
    records: list[tuple[str, str, str | None]] = []
    for line in stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        status = parts[0]
        if not status:
            return None
        kind = status[0]
        if kind in ("R", "C") and len(parts) == 3:
            records.append((status, parts[1], parts[2]))
        elif kind in ("A", "M", "T", "D") and len(parts) == 2:
            records.append((status, parts[1], None))
        else:
            return None
    return records


def parse_git_diff_name_status(
    stdout: str,
) -> list[tuple[str, str, str | None]] | None:
    """Parse git diff --name-status (-z or line-delimited) into status records."""
    if not stdout:
        return []
    if "\0" in stdout:
        tokens = stdout.split("\0")
        if tokens and tokens[-1] == "":
            tokens.pop()
        return _parse_nul_diff_tokens(tokens)
    return _parse_line_diff_records(stdout)


_parse_git_diff_name_status = parse_git_diff_name_status


class GitCheckoutManager:
    """Coordinate checked Git clone, fetch, branch switching, and HEAD inspection."""

    def __init__(
        self,
        repos_dir: Path,
        git_executor: Callable[..., Any],
        raw_git_fn: Callable[..., Any] = run_git,
        root_resolver: Callable[[Repository], Path] | None = None,
        **callbacks: Any,
    ) -> None:
        clone_or_pull_fn = callbacks.pop("clone_or_pull_fn", None)
        get_commit_fn = callbacks.pop("get_commit_fn", None)
        if callbacks:
            unexpected = ", ".join(sorted(callbacks))
            raise TypeError(f"Unexpected keyword argument(s): {unexpected}")
        self.repos_dir = repos_dir
        self._git = git_executor
        self._raw_git = raw_git_fn
        self._root_resolver = root_resolver
        self._clone_or_pull_cb = clone_or_pull_fn
        self._get_commit_cb = get_commit_fn

    def _resolve_root(self, repo: Repository) -> Path:
        if self._root_resolver is not None:
            return self._root_resolver(repo)
        if repo.source_type == RepoSourceType.LOCAL:
            return Path(repo.url_or_path)
        return self.repos_dir / repo.repo_id

    def clone_or_pull(self, repo: Repository) -> tuple[bool, str | None]:
        """Prepare a repository checkout by cloning or fetching and pulling."""
        if repo.source_type == RepoSourceType.LOCAL:
            return True, None
        target_dir = self._resolve_root(repo)
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        branch = repo.branch or "main"
        if target_dir.exists() and (target_dir / ".git").exists():
            self._git(["fetch", "origin"], "fetch", repo, target_dir)
            self.checkout_branch(repo, target_dir, branch)
            self._git(["pull", "origin", branch], "pull", repo, target_dir)
        else:
            self._git(
                ["clone", "--branch", branch, repo.url_or_path, str(target_dir)],
                "clone",
                repo,
            )
        return True, None

    def switch_branch_or_url(
        self,
        repo: Repository,
        new_url: str | None = None,
        new_branch: str | None = None,
    ) -> tuple[bool, str | None]:
        """Update remote URL and/or active branch on an existing checkout."""
        dest_dir = self.repos_dir / repo.repo_id
        if not dest_dir.exists():
            if self._clone_or_pull_cb is not None:
                return self._clone_or_pull_cb(repo)
            return self.clone_or_pull(repo)
        if new_url:
            self._git(
                ["remote", "set-url", "origin", new_url], "set_remote", repo, dest_dir
            )
        if new_branch:
            self._git(["fetch", "origin", new_branch], "fetch", repo, dest_dir)
            self.checkout_branch(repo, dest_dir, new_branch)
            self._git(["pull", "origin", new_branch], "pull", repo, dest_dir)
        return True, None

    def checkout_branch(self, repo: Repository, root: Path, branch: str) -> None:
        """Check out a local branch, tracking origin/<branch> if absent locally."""
        try:
            self._git(["checkout", branch], "checkout", repo, root)
        except GitOperationError as error:
            if not error.missing_branch:
                raise
            self._git(
                ["checkout", "-b", branch, f"origin/{branch}"], "checkout", repo, root
            )

    def get_current_commit(
        self, repo_root: Path, repo_id: str | None = None
    ) -> str | None:
        """Inspect current HEAD commit hash with a 15s local Git deadline."""
        if not (repo_root / ".git").exists():
            return None
        res = self._raw_git(
            ["rev-parse", "--verify", "HEAD^{commit}"],
            "inspect_checkout",
            repo_root,
            repo_id,
        )
        commit = res.stdout.strip()
        if not _COMMIT_HASH_RE.fullmatch(commit):
            raise RepositoryOperationError(
                "checkout_unavailable", "inspect_checkout", repo_id
            )
        return commit

    def inspect_existing_checkout(self, repo: Repository) -> str:
        """Require an existing checkout and HEAD without touching remotes."""
        root = self._resolve_root(repo)
        if not root.is_dir() or not (root / ".git").exists():
            raise RepositoryOperationError(
                "checkout_unavailable", "inspect_checkout", repo.repo_id
            )
        try:
            commit = (
                self._get_commit_cb(root, repo.repo_id)
                if self._get_commit_cb is not None
                else self.get_current_commit(root, repo.repo_id)
            )
        except GitOperationError as error:
            if error.code != "git_command_failed":
                raise
            raise RepositoryOperationError(
                "checkout_unavailable", "inspect_checkout", repo.repo_id
            ) from None
        if not commit:
            raise RepositoryOperationError(
                "checkout_unavailable", "inspect_checkout", repo.repo_id
            )
        return commit
