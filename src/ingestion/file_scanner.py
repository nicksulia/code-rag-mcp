"""Repository file discovery, incremental diff scanning, and Git co-change mining."""

import contextlib
import fnmatch
import hashlib
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..models.schema import Repository, RepoSourceType
from .git_ops import parse_git_diff_name_status, run_local_git_readonly
from .ssh_support import ProtectedFiles, file_identity

DEFAULT_IGNORED_DIRS = (
    {"node_modules", "vendor", "venv", ".venv", "env", ".env", "__pycache__"}
    | {".tox", ".pytest_cache", ".mypy_cache", "target", "dist", "build"}
    | {".next", ".nuxt", ".output", ".git", ".svn", ".hg", ".idea", ".vscode"}
    | {"coverage"}
)
DEFAULT_IGNORED_EXTENSIONS = (
    {".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg", ".webp", ".pdf", ".zip"}
    | {".tar", ".gz", ".tar.gz", ".7z", ".rar", ".exe", ".dll", ".so", ".dylib"}
    | {".bin", ".wasm", ".pyc", ".lock", ".min.js", ".min.css", ".map"}
    | {".bundle.js", ".woff", ".woff2", ".ttf", ".eot", ".mp3", ".mp4", ".mov"}
    | {".db", ".sqlite", ".sqlite3", ".csv", ".tsv", ".xls", ".xlsx", ".parquet"}
)
ALLOWED_HIDDEN_DIRS = {".github"}
ALLOWED_GITHUB_SUBDIRS = {"skills", "workflows"}
MAX_FILE_SIZE_BYTES = 1_500_000  # 1.5 MB

