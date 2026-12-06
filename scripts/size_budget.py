"""Enforce ratcheted file LOC, total class method count, and function LOC budgets."""

import argparse
import ast
import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_config() -> tuple[Path, int, int, int, Path]:
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["size_budget"]
    return (
        ROOT / cfg["path"],
        int(cfg["max_file_lines"]),
        int(cfg["max_class_methods"]),
        int(cfg["max_function_lines"]),
        ROOT / cfg.get("baseline", ".quality/size-baseline.json"),
    )


def collect_oversized(
    source_root: Path,
    max_file_lines: int,
    max_class_methods: int,
    max_function_lines: int,
) -> dict[str, dict[str, int]]:
    files: dict[str, int] = {}
    classes: dict[str, int] = {}
    functions: dict[str, int] = {}

    for path in sorted(source_root.rglob("*.py")):
        rel = str(path.relative_to(ROOT)).replace("\\", "/")
        text = path.read_text(encoding="utf-8")
        line_count = len(text.splitlines())
        if line_count > max_file_lines:
            files[rel] = line_count

        tree = ast.parse(text)
        _collect_tree_sizes(
            tree,
            rel,
            max_class_methods,
            max_function_lines,
            classes,
            functions,
        )

    return {
        "files": dict(sorted(files.items())),
        "classes": dict(sorted(classes.items())),
        "functions": dict(sorted(functions.items())),
    }


def _collect_tree_sizes(
    node: ast.AST,
    rel: str,
    max_class_methods: int,
    max_function_lines: int,
    classes: dict[str, int],
    functions: dict[str, int],
    prefix: str = "",
) -> None:
    for child in getattr(node, "body", ()):
        if isinstance(child, ast.ClassDef):
            qual = f"{prefix}.{child.name}" if prefix else child.name
            methods = [
                m
                for m in child.body
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            if len(methods) > max_class_methods:
                classes[f"{rel}::{qual}"] = len(methods)
            _collect_tree_sizes(
                child,
                rel,
                max_class_methods,
                max_function_lines,
                classes,
                functions,
                prefix=qual,
            )
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qual = f"{prefix}.{child.name}" if prefix else child.name
            fn_lines = (child.end_lineno or child.lineno) - child.lineno + 1
            if fn_lines > max_function_lines:
                functions[f"{rel}::{qual}"] = fn_lines
            _collect_tree_sizes(
                child,
                rel,
                max_class_methods,
                max_function_lines,
                classes,
                functions,
                prefix=qual,
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="Regenerate .quality/size-baseline.json from current src/",
    )
    args = parser.parse_args()

    source_root, max_file, max_cls, max_fn, baseline_path = load_config()
    current = collect_oversized(source_root, max_file, max_cls, max_fn)

    if args.update_baseline:
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        print(
            f"Updated {baseline_path.relative_to(ROOT)} "
            f"(files={len(current['files'])}, "
            f"classes={len(current['classes'])}, "
            f"functions={len(current['functions'])})."
        )
        return 0

    if not baseline_path.exists():
        print(
            f"Missing {baseline_path.relative_to(ROOT)}. "
            "Run with --update-baseline first."
        )
        return 1

    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    limits = {"files": max_file, "classes": max_cls, "functions": max_fn}
    violations: list[str] = []
    for bucket, limit in limits.items():
        base_bucket: dict[str, int] = baseline.get(bucket, {})
        for key, val in current[bucket].items():
            if key not in base_bucket:
                violations.append(
                    f"NEW SIZE VIOLATION [{bucket}]: `{key}` is {val} (max {limit})"
                )
            elif val > base_bucket[key]:
                violations.append(
                    f"REGRESSED SIZE [{bucket}]: `{key}` grew {base_bucket[key]} -> {val}"
                )

    if violations:
        print("\n".join(violations))
        print(f"Found {len(violations)} size budget regression(s).")
        return 1

    print(
        f"Size budget OK (grandfathered: files={len(current['files'])}, "
        f"classes={len(current['classes'])}, functions={len(current['functions'])})."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
