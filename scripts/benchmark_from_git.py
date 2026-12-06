#!/usr/bin/env python3
"""
Automated self-play retrieval benchmark harness built from local Git commit history.

Pure Python standard library CLI and importable evaluation utilities measuring
MRR@1/5/8, Recall@1/5/8, NDCG@8, latency percentiles (p50/p95/p99/mean), and
per-repository breakdowns with optional CI threshold gates.
"""

import argparse
import json
import math
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_TRIVIAL_SUBJECT_RE = re.compile(
    r"^(?:wip\b|fixup!|squash!|tmp\b|temp\b|lint\b|format\b|fmt\b|"
    r"typo\b|bump\b|merge\b|initial commit\b|update readme\b)",
    re.IGNORECASE,
)
_CONVENTIONAL_PREFIX_RE = re.compile(
    r"^(?:feat|fix|chore|refactor|docs|style|test|perf|ci|build|revert)"
    r"(?:\([^)]*\))?!?\s*:\s*",
    re.IGNORECASE,
)
_TICKET_PREFIX_RE = re.compile(r"^(?:\[?[A-Z]{2,10}-\d+\]?\s*[:\-]?\s*)+")
_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def _run_git_log_readonly(root_path: Path, max_commits: int) -> Optional[str]:
    """Execute strictly local read-only `git log` without prompts or remote fetches."""
    env = os.environ.copy()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "",
            "GIT_NO_LAZY_FETCH": "1",
        }
    )
    try:
        res = subprocess.run(
            [
                "git",
                "-c",
                "core.quotePath=false",
                "log",
                "--no-merges",
                f"-n{max(1, int(max_commits))}",
                "--format=@@@%H|%P|%s",
                "--name-only",
            ],
            cwd=str(root_path),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=15,
            env=env,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not res.stdout:
        return None
    return res.stdout


def _clean_commit_subject(subject: str) -> Optional[str]:
    """Filter trivial/WIP/merge commit subjects and strip optional prefixes when informative."""
    raw = (subject or "").strip()
    if len(raw) < 10 or len(_WORD_TOKEN_RE.findall(raw)) < 2:
        return None
    if _TRIVIAL_SUBJECT_RE.match(raw):
        return None

    cleaned = raw
    for _ in range(3):
        updated = _CONVENTIONAL_PREFIX_RE.sub("", cleaned, count=1).strip()
        updated = _TICKET_PREFIX_RE.sub("", updated, count=1).strip()
        if updated == cleaned:
            break
        cleaned = updated

    if cleaned and _TRIVIAL_SUBJECT_RE.match(cleaned):
        return None

    if len(cleaned) >= 10 and len(_WORD_TOKEN_RE.findall(cleaned)) >= 2:
        return cleaned
    return raw


def sample_commit_queries(
    repo_roots: Mapping[str, Union[str, Path]],
    max_samples: int = 100,
    seed: int = 42,
    max_commits_per_repo: int = 500,
    max_files_per_commit: int = 15,
) -> List[Dict[str, Any]]:
    """
    Deterministically sample self-play retrieval queries from clean Git commits.

    Excludes merge commits, WIP/fixup/trivial subjects, and sweep commits touching
    more than `max_files_per_commit` files (default 15).
    """
    if max_samples <= 0 or not repo_roots:
        return []

    files_cap = max(1, int(max_files_per_commit))
    candidates: List[Dict[str, Any]] = []

    for repo_id, raw_root in sorted(repo_roots.items()):
        root_path = Path(raw_root)
        if not root_path.is_dir() or not (root_path / ".git").exists():
            continue

        stdout = _run_git_log_readonly(root_path, max_commits=max_commits_per_repo)
        if not stdout:
            continue

        commit_hash: Optional[str] = None
        commit_parents: str = ""
        commit_subject: str = ""
        commit_files: Set[str] = set()

        def _flush() -> None:
            if not commit_hash:
                return
            if len(commit_parents.split()) > 1:
                return
            if commit_subject.lstrip().lower().startswith("merge "):
                return
            files = sorted(commit_files)
            if not files or len(files) > files_cap:
                return
            query = _clean_commit_subject(commit_subject)
            if not query:
                return
            candidates.append(
                {
                    "repo_id": repo_id,
                    "commit_hash": commit_hash,
                    "query": query,
                    "expected_files": files,
                }
            )

        for raw_line in stdout.splitlines():
            if raw_line.startswith("@@@"):
                _flush()
                commit_hash = None
                commit_parents = ""
                commit_subject = ""
                commit_files = set()
                parts = raw_line[3:].split("|", 2)
                if len(parts) < 3:
                    continue
                commit_hash = parts[0].strip()
                commit_parents = parts[1].strip()
                commit_subject = parts[2]
            elif commit_hash is not None:
                rel = raw_line.strip().replace("\\", "/")
                if rel:
                    commit_files.add(rel)

        _flush()

    if not candidates:
        return []

    rng = random.Random(seed)
    sample_n = min(len(candidates), int(max_samples))
    return rng.sample(candidates, sample_n)


def compute_mrr(
    retrieved_files: Sequence[str], expected_files: Sequence[str], k: int
) -> float:
    """Compute Reciprocal Rank@k (1 / rank of first relevant file, or 0.0)."""
    if k <= 0 or not expected_files:
        return 0.0
    expected = set(expected_files)
    for rank, fpath in enumerate(retrieved_files[:k], start=1):
        if fpath in expected:
            return 1.0 / rank
    return 0.0


def compute_recall(
    retrieved_files: Sequence[str], expected_files: Sequence[str], k: int
) -> float:
    """Compute unique-file Recall@k in [0.0, 1.0]."""
    expected = set(expected_files)
    if k <= 0 or not expected:
        return 0.0
    hits = len(set(retrieved_files[:k]) & expected)
    return hits / len(expected)


def compute_ndcg(
    retrieved_files: Sequence[str], expected_files: Sequence[str], k: int
) -> float:
    """
    Compute binary NDCG@k counting each unique expected file at most once
    across `retrieved_files[:k]` so scores always remain within [0.0, 1.0].
    """
    expected = set(expected_files)
    if k <= 0 or not expected:
        return 0.0
    dcg = 0.0
    seen_hits: Set[str] = set()
    for rank, fpath in enumerate(retrieved_files[:k], start=1):
        if fpath in expected and fpath not in seen_hits:
            seen_hits.add(fpath)
            dcg += 1.0 / math.log2(rank + 1)
    ideal_hits = min(len(expected), k)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_hits + 1))
    return dcg / idcg if idcg > 0.0 else 0.0


