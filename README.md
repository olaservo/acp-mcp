# acp-mcp

An MCP server that fronts an [ACP](https://agentclientprotocol.com/) client. A voice model (or any MCP client) calls `ask_agent`, and the work is delegated to an ACP agent — goose by default — while `agent_status` exposes streamed progress and `cancel` stops a turn.

Built for the Reachy Mini conversation app's Tools page (remote Streamable-HTTP MCP servers), but any MCP client works.

## Tools

| Tool | What it does |
|---|---|
| `ask_agent(prompt, agent="goose", session=None, new_session=False, timeout_s=None)` | Sends one `session/prompt` and blocks until the turn ends. Returns `answer`, `stop_reason`, `tool_calls`, `permissions`, `elapsed_s`, `session`. Reuses the agent's default session unless `session` or `new_session` says otherwise. On `timeout_s` it cancels and returns what was streamed. |
| `agent_status(session)` | `state` (`idle`/`running`/`closed`), the current or last turn with the partial answer so far, tool calls, permission decisions. |
| `cancel(session)` | Sends `session/cancel`. The turn ends with the partial output kept and `cancel_requested: true`. |
| `list_agents()` | Configured agents, open sessions, permission policy. |

Progress also goes out as MCP progress notifications every 2 s if the client sent a `progressToken`.

## Run

```
# terminal 1 — goose as an ACP server (WebSocket at ws://127.0.0.1:3284/acp)
GOOSE_SERVER__SECRET_KEY=dev-secret goose serve

# terminal 2 — this server, Streamable HTTP at http://127.0.0.1:8765/mcp
GOOSE_SERVER__SECRET_KEY=dev-secret uv run acp-mcp
```

`uv run acp-mcp --transport stdio` for MCP Inspector or a stdio client. `scripts/e2e.py` runs the round-trip / status / cancel check against a live server.

## Configuration (environment)

| Variable | Meaning |
|---|---|
| `ACP_MCP_AGENTS` | JSON, `name -> {"url": "ws://…/acp", "token_env": "…"}` or `{"command": ["goose", "acp"]}`. Default: goose over WebSocket on 3284, token from `GOOSE_SERVER__SECRET_KEY`. |
| `ACP_MCP_AGENTS_FILE` | Path to the same JSON. |
| `ACP_MCP_PERMISSION_DEFAULT` | `deny` (default) or `allow` — what `session/request_permission` gets when no rule matches. |
| `ACP_MCP_ALLOW_TOOLS` / `ACP_MCP_DENY_TOOLS` | Comma-separated substrings matched against the tool title. Deny wins. |
| `ACP_MCP_CWD` | `cwd` handed to `session/new`. Default: the server's working directory. |
| `ACP_MCP_HOST`, `ACP_MCP_PORT`, `ACP_MCP_TRANSPORT`, `ACP_MCP_LOG_LEVEL` | Server settings. |

The client declares no filesystem or terminal capability, so the agent does its own file and shell work.

## Observed with goose 1.47.0 (2026-08-24)

- Default goose mode auto-approves tools; `session/request_permission` is only sent under `GOOSE_MODE=approve` (or `smart_approve` for non-read tools). The policy above decides those with no human present.
- A cancel that lands while the model is streaming ends the turn with the partial answer, but goose reports `stop_reason: end_turn` rather than `cancelled` — its cancel check runs at the top of the next stream event, and a cancelled stream yields none. Use `cancel_requested` from this server to tell.
- Under `GOOSE_MODE=approve`, a denied `request_permission` makes the tool call `failed`, goose tells the caller in its answer, and the decision plus `raw_input` land in `permissions`.
- Skills in `~/.config/goose/skills` are visible inside ACP sessions. Sessions created through `goose serve` do not show up in `goose session list`, even filtered by `-w <cwd>`.
- Goose does not set `kind` on tool-call updates; titles look like `shell · dir /b …`, `write · path`, `todo: todo write`.

## Development

```
uv sync
uv run pytest
uv run ruff check . && uv run ruff format .
```