_HEX_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")
_TICKET_ID_RE = re.compile(r"\b[A-Z]{2,10}-\d+\b")
PreviousMeta = dict[str, tuple[str, float | None, int | None]]
LocalGitFn = Callable[[Path, list[str]], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class _ScanContext:
    repo: Repository
    root_path: Path
    previous_meta: PreviousMeta
    gitignore_patterns: list[str]
    protected_files: ProtectedFiles


@dataclass
class _CoChangeAcc:
    file_counts: dict[str, int] = field(default_factory=dict)
    file_last_ts: dict[str, int] = field(default_factory=dict)
    pair_counts: dict[tuple[str, str], int] = field(default_factory=dict)
    pair_last_ts: dict[tuple[str, str], int] = field(default_factory=dict)
    ticket_last_ts: dict[tuple[str, str], int] = field(default_factory=dict)


def parse_gitignore_patterns(root_dir: Path) -> list[str]:
    """Read non-comment patterns from a repository root .gitignore file."""
    path = root_dir / ".gitignore"
    if not path.exists():
        return []
    try:
        with open(path, encoding="utf-8", errors="ignore") as stream:
            return [s for ln in stream if (s := ln.strip()) and not s.startswith("#")]
    except OSError:
        return []


def _is_dir_or_hidden_ignored(parts: tuple[str, ...]) -> bool:
    if parts[0] == ".github":
        if len(parts) < 2 or parts[1] not in ALLOWED_GITHUB_SUBDIRS:
            return True
        parts = parts[1:]
    return any(p in DEFAULT_IGNORED_DIRS or p.startswith(".") for p in parts)


def _matches_gitignore(rel_path: str, patterns: list[str]) -> bool:
    base = os.path.basename(rel_path)
    for raw in patterns:
        pat = raw.rstrip("/")
        if fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(base, pat):
            return True
        if pat.startswith("*") and fnmatch.fnmatch(rel_path, f"**/{pat}"):
            return True
    return False


def is_path_ignored(rel_path: str, gitignore_patterns: list[str]) -> bool:
    """Return True if a repository-relative path should be excluded from indexing."""
    parts = Path(rel_path).parts
    if not parts or _is_dir_or_hidden_ignored(parts):
        return True
    name_lower = parts[-1].lower()
    if any(name_lower.endswith(ext) for ext in DEFAULT_IGNORED_EXTENSIONS):
        return True
    return _matches_gitignore(rel_path, gitignore_patterns)


def _is_registered_protected_path(protected: ProtectedFiles, path: Path) -> bool:
    try:
        if not path.is_file() or path.resolve() in protected.paths:
            return True
        ident = file_identity(path)
        return ident is not None and ident in protected.identities
    except (OSError, RuntimeError):
        return True


def _is_tracked_entry_deleted(
    root: Path, rel: str, gitignore: list[str], protected: ProtectedFiles
) -> bool:
    full = root / rel
    if is_path_ignored(rel, gitignore) or _is_registered_protected_path(
        protected, full
    ):
        return True
    try:
        return full.stat().st_size > MAX_FILE_SIZE_BYTES
    except OSError:
        return True


def _can_use_git_diff_scan(
    ctx: _ScanContext, prev: str | None, git_fn: LocalGitFn
) -> bool:
    repo = ctx.repo
    curr = repo.commit_hash
    if (
        repo.source_type != RepoSourceType.GIT
        or not (ctx.root_path / ".git").exists()
        or not (ctx.previous_meta and prev and curr)
        or not (_HEX_COMMIT_RE.fullmatch(prev) and _HEX_COMMIT_RE.fullmatch(curr))
    ):
        return False
    try:
        res = git_fn(ctx.root_path, ["status", "--porcelain"])
        return res.returncode == 0 and res.stdout == ""
    except (OSError, subprocess.SubprocessError):
        return False


def _parse_diff_records(
    root: Path, prev: str, curr: str, git_fn: LocalGitFn
) -> list[tuple[str, str, str | None]] | None:
    cmd = ["-c", "core.quotePath=false", "diff", "--name-status", "-z", prev, curr]
    try:
        res = git_fn(root, cmd)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    records = parse_git_diff_name_status(res.stdout)
    if records is None or any(
        Path(p1).name == ".gitignore"
        or (p2 is not None and Path(p2).name == ".gitignore")
        for _, p1, p2 in records
    ):
        return None
    return records


def _classify_diff_records(
    records: list[tuple[str, str, str | None]],
) -> tuple[set[str], set[str]]:
    removed, touched = set(), set()
    for status, path1, path2 in records:
        kind = status[0]
        if kind == "D":
            removed.add(path1)
        elif kind in ("A", "M", "T"):
            touched.add(path1)
        elif kind == "R" and path2 is not None:
            if path1 != path2:
                removed.add(path1)
            touched.add(path2)
        elif kind == "C" and path2 is not None:
            touched.add(path2)
    return removed, touched


def _scan_touched_path(ctx: _ScanContext, rel_path: str) -> tuple[str, str | None]:
    full = ctx.root_path / rel_path
    if is_path_ignored(
        rel_path, ctx.gitignore_patterns
    ) or ctx.protected_files.contains(full):
        return "deleted", None
    try:
        if not full.is_file() or full.stat().st_size > MAX_FILE_SIZE_BYTES:
            return "deleted", None
        with open(full, "rb") as stream:
            sha = hashlib.sha256(stream.read()).hexdigest()
    except OSError:
        return "deleted", None
    if rel_path not in ctx.previous_meta:
        return "added", sha
    return (
        ("modified", sha)
        if ctx.previous_meta[rel_path][0] != sha
        else ("unchanged", None)
    )


def _entry_deleted(ctx: _ScanContext, rel_path: str) -> bool:
    return _is_tracked_entry_deleted(
        ctx.root_path, rel_path, ctx.gitignore_patterns, ctx.protected_files
    )


def _scan_touched_paths(
    ctx: _ScanContext,
    touched: set[str],
    deleted: set[str],
) -> tuple[list[str], dict[str, str]]:
    added: list[str] = []
    modified: dict[str, str] = {}
    for rel_path in sorted(touched):
        outcome, sha = _scan_touched_path(ctx, rel_path)
        if outcome == "deleted" and rel_path in ctx.previous_meta:
            deleted.add(rel_path)
        elif outcome == "added":
            added.append(rel_path)
        elif outcome == "modified" and sha is not None:
            modified[rel_path] = sha
    return added, modified


def _try_clean_git_diff_scan(
    ctx: _ScanContext, prev: str | None, git_fn: LocalGitFn
) -> tuple[list[str], dict[str, str], list[str]] | None:
    if not (
        _can_use_git_diff_scan(ctx, prev, git_fn) and prev and ctx.repo.commit_hash
    ):
        return None
    if prev == ctx.repo.commit_hash:
        return [], {}, [p for p in ctx.previous_meta if _entry_deleted(ctx, p)]
    records = _parse_diff_records(ctx.root_path, prev, ctx.repo.commit_hash, git_fn)
    if records is None:
        return None
    removed, touched = _classify_diff_records(records)
    deleted = {p for p in removed if p in ctx.previous_meta and p not in touched}
    deleted.update(
        p
        for p in ctx.previous_meta
        if p not in touched and p not in deleted and _entry_deleted(ctx, p)
    )
    added, modified = _scan_touched_paths(ctx, touched, deleted)
    return added, modified, sorted(deleted)


def _load_previous_meta(db_path: Path, repo_id: str) -> PreviousMeta:
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        rows = conn.execute(
            "SELECT file_path, sha256, last_modified, size_bytes FROM file_hashes WHERE repo_id = ?",
            (repo_id,),
        ).fetchall()
    return {
        p: (s, float(m) if m is not None else None, int(sz) if sz is not None else None)
        for p, s, m, sz in rows
    }


def _prune_walk_dirs(rel_root: str, dirs: list[str]) -> None:
    if rel_root == ".github":
        dirs[:] = [d for d in dirs if d in ALLOWED_GITHUB_SUBDIRS]
        return
    allow = ALLOWED_HIDDEN_DIRS if rel_root == "." else set()
    dirs[:] = [
        d
        for d in dirs
        if d not in DEFAULT_IGNORED_DIRS and (not d.startswith(".") or d in allow)
    ]


def _hash_walk_candidate(
    full: Path, prev: tuple[str, float | None, int | None] | None, now: float
) -> tuple[str, float, int] | None:
    try:
        st = full.stat()
        if st.st_size > MAX_FILE_SIZE_BYTES:
            return None
        if prev is not None and prev[1] is not None and prev[2] is not None:
            unchanged = st.st_size == prev[2] and abs(st.st_mtime - prev[1]) < 1e-6
            if unchanged and (now - st.st_mtime) > 1.0:
                return prev[0], st.st_mtime, st.st_size
        with open(full, "rb") as stream:
            return hashlib.sha256(stream.read()).hexdigest(), st.st_mtime, st.st_size
    except OSError:
        return None


def _walk_single_file(
    ctx: _ScanContext, full: Path, force: bool, now: float
) -> tuple[str, tuple[str, float, int]] | None:
    try:
        rel = str(full.relative_to(ctx.root_path))
    except ValueError:
        return None
    if is_path_ignored(rel, ctx.gitignore_patterns) or ctx.protected_files.contains(
        full
    ):
        return None
    entry = _hash_walk_candidate(
        full, None if force else ctx.previous_meta.get(rel), now
    )
    return (rel, entry) if entry is not None else None


def _walk_repository_tree(
    ctx: _ScanContext, force: bool
) -> dict[str, tuple[str, float, int]]:
    current: dict[str, tuple[str, float, int]] = {}
    now = time.time()
    for root, dirs, files in os.walk(ctx.root_path):
        _prune_walk_dirs(os.path.relpath(root, ctx.root_path), dirs)
        root_dir = Path(root)
        for file_name in files:
            if res := _walk_single_file(ctx, root_dir / file_name, force, now):
                current[res[0]] = res[1]
    return current


def scan_repository_files(
    repo: Repository,
    root_path: Path,
    db_path: Path,
    force: bool = False,
    **options: Any,
) -> tuple[list[str], dict[str, str], list[str]]:
    """Scan repository files and return added, modified, and deleted relative paths."""
    prev_commit: str | None = options.pop("previous_commit", None)
    git_fn: LocalGitFn = options.pop("local_git_fn", run_local_git_readonly)
    prot_fn: Callable[[], ProtectedFiles] = options.pop(
        "protected_files_fn", ProtectedFiles
    )
    if options:
        raise TypeError(f"Unexpected keyword argument(s): {', '.join(sorted(options))}")
    if not root_path.exists() or not root_path.is_dir():
        raise FileNotFoundError(f"Repository path does not exist: {root_path}")
    prev_meta = _load_previous_meta(db_path, repo.repo_id)
    ctx = _ScanContext(
        repo, root_path, prev_meta, parse_gitignore_patterns(root_path), prot_fn()
    )
    if not force:
        fast = _try_clean_git_diff_scan(ctx, prev_commit, git_fn)
        if fast is not None:
            return fast
    current = _walk_repository_tree(ctx, force)
    added = [p for p in current if force or p not in prev_meta]
    modified = {
        p: s
        for p, (s, _, _) in current.items()
        if not force and p in prev_meta and prev_meta[p][0] != s
    }
    return added, modified, [p for p in prev_meta if p not in current]


def _record_commit_co_changes(
    acc: _CoChangeAcc, ts: int, subject: str, files: list[str]
) -> None:
    for fpath in files:
        acc.file_counts[fpath] = acc.file_counts.get(fpath, 0) + 1
        acc.file_last_ts[fpath] = max(acc.file_last_ts.get(fpath, 0), ts)
    for i, file_a in enumerate(files):
        for file_b in files[i + 1 :]:
            pair = (file_a, file_b)
            acc.pair_counts[pair] = acc.pair_counts.get(pair, 0) + 1
            acc.pair_last_ts[pair] = max(acc.pair_last_ts.get(pair, 0), ts)
    for tid in set(_TICKET_ID_RE.findall(subject)):
        for fpath in files:
            key = (tid, fpath)
            acc.ticket_last_ts[key] = max(acc.ticket_last_ts.get(key, 0), ts)


def _flush_commit_entry(
    acc: _CoChangeAcc, ts: int | None, subject: str, files: set[str], cap: int
) -> None:
    if ts is not None and 0 < len(files) <= cap:
        _record_commit_co_changes(acc, ts, subject, sorted(files))


def _collect_co_change_stats(
    stdout: str, gitignore: list[str], cap: int
) -> _CoChangeAcc:
    acc = _CoChangeAcc()
    ts: int | None = None
    subject = ""
    files: set[str] = set()
    for raw_line in stdout.splitlines():
        if raw_line.startswith("@@@"):
            _flush_commit_entry(acc, ts, subject, files, cap)
            files = set()
            header = raw_line[3:].split("|", 2)
            try:
                ts, subject = (
                    (int(header[1].strip()), header[2])
                    if len(header) >= 3
                    else (None, "")
                )
            except ValueError:
                ts, subject = None, ""
        elif ts is not None:
            rel_path = raw_line.strip().replace("\\", "/")
            if rel_path and not is_path_ignored(rel_path, gitignore):
                files.add(rel_path)
    _flush_commit_entry(acc, ts, subject, files, cap)
    return acc


def _empty_co_changes() -> dict[str, list[dict[str, Any]]]:
    return {"co_change_edges": [], "file_activity": [], "commit_tickets": []}


def _co_change_edge(acc: _CoChangeAcc, fa: str, fb: str, cnt: int) -> dict[str, Any]:
    denom = max(1, acc.file_counts[fa] + acc.file_counts[fb] - cnt)
    return {
        "file_a": fa,
        "file_b": fb,
        "co_change_count": cnt,
        "coupling_strength": round(min(1.0, cnt / denom), 6),
        "last_co_changed_at": acc.pair_last_ts[(fa, fb)],
    }


def mine_git_co_changes(
    root_path: Path,
    max_commits: int = 500,
    max_files_per_commit: int = 25,
    **options: Any,
) -> dict[str, list[dict[str, Any]]]:
    """Mine local read-only Git history for co-change edges, activity, and tickets."""
    local_git_fn: LocalGitFn = options.pop("local_git_fn", run_local_git_readonly)
    if options:
        raise TypeError(f"Unexpected keyword argument(s): {', '.join(sorted(options))}")
    if not root_path.is_dir() or not (root_path / ".git").exists():
        return _empty_co_changes()
    args = ["-c", "core.quotePath=false", "log", f"-n{max(1, int(max_commits))}"]
    args += ["--format=@@@%H|%ct|%s", "--name-only"]
    try:
        res = local_git_fn(root_path, args)
    except (OSError, subprocess.SubprocessError):
        return _empty_co_changes()
    if res.returncode != 0 or not res.stdout or not res.stdout.strip():
        return _empty_co_changes()
    acc = _collect_co_change_stats(
        res.stdout,
        parse_gitignore_patterns(root_path),
        max(1, int(max_files_per_commit)),
    )
    return {
        "co_change_edges": [
            _co_change_edge(acc, fa, fb, c) for (fa, fb), c in acc.pair_counts.items()
        ],
        "file_activity": [
            {"file_path": p, "commit_count": c, "last_commit_ts": acc.file_last_ts[p]}
            for p, c in acc.file_counts.items()
        ],
        "commit_tickets": [
            {"ticket_id": t, "file_path": p, "commit_ts": ts}
            for (t, p), ts in acc.ticket_last_ts.items()
        ],
    }


class FileScanner:
    """Repository scanning and commit-history mining facade collaborator."""

    def __init__(
        self,
        db_path: Path,
        root_fn: Callable[[Repository], Path],
        prot_fn: Callable[[], ProtectedFiles],
        git_fn: LocalGitFn = run_local_git_readonly,
    ) -> None:
        self.db_path = db_path
        self._root_fn, self._prot_fn, self._git_fn = root_fn, prot_fn, git_fn

    def is_path_ignored(self, rel_path: str, gitignore_patterns: list[str]) -> bool:
        return is_path_ignored(rel_path, gitignore_patterns)

    def scan_repository_files(
        self, repo: Repository, force: bool = False, previous_commit: str | None = None
    ) -> tuple[list[str], dict[str, str], list[str]]:
        return scan_repository_files(
            repo,
            self._root_fn(repo),
            self.db_path,
            force=force,
            previous_commit=previous_commit,
            local_git_fn=self._git_fn,
            protected_files_fn=self._prot_fn,
        )

    def mine_git_co_changes(
        self, repo: Repository, max_commits: int = 500, max_files_per_commit: int = 25
    ) -> dict[str, list[dict[str, Any]]]:
        try:
            root_path = self._root_fn(repo)
        except Exception:
            return _empty_co_changes()
        return mine_git_co_changes(
            root_path, max_commits, max_files_per_commit, local_git_fn=self._git_fn
        )