def compute_percentile(values: Sequence[float], pct: float) -> float:
    """Compute linear-interpolation percentile over `values` (returns 0.0 if empty)."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    p = min(100.0, max(0.0, float(pct))) / 100.0
    pos = p * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _extract_result_file_path(item: Any) -> Optional[str]:
    chunk = getattr(item, "chunk", None)
    if chunk is not None:
        fpath = getattr(chunk, "file_path", None)
        return str(fpath).replace("\\", "/") if fpath else None
    if isinstance(item, dict):
        chunk_d = item.get("chunk")
        if isinstance(chunk_d, dict) and chunk_d.get("file_path"):
            return str(chunk_d["file_path"]).replace("\\", "/")
        if item.get("file_path"):
            return str(item["file_path"]).replace("\\", "/")
    return None


def _aggregate_metric_records(records: Sequence[Dict[str, float]]) -> Dict[str, Any]:
    if not records:
        return {
            "mrr@1": 0.0,
            "mrr@5": 0.0,
            "mrr@8": 0.0,
            "recall@1": 0.0,
            "recall@5": 0.0,
            "recall@8": 0.0,
            "ndcg@8": 0.0,
            "latency_ms": {"p50": 0.0, "p95": 0.0, "p99": 0.0, "mean": 0.0},
        }
    n = len(records)
    latencies = [r["latency_ms"] for r in records]
    return {
        "mrr@1": round(sum(r["mrr@1"] for r in records) / n, 6),
        "mrr@5": round(sum(r["mrr@5"] for r in records) / n, 6),
        "mrr@8": round(sum(r["mrr@8"] for r in records) / n, 6),
        "recall@1": round(sum(r["recall@1"] for r in records) / n, 6),
        "recall@5": round(sum(r["recall@5"] for r in records) / n, 6),
        "recall@8": round(sum(r["recall@8"] for r in records) / n, 6),
        "ndcg@8": round(sum(r["ndcg@8"] for r in records) / n, 6),
        "latency_ms": {
            "p50": round(compute_percentile(latencies, 50.0), 3),
            "p95": round(compute_percentile(latencies, 95.0), 3),
            "p99": round(compute_percentile(latencies, 99.0), 3),
            "mean": round(sum(latencies) / n, 3),
        },
    }


def run_benchmark(
    service: Any,
    samples: Sequence[Dict[str, Any]],
    top_k: int = 8,
    rerank: Optional[bool] = None,
) -> Dict[str, Any]:
    """Evaluate sampled commit queries against `service` and return aggregate metrics."""
    eff_top_k = max(1, int(top_k))
    all_records: List[Dict[str, float]] = []
    by_repo: Dict[str, List[Dict[str, float]]] = {}

    for sample in samples:
        repo_id = str(sample["repo_id"])
        query = str(sample["query"])
        expected = [
            str(f).replace("\\", "/") for f in sample.get("expected_files", []) if f
        ]
        search_kwargs: Dict[str, Any] = {
            "query": query,
            "repo_ids": [repo_id],
            "top_k": eff_top_k,
        }
        if rerank is not None:
            search_kwargs["rerank"] = bool(rerank)

        t0 = time.perf_counter()
        results = service.search(**search_kwargs)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        retrieved_files: List[str] = []
        for item in results or []:
            fpath = _extract_result_file_path(item)
            if fpath:
                retrieved_files.append(fpath)

        rec = {
            "mrr@1": compute_mrr(retrieved_files, expected, 1),
            "mrr@5": compute_mrr(retrieved_files, expected, 5),
            "mrr@8": compute_mrr(retrieved_files, expected, 8),
            "recall@1": compute_recall(retrieved_files, expected, 1),
            "recall@5": compute_recall(retrieved_files, expected, 5),
            "recall@8": compute_recall(retrieved_files, expected, 8),
            "ndcg@8": compute_ndcg(retrieved_files, expected, 8),
            "latency_ms": elapsed_ms,
        }
        all_records.append(rec)
        by_repo.setdefault(repo_id, []).append(rec)

    overall = _aggregate_metric_records(all_records)
    return {
        "sample_count": len(all_records),
        "top_k": eff_top_k,
        "rerank": rerank,
        **overall,
        "per_repo": {
            rid: {"sample_count": len(r_recs), **_aggregate_metric_records(r_recs)}
            for rid, r_recs in sorted(by_repo.items())
        },
    }


def evaluate_gates(
    summary: Mapping[str, Any],
    min_mrr: Optional[float] = None,
    min_recall: Optional[float] = None,
    max_p95_ms: Optional[float] = None,
) -> Tuple[bool, List[str]]:
    """Evaluate optional CI threshold gates against a benchmark summary."""
    failures: List[str] = []
    if min_mrr is not None:
        actual = float(summary.get("mrr@8", 0.0))
        if actual < float(min_mrr):
            failures.append(f"mrr@8 {actual:.6f} < min_mrr {float(min_mrr):.6f}")
    if min_recall is not None:
        actual = float(summary.get("recall@8", 0.0))
        if actual < float(min_recall):
            failures.append(
                f"recall@8 {actual:.6f} < min_recall {float(min_recall):.6f}"
            )
    if max_p95_ms is not None:
        lat = summary.get("latency_ms", {})
        actual_p95 = float(lat.get("p95", 0.0)) if isinstance(lat, Mapping) else 0.0
        if actual_p95 > float(max_p95_ms):
            failures.append(
                f"latency_ms.p95 {actual_p95:.3f} > max_p95_ms {float(max_p95_ms):.3f}"
            )
    return len(failures) == 0, failures


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run self-play retrieval quality benchmark from indexed Git history."
    )
    parser.add_argument(
        "--data-dir",
        default="./data",
        help="Path to code-rag-mcp data directory (default: ./data).",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=100,
        help="Maximum number of commit queries to sample (default: 100).",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=8,
        help="Number of search results requested per query (default: 8).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Random seed for deterministic commit sampling (default: 42).",
    )
    rerank_group = parser.add_mutually_exclusive_group()
    rerank_group.add_argument(
        "--rerank",
        dest="rerank",
        action="store_true",
        default=None,
        help="Explicitly enable Stage-3 cross-encoder reranking for benchmark queries.",
    )
    rerank_group.add_argument(
        "--no-rerank",
        dest="rerank",
        action="store_false",
        help="Explicitly disable Stage-3 cross-encoder reranking for benchmark queries.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional file path to write the JSON benchmark summary.",
    )
    parser.add_argument(
        "--min-mrr",
        type=float,
        default=None,
        help="Minimum required mrr@8 gate threshold.",
    )
    parser.add_argument(
        "--min-recall",
        type=float,
        default=None,
        help="Minimum required recall@8 gate threshold.",
    )
    parser.add_argument(
        "--max-p95-ms",
        type=float,
        default=None,
        help="Maximum allowed p95 latency in milliseconds gate threshold.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    from src.service import MultiRepoRAGService

    service = MultiRepoRAGService(
        data_dir=args.data_dir,
        allow_multi_instance=True,
    )
    try:
        repos = service.list_repositories()
        repo_roots = {
            r.repo_id: service.repo_manager.get_repo_root_path(r) for r in repos
        }
        samples = sample_commit_queries(
            repo_roots,
            max_samples=args.samples,
            seed=args.seed,
        )
        summary = run_benchmark(
            service,
            samples,
            top_k=args.top_k,
            rerank=args.rerank,
        )
    finally:
        service.shutdown()

    passed, gate_failures = evaluate_gates(
        summary,
        min_mrr=args.min_mrr,
        min_recall=args.min_recall,
        max_p95_ms=args.max_p95_ms,
    )
    report = {
        **summary,
        "passed": passed,
        "gate_failures": gate_failures,
    }
    serialized = json.dumps(report, indent=2)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(serialized + "\n", encoding="utf-8")

    print(serialized)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
