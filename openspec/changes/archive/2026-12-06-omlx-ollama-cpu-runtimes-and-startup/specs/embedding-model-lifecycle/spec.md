# Spec Delta: embedding-model-lifecycle

## ADDED Requirements

### Requirement: Default HTTP server port 8001 with RAG_PORT override and fail-fast conflict reporting

The HTTP server (`serve` CLI subcommand and `start_server()`) SHALL default to port `8001` instead of `8000` so port `8000` remains free for local inference servers such as oMLX. When `--port` is not explicitly supplied on the CLI, `serve` SHALL honor a valid integer `RAG_PORT` environment variable (`1..65535`) and exit with a clear error message on invalid `RAG_PORT` values. When binding fails due to an occupied port (`EADDRINUSE` / `OSError`), `start_server()` / `cmd_serve()` SHALL fail fast with an actionable diagnostic naming the conflicting port and suggesting `--port` or `RAG_PORT`, and SHALL NEVER silently auto-increment to another port.

#### Scenario: Default serve port is 8001 and RAG_PORT overrides when --port is omitted

- **WHEN** `serve` runs without `--port` and without `RAG_PORT`, versus with `RAG_PORT=8010`, versus with both `RAG_PORT=8010` and `--port 8020`
- **THEN** the default port is `8001`, `RAG_PORT` sets the port to `8010` when `--port` is omitted, and explicit `--port 8020` overrides `RAG_PORT`

#### Scenario: Port conflict fails fast without auto-incrementing

- **WHEN** `serve` attempts to bind port `8001` while another process (such as another daemon or unrelated server) already listens on `8001`
- **THEN** the server does not silently shift to `8002`, prints an error identifying port `8001` and recommending `--port` or `RAG_PORT`, and exits non-zero

### Requirement: Interactive pre-startup runtime selector and optional managed oMLX launcher

Before initializing `MultiRepoRAGService` for `serve`, the CLI SHALL support fast local runtime probing, interactive TTY runtime/model selection when the embedding provider is unpinned, and optional managed `omlx` startup, while preserving strict non-interactive execution for `mcp`, non-TTY contexts, and explicit CLI/environment configurations.

- Argument parsing in `src/cli/main.py` SHALL accept `"omlx"` and `"offline"` in `--embedding-provider` choices, SHALL default `--embedding-provider` to `None` so `$EMBEDDING_PROVIDER` is honored whenever the flag is omitted, and SHALL support `--omlx-host`, `--omlx-api-key`, `--reranker-provider`, `--auto-start-runtime` (`AUTO_START_RUNTIME=1`), and `--non-interactive`.
- Fast local runtime probing (`probe_local_runtimes`) SHALL inspect loopback oMLX (`GET {omlx_base_url}/models`) and Ollama (`GET {ollama_host}/api/tags`) health/model lists with bounded short timeouts (`<= 1.0s`) and discover local binaries (`omlx` on `PATH`, `/Applications/oMLX.app/Contents/MacOS/omlx-cli`, and `ollama` on `PATH`).
- Interactive selection SHALL run ONLY for `serve` when both `stdin` and `stdout` are TTYs, `--non-interactive` is not set, and neither `--embedding-provider` nor `EMBEDDING_PROVIDER` is explicitly pinned. It SHALL read `IndexProvenanceStore(data_dir)` prior to prompting to display existing indexed provider/model provenance and warn if a different selection will trigger dense re-embedding.
- When `omlx` is selected via the interactive menu or when `--auto-start-runtime` / `AUTO_START_RUNTIME=1` is set with `omlx` configured and offline, a managed runtime launcher SHALL start `omlx serve --port <port>` (or `omlx-cli serve --port <port>`), poll `GET {base_url}/models` up to `15` seconds until ready, and clean up ONLY a child process spawned by this invocation during server shutdown (leaving pre-existing external oMLX processes running).
- `mcp` (stdio JSON-RPC), non-TTY automation, and invocations with `--non-interactive` or pinned provider settings SHALL NEVER read interactive input from `stdin` or emit interactive selection prompts to `stdout`.

#### Scenario: Interactive serve lets TTY user choose running or stopped oMLX, Ollama, or offline CPU mode

- **WHEN** a developer runs `python3 main.py serve` in an interactive terminal without `--embedding-provider`, `EMBEDDING_PROVIDER`, or `--non-interactive`
- **THEN** the CLI probes local oMLX and Ollama runtimes, shows existing `index_meta.json` provenance if present, presents numbered choices for oMLX (running or auto-startable), Ollama, and CPU `offline` mode (plus model choice when multiple models exist), and starts `MultiRepoRAGService` with the chosen runtime

#### Scenario: mcp stdio and non-TTY or pinned invocations never prompt on stdin

- **WHEN** a user or IDE runs `python3 main.py mcp`, runs `serve --embedding-provider omlx`, sets `EMBEDDING_PROVIDER=ollama`, passes `--non-interactive`, or runs in a piped non-TTY shell
- **THEN** the interactive selector is completely skipped and no interactive prompt text is written to stdout or read from stdin

#### Scenario: Managed oMLX child lifecycle cleans up spawned processes without killing external servers

- **WHEN** `serve` auto-starts a stopped `omlx` runtime itself versus connecting to an already-running `omlx` daemon
- **THEN** the CLI polls `/v1/models` until healthy, shuts down its spawned child process cleanly on exit, and leaves pre-existing external `omlx` processes untouched
