# Public Multi-Repo Open-Source Benchmark Suites

[`public_suites.json`](./public_suites.json) defines reproducible, pinned open-source repository pairs for evaluating `code-rag-mcp` without committing any machine-local filesystem paths or private repository names.

All cloned repositories, SQLite indexes, and benchmark artifacts stay inside gitignored `data/` subdirectories (under `data/benchmarks/<suite>`).

---

## Suites

| Suite ID | Priority | Languages | Repositories | Dependency Edge | Primary Focus |
|---|---|---|---|---|---|
| **`polyglot-fullstack`** *(default)* | Primary (`cross_language: true`) | Go + TypeScript | `pocketbase/pocketbase` + `pocketbase/js-sdk` | `pocketbase-js-sdk` → `pocketbase` | Cross-language retrieval, HTTP API contract linking, `min_score` calibration, `expand="auto"` |
| `polyglot-go-python` | Primary (`cross_language: true`) | Go + Python | `ollama/ollama` + `ollama/ollama-python` | `ollama-python` → `ollama` | Go/Python HTTP API contracts, polyglot retrieval, `min_score` calibration, `expand="auto"` |
| `polyglot-rust-ts` | Primary (`cross_language: true`) | Rust + TypeScript | `meilisearch/meilisearch` + `meilisearch/meilisearch-js` | `meilisearch-js` → `meilisearch` | Rust/TypeScript HTTP API contracts, polyglot retrieval, `min_score` calibration, `expand="auto"` |
| `python-dependency` | Secondary | Python + Python | `fastapi/fastapi` + `encode/starlette` | `fastapi` → `starlette` | Symbol-level upstream expansion, compound query intent (`OpenAPI spec`, `workflow`), pre-penalty test filtering |
| `react-ecosystem` | Secondary | TypeScript + TypeScript | `reduxjs/redux` + `reduxjs/react-redux` | `react-redux` → `redux` | TypeScript/React hook & store expansion, compound query intent, `min_score` calibration |

The manifest is extensible—additional cross-language pairs can be added under `suites` in `public_suites.json` using the same structure.

---

## Quick Start: Index & Benchmark the Primary Cross-Language Suite

Use a dedicated `--data-dir` under `data/benchmarks/` so benchmark repos never mix with your working `./data` index:

```bash
# 1. Register and index both repositories from GitHub
python3 main.py --data-dir data/benchmarks/polyglot-fullstack add pocketbase https://github.com/pocketbase/pocketbase.git --type git --branch master
python3 main.py --data-dir data/benchmarks/polyglot-fullstack add pocketbase-js-sdk https://github.com/pocketbase/js-sdk.git --type git --branch master

# 2. Configure group and dependency relation
python3 main.py --data-dir data/benchmarks/polyglot-fullstack group create pocketbase-stack --repos pocketbase pocketbase-js-sdk
python3 main.py --data-dir data/benchmarks/polyglot-fullstack relation add pocketbase-js-sdk pocketbase

# 3. Run the deterministic Git-history retrieval benchmark
python3 scripts/benchmark_from_git.py \
  --data-dir data/benchmarks/polyglot-fullstack \
  --samples 100 \
  --top-k 8 \
  --seed 42 \
  --rerank \
  --output data/benchmarks/polyglot-fullstack-report.json
```

For `python-dependency` or `react-ecosystem`, substitute the suite's `--data-dir`, `repo_id`s, GitHub URLs, branch names, group name, and dependency edge from `public_suites.json`.

---

## Privacy & Git Hygiene Rules

- **Never commit local paths:** `benchmarks/` stores only public GitHub HTTPS URLs, branch names, pinned commit SHAs, and logical `repo_id`s.
- **Keep private golden sets in `data/`:** Any custom query files or benchmark output reports targeting private repositories should live under `data/benchmarks/` (already covered by `.gitignore`).
