"""Fail when a docstring description exceeds its line budget.

Budgets live in `[tool.docstring_budget]`. Args/Returns/Yields/Raises sections are
not counted, so structured details are never squeezed out to fit.
"""

import ast
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECTION_HEADER = re.compile(r"^([A-Z][A-Za-z ]*):$")
UNCOUNTED_SECTIONS = {
    "Args",
    "Arguments",
    "Parameters",
    "Returns",
    "Yields",
    "Raises",
}


def description_lines(docstring: str) -> int:
    kept = []
    skipping = False
    for line in docstring.splitlines():
        header = SECTION_HEADER.match(line)
        if header:
            skipping = header.group(1) in UNCOUNTED_SECTIONS
        if not skipping:
            kept.append(line)
    return len("\n".join(kept).rstrip().splitlines())


def load_budgets() -> tuple[Path, int, int]:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"][
        "docstring_budget"
    ]
    return (
        ROOT / config["path"],
        config["max_function_lines"],
        config["max_class_lines"],
    )


def check_file(path: Path, max_function: int, max_class: int) -> list[str]:
    findings = []
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        docstring = ast.get_docstring(node)
        if docstring is None:
            continue
        is_function = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        limit = max_function if is_function else max_class
        lines = description_lines(docstring)
        if lines > limit:
            name = getattr(node, "name", "<module>")
            line = getattr(node, "lineno", 1)
            findings.append(
                f"{path.relative_to(ROOT)}:{line}: DOCBUDGET `{name}` docstring is {lines} lines (max {limit})"
            )
    return findings


def main() -> int:
    source, max_function, max_class = load_budgets()
    findings = [
        finding
        for path in sorted(source.rglob("*.py"))
        for finding in check_file(path, max_function, max_class)
    ]
    print("\n".join(findings) if findings else "Docstring budget OK.")
    if findings:
        print(f"Found {len(findings)} docstring budget violations.")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
