# acp-mcp

An MCP server that fronts an [ACP](https://agentclientprotocol.com/) client. A voice model (or any MCP client) calls `ask_agent`, and the work is delegated to an ACP agent — goose by default — while `agent_status` exposes streamed progress and `cancel` stops a turn.

Built for the Reachy Mini conversation app's Tools page (remote Streamable-HTTP MCP servers), but any MCP client works.

## Tools

| Tool | What it does |
|---|---|
| `ask_agent(prompt, agent=None, session=None, new_session=False, wait_s=None)` | Sends one `session/prompt` and waits up to `wait_s` seconds (default 20, `ACP_MCP_WAIT_S`). If the turn ends in that time, `state` is `idle` and `answer` holds the result. Otherwise `state` is `running` and the turn carries on in the server. Reuses the agent's default session unless `session` or `new_session` says otherwise. `agent` defaults to the first one configured. |
| `agent_status(session=None)` | The current or last turn of a session, in the same shape as an `ask_agent` result: `state` (`idle`/`running`/`closed`), `answer` so far, `stop_reason`, `tool_calls`, `permissions`, `last_activity`, `elapsed_s`. With no `session`, the one used most recently. |
| `cancel(session=None)` | Sends `session/cancel`. The turn ends with the partial output kept and `cancel_requested: true`. |
| `list_agents()` | Configured agents, open sessions, permission policy. |

The default wait is 20 s because the Reachy Mini conversation app gives a remote tool call 30 s (`tool_spaces.py`, `tool_timeout_s`, v1.3.1). The app runs every tool call in the background, so the voice keeps talking during the wait.

Progress also goes out as MCP progress notifications every 2 s during the wait if the client sent a `progressToken`.

## Run

```
# terminal 1: goose as an ACP server (WebSocket at ws://127.0.0.1:3284/acp)
GOOSE_SERVER__SECRET_KEY=dev-secret goose serve

# terminal 2: this server, Streamable HTTP at http://127.0.0.1:8765/mcp
GOOSE_SERVER__SECRET_KEY=dev-secret uv run acp-mcp
```

`uv run acp-mcp --transport stdio` for MCP Inspector or a stdio client. `scripts/e2e.py` runs the sign-in, round-trip, status and cancel check against a live server. `scripts/serve.ps1` starts goose and a LAN-facing `acp-mcp` with a token.

## Sign-in

Over Streamable HTTP the server checks a fixed bearer token, `ACP_MCP_TOKEN` (at least 32 characters). A request without `Authorization: Bearer <token>` gets a 401. The token is required when `--host` is anything other than loopback, and the server will not start without it. On loopback it is optional.

In the Reachy Mini conversation app, add the server on the Tools page with the token, and tick "Allow insecure HTTP" if the URL is plain `http://` on the LAN.

## Configuration (environment)

| Variable | Meaning |
|---|---|
| `ACP_MCP_TOKEN` | Bearer token for incoming MCP requests. See Sign-in. |
| `ACP_MCP_AGENTS` | JSON, `name -> {"url": "ws://…/acp", "token_env": "…"}` or `{"command": ["goose", "acp"]}`. The first entry is the default agent. Default: goose over WebSocket on 3284, token from `GOOSE_SERVER__SECRET_KEY`. |
| `ACP_MCP_AGENTS_FILE` | Path to the same JSON. |
| `ACP_MCP_PERMISSION_DEFAULT` | `deny` (default) or `allow` — what `session/request_permission` gets when no rule matches. |
| `ACP_MCP_ALLOW_TOOLS` / `ACP_MCP_DENY_TOOLS` | Comma-separated substrings matched against the tool title. Deny wins. |
| `ACP_MCP_CWD` | `cwd` handed to `session/new`. Default: the server's working directory. |
| `ACP_MCP_WAIT_S` | How long `ask_agent` waits before returning a running turn. Default 20. |
| `ACP_MCP_HOST`, `ACP_MCP_PORT`, `ACP_MCP_TRANSPORT`, `ACP_MCP_LOG_LEVEL` | Server settings. |

The client declares no filesystem or terminal capability, so the agent does its own file and shell work.

Speaks ACP v1 through `agent-client-protocol` 1.1.0. goose 1.64.0 answers `initialize` with version 1 whatever is offered, and the SDK's v2 Preview support is under `acp.experimental`.

## Observed with goose 1.64.0 (2026-12-17)

- A cancel that lands while the model is streaming ends the turn with `stop_reason: cancelled` and the partial answer.
- Under `GOOSE_MODE=smart_approve`, goose asked permission for `shell · dir /b`. The default policy rejected it, the tool call was `failed`, and goose said so in its answer.
- Sessions created through `goose serve` do not show up in `goose session list`.
- `goose acp` over stdio works as a `{"command": [...]}` agent.

## Observed with goose 1.47.0 (2026-08-24)

- Default goose mode auto-approves tools; `session/request_permission` is only sent under `GOOSE_MODE=approve` (or `smart_approve` for non-read tools). The policy above decides those with no human present.
- A cancel that lands while the model is streaming ends the turn with the partial answer, but goose reports `stop_reason: end_turn`. Fixed by 1.64.0.
- Under `GOOSE_MODE=approve`, a denied `request_permission` makes the tool call `failed`, goose tells the caller in its answer, and the decision plus `raw_input` land in `permissions`.
- Skills in `~/.config/goose/skills` are visible inside ACP sessions. Sessions created through `goose serve` do not show up in `goose session list`, even filtered by `-w <cwd>`.
- Goose does not set `kind` on tool-call updates; titles look like `shell · dir /b …`, `write · path`, `todo: todo write`.

## Development

```
uv sync
uv run pytest
uv run ruff check . && uv run ruff format .
```
