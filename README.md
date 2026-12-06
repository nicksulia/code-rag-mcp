# Multi-Repository Code Search Engine

Search and navigate across multiple code repositories at once from your AI coding assistant. Connect over [MCP](#mcp) to search code, inspect symbol definitions and call hierarchies, trace cross-repo impact, generate repository maps, and read files. Manage repositories from the [Web UI or CLI](#cli--web-ui).

## Quick Start

Requires **Python 3.12+** (no third-party packages required; `git` is only needed for remote Git URLs) and one embedding runtime:

- **oMLX** *(recommended on Apple Silicon Macs)* — local Metal server (`omlx serve --port 8000`).
- **[Ollama](https://ollama.com)** — local runtime with `qwen3-embedding:0.6b` (default when unconfigured).
- **Offline CPU** — built-in local encoder (`--embedding-provider offline`), no external runtime needed.

1. **Prepare an embedding runtime** (skip if using Offline CPU):

   ```bash
   # Option A: oMLX (Apple Silicon)
   omlx serve --port 8000

   # Option B: Ollama
   ollama pull qwen3-embedding:0.6b
   ```

2. **Start the server** (Web UI, REST API, and MCP endpoint at `http://127.0.0.1:8001`):

   ```bash
   python3 main.py serve
   ```

   In an interactive terminal, `serve` detects local oMLX/Ollama runtimes and lets you choose **oMLX** (connecting or auto-starting it), **Ollama**, or **Offline CPU**. For scripts or CI, pass global flags before `serve` and server flags after:

   ```bash
   python3 main.py --embedding-provider offline serve --non-interactive
   ```

3. **Add and index your repositories** from the Web UI at `http://127.0.0.1:8001`, or from the CLI before starting `serve`:

   ```bash
   # Local directory (pass --embedding-provider <omlx|ollama|offline> before `add` if not using Ollama)
   python3 main.py add my-app /path/to/my-app

   # Git repository (defaults to branch `main`; pass --branch <name> if different)
   python3 main.py add nest https://github.com/nestjs/nest.git --type git --branch master
   ```

4. **Connect your AI assistant** (Claude Code, Cursor, Windsurf, Antigravity, etc.) and restart it:

   ```json
   {
     "mcpServers": {
       "multi-repo-code-rag": { "url": "http://127.0.0.1:8001/mcp" }
     }
   }
   ```

5. **Ask your assistant about your code**, e.g. *"Use multi-repo-code-rag to find where users are authenticated."*

## MCP

Your AI assistant gets 12 tools over Streamable HTTP at `POST /mcp` (or over stdio via `python3 main.py mcp`):

| Tool | What it does |
|---|---|
| `search_codebases` | Hybrid semantic + keyword search across repos/groups, with optional dependency expansion, reranking, deduplication (`session_id`), diversification (`diversify`), and `token_budget` |
| `get_symbol_definition` | Find a symbol's definition, file, lines, docstring, implementation, and co-changed files |
| `get_call_hierarchy` | Inspect incoming callers, outgoing callees, and co-changed files for a symbol |
| `get_cross_repo_api_links` | List client-to-server HTTP, event, env-config, and DB table links across repos |
| `trace_cross_repo_impact` | Trace upstream and downstream cross-repo impact for a symbol, route, event, env key, or table |
| `get_repo_map` | Generate a token-budgeted architectural outline of symbols across repos |
| `list_repositories` | List registered repos with counts, branch, sync status, and assigned `ssh_key_id` |
| `update_repository` | Change a repo's branch, URL/path, name, or `ssh_key_id`, with optional re-sync |
| `sync_repository` | Incrementally re-index a repo (optional `force` or `local_only`) |
| `manage_repository_relations` | Create/delete repo groups, manage group membership, and add/remove `depends_on` edges |
| `get_repository_relations` | Inspect group memberships, dependencies, and dependents |
| `read_file` | Read the full text of a file inside a registered repository |

**Securing `/mcp`**: Start `serve` with `--mcp-token <token>` (or `MCP_AUTH_TOKEN`) to require `Authorization: Bearer <token>`. When exposing the server beyond localhost, always enable a token and put it behind TLS or an SSH tunnel.

## CLI & Web UI

- **Web UI**: Open `http://127.0.0.1:8001` while `serve` is running to search, inspect symbols and cross-repo impact, browse repo maps, manage repos/groups/SSH keys, export/import project configs, and check model status.
- **CLI**: Run `python3 main.py --help` (or `python3 main.py <command> --help`) for all commands. While `serve` is running, `search`, `list`, `sync`, and `unload` automatically talk to the running server instead of loading a second model. To run `add`, `update`, `group`, or `relation` from the CLI, stop `serve` first (or perform those actions in the Web UI / via MCP).

## Runtimes & Optional Reranking

- **oMLX** (`EMBEDDING_PROVIDER=omlx`): Uses `Qwen3-Embedding-0.6B` at `http://127.0.0.1:8000/v1` (memory managed by oMLX).
- **Ollama** (`EMBEDDING_PROVIDER=ollama`): Uses `qwen3-embedding:0.6b` at `http://localhost:11434`. Loads on first use and unloads after 30s idle (configure with `EMBEDDING_KEEP_ALIVE` or release immediately with `python3 main.py unload`). Pass `--auto-pull` to `serve` or `sync` to pull missing models automatically.
- **Offline CPU** (`EMBEDDING_PROVIDER=offline`): Built-in local encoder with no external server.
- **Switching models**: Changing provider or model automatically re-embeds affected repositories without re-parsing files. Searches return HTTP `503` while re-indexing runs.
- **Optional Reranking**: Off by default. Enable per query (`rerank=true`) or globally (`RERANKER_ENABLED=true`). Supports `omlx` (`Qwen3-Reranker-0.6B`, default when using oMLX), `ollama` (`dengcao/Qwen3-Reranker-0.6B:Q8_0`), or optional CPU `onnx` (requires `flashrank`). Falls back cleanly to standard search ranking on error or timeout.

## Configuration

CLI flags override environment variables. Global flags (`--data-dir`, `--embedding-provider`, `--embedding-model`, `--omlx-host`, `--ollama-host`, `--omlx-api-key`, `--reranker-provider`, `--keep-alive`, `-v`) go **before** the subcommand; `serve` flags (`--port`, `--mcp-token`, `--auto-start-runtime`, `--non-interactive`) go **after** `serve`.

| Variable | Purpose |
|---|---|
| `RAG_DATA_DIR` | Data directory (default `./data`); `--data-dir` overrides |
| `RAG_PORT` | Server port for `serve` (default `8001`, keeping `8000` free for oMLX); `--port` overrides |
| `EMBEDDING_PROVIDER` | `ollama` (default), `omlx`, `offline`, `unsloth` / `vllm`, `gemini`, or `openai`; `--embedding-provider` overrides |
| `OMLX_HOST` | oMLX server URL (default `http://127.0.0.1:8000/v1`); `--omlx-host` overrides |
| `OLLAMA_HOST` | Ollama server URL (default `http://localhost:11434`); `--ollama-host` overrides |
| `RERANKER_ENABLED` | Set to `true` to enable cross-encoder reranking by default |
| `MCP_AUTH_TOKEN` | Bearer token required on `/mcp`; `--mcp-token` overrides |

<details>
<summary>Provider, reranker, and advanced environment variables</summary>

| Variable | Purpose |
|---|---|
| `OMLX_BASE_URL` | Alias for `OMLX_HOST` |
| `OMLX_EMBEDDING_MODEL`, `OMLX_API_KEY` | oMLX embedding model (default `Qwen3-Embedding-0.6B`) and optional Bearer key (`--embedding-model` / `--omlx-api-key`) |
| `OLLAMA_EMBEDDING_MODEL` | Ollama embedding model (default `qwen3-embedding:0.6b`); `--embedding-model` overrides |
| `AUTO_START_RUNTIME` | Set to `1` to auto-start `omlx serve` when `omlx` is selected and offline (`serve --auto-start-runtime`) |
| `EMBEDDING_KEEP_ALIVE` | Ollama residency policy: `0`, `30s` (default), `5m`, or `always` (`--keep-alive`) |
| `RERANKER_PROVIDER` | `omlx`, `ollama`, or `onnx` / `cpu` / `flashrank` (`--reranker-provider`) |
| `OMLX_RERANKER_MODEL` | oMLX reranker model (default `Qwen3-Reranker-0.6B`) |
| `OLLAMA_RERANKER_MODEL` | Ollama reranker model (default `dengcao/Qwen3-Reranker-0.6B:Q8_0`) |
| `ONNX_RERANKER_MODEL`, `ONNX_CACHE_DIR` | Optional CPU ONNX reranker model (default `ms-marco-MiniLM-L-12-v2`) and cache dir |
| `GEMINI_API_KEY`, `OPENAI_API_KEY` | API keys for `gemini` / `openai` embedding providers |
| `UNSLOTH_URL` / `OPENAI_BASE_URL`, `UNSLOTH_EMBEDDING_MODEL`, `UNSLOTH_API_KEY` | OpenAI-compatible embedding server settings for `unsloth` / `vllm` |
| `VERBOSE`, `LOG_LEVEL=DEBUG` | Enable debug logging (`-v` / `--verbose` / `--debug`) |

</details>

## Development & Benchmarks

- **Specifications**: Maintained in `openspec/` ([OpenSpec](https://github.com/Fission-AI/openspec)).
- **Benchmarks**: Evaluate retrieval quality and latency from Git history via `scripts/benchmark_from_git.py`, or run reproducible open-source suites documented in [benchmarks/README.md](benchmarks/README.md).
- **Tests**:

  ```bash
  # Python unit tests (Python 3.12+)
  python3 -m unittest discover -s tests -p "test_*.py" -v

  # Browser UI checks (requires Node.js and Chrome; set CHROME_BIN on Linux/Windows)
  node tests/test_web_repo_sync.mjs
  ```
