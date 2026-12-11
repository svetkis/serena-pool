# serena-pool

Project-aware pooling proxy for [Serena](https://github.com/oraios/serena) MCP servers.

Serena has no built-in pooling: a `stdio` server dies with every client session, so each
new session pays a cold start for the language servers behind it. `serena-pool` keeps
warm, per-project Serena instances alive between sessions and shares them across clients
(Codex, ZCode, Claude Code, ...) through a lightweight `stdio <-> streamable-http` bridge.

## How it works

The proxy is a single-file Python program you register as an MCP server (stdio) in your
client:

- detects the project root from the working directory (`.serena/project.yml` or `.git`
  upwards, fallback: cwd);
- keys each instance by `(project path, context)` in a registry, takes the first free port
  in the configured window and guards the spawn with a cross-process file lock;
- starts `serena start-mcp-server --transport streamable-http --project <path>` in the
  background as a detached, hidden-window process; the proxy answers `initialize` and `ping`
  itself, so the client session is up before Serena is; a `tools/call` that arrives during a
  cold start waits `ready_timeout` and then answers `still starting - retry the call`;
- writes a lease with a heartbeat; a detached reaper kills instances that received no
  fresh leases for `ttl_seconds`;
- bridges MCP JSON-RPC both ways (POST + SSE, session ids, `202` notifications,
  server pings);
- if the backing server dies, transparently restarts it and reopens the session —
  the client never notices;
- enforces a per-request deadline (`request_timeout`); a timed-out request is answered with
  an error and is not retried, because the tool may already have run;
- cancels an in-flight request on `notifications/cancelled` (and forwards the cancellation
  to Serena); no answer is sent for a cancelled request;
- adds one tool of its own, `pool_health`: `ready` / `starting` / `failed`, port, pid,
  uptime;
- renames known argument typos (`file` → `relative_path`, `pattern` → the pattern argument
  of the tool) and appends a warning to the answer when an argument path lies outside the
  project root.

The client sees `serena-pool` as the MCP server: the proxy holds the session to Serena, so
`serverInfo` and `instructions` come from the proxy and the tool list is Serena's plus
`pool_health`.

The same project can hold separate instances per client context (`codex`, `zcode`, ...)
— see `SERENA_POOL_CONTEXT` below. State lives in `~/.serena/pool/`:

| dir | contents |
|---|---|
| `registry/` | one JSON per live instance (key, port, pid, context) |
| `locks/` | cross-process spawn locks |
| `leases/` | heartbeat files, one per connected proxy |
| `logs/` | per-instance serena logs + reaper log |

## Install

Requires Python 3.10+ and [Serena](https://github.com/oraios/serena) on `PATH` or at
`~/.local/bin/serena.exe`. The only dependency is `httpx`.

Run directly from git with [uv](https://docs.astral.sh/uv/):

    uvx --from git+https://github.com/svetkis/serena-pool serena-pool

or clone and run with any interpreter that has `httpx`:

    git clone https://github.com/svetkis/serena-pool
    pip install httpx
    python serena_pool_proxy.py

## Client configuration

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.serena]
command = "C:\\path\\to\\python.exe"          # any python with httpx
args = ["C:\\path\\to\\serena_pool_proxy.py"]
```

ZCode (`~/.zcode/cli/config.json`) or any Claude-style MCP config:

```json
{
  "mcp": {
    "servers": {
      "serena": {
        "type": "stdio",
        "command": "uvx",
        "args": ["--from", "git+https://github.com/svetkis/serena-pool", "serena-pool"],
        "env": { "SERENA_POOL_CONTEXT": "zcode" }
      }
    }
  }
}
```

## Configuration

Global config: `~/.serena/pool/config.json` (created with defaults on first run).

| key | default | meaning |
|---|---|---|
| `ttl_seconds` | `1200` | idle time without fresh leases before the reaper kills an instance |
| `port_base` / `port_range` | `24500` / `200` | port window for pool instances |
| `context` | `"codex"` | Serena context (`--context`) for spawned servers |
| `serena_exe` | `""` | explicit path to the `serena` executable; empty = autodetect |
| `extra_args` | `[]` | extra args for `serena start-mcp-server` |
| `start_timeout` | `90` | seconds to wait for the server port to open |
| `request_timeout` | `600` | per-request deadline through the bridge, seconds (`0` disables) |
| `ready_timeout` | `15` | how long a `tools/call` waits for a starting instance before answering `still starting`, seconds (`0` waits without a limit) |

On Windows Serena's web dashboard defaults to an `app` window (pywebview + WebView2),
and Serena creates that viewer for **every** instance, even with
`web_dashboard_open_on_launch: false`: pywebview shows the window hidden-for-a-moment
(`Show()` with `Opacity = 0`, then `Hide()`), which can steal focus, and each viewer adds
six `msedgewebview2.exe` processes (~300 MB). A pool multiplies this per project. For pooled
instances either add `--enable-web-dashboard false` to `extra_args` (no dashboard at all) or
set `web_dashboard_interface: browser` in `~/.serena/serena_config.yml` (the dashboard is
then opened only on demand, in a browser).

Environment:

- `SERENA_POOL_CONTEXT` — overrides `context` for this proxy invocation without touching
  the shared config. Instances are keyed per (project, context) pair, so Codex and ZCode
  opening the same project each get their own Serena instance with the right tool set.
- `SERENA_POOL_DIR` — state directory instead of `~/.serena/pool` (tests, a second pool).

## CLI

    python serena_pool_proxy.py status [--json]
    python serena_pool_proxy.py ensure <project>
    python serena_pool_proxy.py stop <project>
    python serena_pool_proxy.py stop --all
    python serena_pool_proxy.py restart <project>

- `status` lists the registry with the real state of each process. `--json` prints an array
  of objects with the fields `key`, `project`, `context`, `port`, `pid`, `pidAlive`,
  `listens`, `memoryMB`, `uptimeSeconds`, `leases`; the field names are a contract for
  tooling. `memoryMB` is the working set of the whole process tree: the `serena.exe`
  launcher is only a shim, Serena itself and its language servers run as children.
- `ensure` starts an instance and prints its port: a warm-up before a session.
- `stop` kills the instances of one project (any context), `--all` kills every instance.
- `restart` stops and starts again: an instance started before a build can hold a stale
  project model.

A project path may be the project root or any directory inside it. With `uvx`, replace
`python serena_pool_proxy.py` with `uvx --from git+https://github.com/svetkis/serena-pool serena-pool`.

## Smoke test

    python examples/pool_test_client.py <project_dir>

Runs `initialize` → `tools/list` → a tool call → `pool_health` through the proxy and prints each step.

## Tests

Windows only (the proxy uses Win32 process APIs). From the repo root:

    pip install -e .[dev]
    python -m pytest tests -q

The suite spawns stub MCP backends (`tests/stub_backend.py`) as real processes and drives the
proxy through stdio: cold start, cancellation, backend death, CLI, the registry and argument
handling. Each test gets its own pool under a temp directory and sets `SERENA_POOL_DIR`, so
`~/.serena` is never touched; the real Serena is not started.

## Platform status

Windows-first: process control uses `msvcrt` locks, `taskkill /T`, hidden-window creation
flags and `pythonw.exe` for the detached reaper. Linux/macOS support is not implemented
yet; patches welcome.

## License

MIT. This project is an independent process that talks to Serena over its public MCP
interface; it contains no Serena code. Serena itself is GPL-3.0-or-later since v2.0.0
(SolidLSP remains MIT).
