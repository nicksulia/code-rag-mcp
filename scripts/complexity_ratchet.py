"""Enforce ratcheted cognitive complexity ceiling via complexipy.

Every function over `[tool.complexipy].max_complexity_allowed` must appear in
`.quality/complexity-baseline.json` and stay at or below its recorded ceiling.
"""

import argparse
import json
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_config() -> tuple[list[str], int, Path]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    cx = data["tool"]["complexipy"]
    paths = list(cx.get("paths", ["src"]))
    max_allowed = int(cx.get("max_complexity_allowed", 15))
    baseline_rel = cx.get("baseline", ".quality/complexity-baseline.json")
    return paths, max_allowed, ROOT / baseline_rel


def measure_complexity(paths: list[str], max_allowed: int) -> dict[str, int]:
    cx_bin = Path(sys.executable).parent / "complexipy"
    exe = str(cx_bin) if cx_bin.exists() else "complexipy"
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
        out_path = Path(tmp.name)
    try:
        cmd = [
            exe,
            *paths,
            "--max-complexity-allowed",
            str(max_allowed),
            "--output-format",
            "json",
            "--output",
            str(out_path),
            "--quiet",
        ]
        subprocess.run(cmd, cwd=ROOT, check=False, capture_output=True, text=True)
        entries = json.loads(out_path.read_text(encoding="utf-8"))
    finally:
        out_path.unlink(missing_ok=True)

    # Disambiguate nested/same-name functions within the same file deterministically.
    raw_entries = sorted(
        entries,
        key=lambda e: (e["path"], int(e["line_start"]), e["function_name"]),
    )
    over_limit: dict[str, int] = {}
    counts: dict[tuple[str, str], int] = {}
    for entry in raw_entries:
        cc = int(entry["complexity"])
        if cc <= max_allowed:
            continue
        rel = entry["path"].replace("\\", "/")
        fn = entry["function_name"]
        idx = counts.get((rel, fn), 0) + 1
        counts[(rel, fn)] = idx
        key = f"{rel}::{fn}" if idx == 1 else f"{rel}::{fn}#{idx}"
        over_limit[key] = cc
    return dict(sorted(over_limit.items()))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="Regenerate .quality/complexity-baseline.json from current src/",
    )
    args = parser.parse_args()

    paths, max_allowed, baseline_path = load_config()
    current = measure_complexity(paths, max_allowed)

    if args.update_baseline:
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        print(
            f"Updated {baseline_path.relative_to(ROOT)} "
            f"({len(current)} functions over CC>{max_allowed})."
        )
        return 0

    if not baseline_path.exists():
        print(
            f"Missing {baseline_path.relative_to(ROOT)}. "
            "Run with --update-baseline first."
        )
        return 1

    baseline: dict[str, int] = json.loads(baseline_path.read_text(encoding="utf-8"))
    violations: list[str] = []
    for key, cc in current.items():
        if key not in baseline:
            violations.append(
                f"NEW COMPLEXITY: `{key}` has CC={cc} (max {max_allowed})"
            )
        elif cc > baseline[key]:
            violations.append(
                f"REGRESSED COMPLEXITY: `{key}` increased CC {baseline[key]} -> {cc}"
            )

    if violations:
        print("\n".join(violations))
        print(f"Found {len(violations)} cognitive complexity regression(s).")
        return 1

    print(
        f"Complexity ratchet OK ({len(current)} grandfathered <= baseline, "
        f"0 new violations over CC>{max_allowed})."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
