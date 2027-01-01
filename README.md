# acp-mcp

An MCP server that fronts an [ACP](https://agentclientprotocol.com/) client. A voice model (or any MCP client) calls `ask_agent`, and the work is delegated to an ACP agent — goose by default — while `agent_status` exposes streamed progress and `cancel` stops a turn.

Built for the Reachy Mini conversation app's Tools page (remote Streamable-HTTP MCP servers), but any MCP client works.

[Try the separate ACP v2 Preview setup for Reachy](REACHY-V2.md) with Codex or Claude on port 8772. Existing configurations keep using v1. See [how we tested](#how-we-tested).

## How Reachy calls an agent

```mermaid
flowchart TB
    user(["Person"]) <-->|"Speech"| app["Reachy Mini conversation app<br/>MCP client"]
    app <-->|"MCP · Streamable HTTP"| bridge["acp-mcp<br/>MCP server and ACP client"]
    bridge <-->|"ACP v1 · default<br/>WebSocket or stdio"| legacy["v1 agent<br/>e.g. goose"]
    bridge <-->|"ACP v2 Preview · opt-in<br/>stdio"| preview["v2 adapter and agent<br/>e.g. Codex or Claude"]
```

Reachy uses the same four tools for both paths. The bridge selects the ACP version per agent, so one bridge can serve both versions. With v1, the prompt reply ends the turn. With v2, the reply gives a message ID. The bridge waits for both that ID and the agent's idle update before returning the final answer.

## Tools

| Tool | What it does |
|---|---|
| `ask_agent(prompt, agent=None, session=None, new_session=False, wait_s=None)` | Sends one `session/prompt` and waits up to `wait_s` seconds (default 20, `ACP_MCP_WAIT_S`). If the turn ends in that time, `state` is `idle` and `answer` holds the result. Otherwise `state` is `running` and the turn carries on in the server. Reuses the agent's default session unless `session` or `new_session` says otherwise. `agent` defaults to the first one configured. With more than one agent configured, the tool description lists them with their `description`, and each can work on its own task at the same time. |
| `agent_status(agent=None, session=None)` | The current or last turn, in the same shape as an `ask_agent` result: `state` (`idle`/`running`/`closed`), `answer` so far, `stop_reason`, `tool_calls`, `permissions`, `last_activity`, `elapsed_s`. With `agent`, that agent's session. With neither, every agent's: one result when a single agent has been asked, otherwise a `tasks` list. |
| `cancel(agent=None, session=None)` | Sends `session/cancel` and waits up to 3 s for the turn to end. The partial output is kept, with `cancel_requested: true`. With no argument it stops every agent that is working. |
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
| `ACP_MCP_AGENTS` | JSON, `name -> {"url": "ws://…/acp", "token_env": "…"}` or `{"command": ["goose", "acp"], "cwd": "…", "env": {…}}`. Either form takes a `description`, which tells the calling model what the agent is for. The first entry is the default agent. Default: goose over WebSocket on 3284, token from `GOOSE_SERVER__SECRET_KEY`. |
| `ACP_MCP_AGENTS_FILE` | Path to the same JSON. |
| `ACP_MCP_PERMISSION_DEFAULT` | `deny` (default) or `allow` — what `session/request_permission` gets when no rule matches. |
| `ACP_MCP_ALLOW_TOOLS` / `ACP_MCP_DENY_TOOLS` | Comma-separated substrings matched against the tool title. Deny wins. |
| `ACP_MCP_CWD` | `cwd` handed to `session/new`. Default: the server's working directory. |
| `ACP_MCP_WARM_UP` | `0` to connect to an agent only when it is first asked. By default every agent is connected, and its session opened, when the server starts. On 2026-12-18 a first ask to three cold agents took 45 s, and the Reachy Mini conversation app gives a tool call 30 s. |
| `ACP_MCP_WAIT_S` | How long `ask_agent` waits before returning a running turn. Default 20. |
| `ACP_MCP_WATCH` | `1` (or `--watch`) to serve `/watch`, a page showing the agents at work. See Watch the calls. |
| `ACP_MCP_HOST`, `ACP_MCP_PORT`, `ACP_MCP_TRANSPORT`, `ACP_MCP_LOG_LEVEL` | Server settings. |

The client declares no filesystem or terminal capability, so the agent does its own file and shell work.

An agent started from a `command` inherits the server environment plus its own `env`, excluding `ACP_MCP_*` variables, so it finds the owner's sign-in and settings. Its stderr goes to this server's log, prefixed with the agent's name. On Windows, name the script itself for an npm-installed agent, for example `["npx.cmd", "-y", "@agentclientprotocol/claude-agent-acp"]`.

The bridge uses `agent-client-protocol` 1.2.0 with ACP v1 by default. goose 1.64.0 answers `initialize` with version 1 whatever is offered, and the SDK's v2 Preview support is under `acp.experimental`.

## Phone a friend

[The Windows example](friends.example.json) configures goose, Claude Code, Codex and fast-agent over stdio. Use a separate empty folder for each friend. Point the goose command at the intended binary, check the adapter versions are available in the local npm cache, and configure each agent's own permissions and sign-in before running. The sample uses the same machine for the bridge and the agents. Starting the bridge warms all four agents. Prompts can incur provider charges.

```powershell
$env:CLAUDE_CODE_EXECUTABLE = (Get-Command claude.exe).Source
$env:ACP_MCP_AGENTS_FILE = (Resolve-Path .\friends.example.json).Path
$env:ACP_MCP_CWD = Join-Path $HOME "reachy-friends"
foreach ($name in "goose", "claude", "codex", "fast") {
    New-Item -ItemType Directory -Force -Path (Join-Path $env:ACP_MCP_CWD $name) | Out-Null
}
uv run --no-sync acp-mcp --host 127.0.0.1 --port 8770
```

Leave `ACP_MCP_AGENTS` unset when using the file. This starts a local rehearsal. In a second terminal with the same token if set, run `uv run --no-sync python scripts/e2e.py http://127.0.0.1:8770/mcp --agent goose`. Repeat for each name. It expects a one-word reply, then starts a longer turn, checks it from another MCP connection and cancels only that agent and session. If the agent finishes before cancellation the check fails. Use `uv run --no-sync pytest tests/test_friends.py` for a scripted group call without real models.

Each agent's `cwd` sets the ACP session folder and, for stdio, the process folder. Relative paths resolve under `ACP_MCP_CWD`. With a WebSocket agent the same absolute path must refer to the same files on both ends for file approvals. When several agents use the same session ID, pass the agent name too. Starting over with `new_session` makes the fresh session that agent's default.

| Agent setting | Response to ACP permission requests |
| --- | --- |
| Neither `file_access` nor `allow_tools` | The global title rules apply. |
| `"none"` | Decline every request. |
| `"read"` | Allow one read inside the agent's explicit folder. |
| `"read_write"` | Also allow a single-file write or edit inside that folder. |

`allow_tools` is a list of tool titles, such as `["orchid/play", "notes/read_note"]`. A request whose whole title is on the list is allowed once, in addition to what `file_access` allows, and everything else is declined. fast-agent titles an MCP tool `server/tool`. Agents that put arguments in the title will not match.

`first_ask` sends one HTTP POST the first time the agent is asked after the server starts, for example to ring a phone: `{"url": "http://…", "json": {…}, "again_after_s": 1800}`. With `again_after_s` it is sent again once that long has passed since the last task. The task does not wait for it, and a failure is only logged. `hold_s` (up to 10) keeps the answer to that one task back until so long after it was asked, so a sound can finish first.

The file modes require an existing folder, a recognised tool name (`Read`, `read_file`, `Write`, `write_file` or `Edit`), corresponding ACP kind (`read` or `edit`), and one `path` or `file_path` in the input. All reported locations must stay inside the folder. The bridge grants only `allow_once`. Global deny rules still apply. Shell requests, missing fields and unfamiliar input shapes get no approval. Inspect actual adapter requests before relying on file operations.

**These checks cover only requests sent to the bridge.** A working directory provides no OS isolation. Agents may run tools without asking, inherit credentials or access files directly. Use their own sandbox and approval controls, restrict access to trusted clients and keep sensitive material out of the demo folders.

## Watch the calls

`http://127.0.0.1:<port>/watch` shows who is calling and a panel for each agent on the call: the program and model behind it, what it was asked, the tools it uses and its answer as it arrives. The text is large, for a small screen. Up to four agents fit. The page is off unless `ACP_MCP_WATCH=1` is set. It has no sign-in, and only a browser on the same machine can open it, using `127.0.0.1` or `localhost`. From another machine, use an SSH tunnel.

| In the page address | |
|---|---|
| `caller=Reachy` | Name of the caller. |
| `app=ws://<robot>:7860/rpc` | Also show what the Reachy Mini conversation app hears and says, its personality, and the MCP servers that personality has tools from. The servers are the ones set up, which may not all be running. The page only reads. |
| `linger=25` | Seconds the panels stay after the last agent has finished. |

An agent's optional `display` sets how its panel looks: `{"title": "Music teacher", "color": "#7a2fb5", "tools": {"notes/read_note": "Reading a note"}}`. `tools` gives tool titles plainer names. Each panel also names the agent program and its model. The program is the name it gives when it connects. The model is the one the session reports, or else the `--model` in the agent's `command`, or else `model` in `display`. fast-agent 0.10.86 does not report its model.

External displays can read the same local JSON feed at `GET /watch/state`. It returns an `agents` array with
display names, connection status, harness, model, optional protocol version and the latest turn for each agent.
The feed has the same loopback restriction as the monitor. It includes prompts and replies.

ReachySoft and its Songbook now live in the separate `reachysoft` repository. An old `?view=reachysoft`
bookmark on this server opens the classic monitor. Run `python serve.py --bridge-port 8770` in ReachySoft
and point the kiosk at `http://127.0.0.1:8780/`, preserving any `app`, `caller` and `linger` settings.
Use your actual bridge port if different.

`uv run python scripts/watch_demo.py` plays made-up calls without agents. Add `--idle` to browse the directory.

## How we tested

On 2026-12-31 we checked the bridge on Windows 11 Pro (64-bit, build 26300) with Python 3.12.8, Node.js 24.19.0, `agent-client-protocol` 1.2.0 and the MCP Python SDK 1.29.1. Both the robot and the separate Raspberry Pi 5 ran Debian 13 on ARM64.

| Setup | What we checked |
|---|---|
| Windows, automated tests | Scripted peers exercised v1 and v2 together, including streamed answers, permission denial, cancellation, reconnects and suppression of stale replies. A separate local WebSocket peer checked the v1 handshake and streaming. |
| Windows, real ACP v2 adapters | Codex 0.180.0 via codex-acp 2.18.0 answered prompts and stopped mid-stream. Claude Code 2.1.358 via claude-agent-acp 0.120.1 opened and closed a session. We sent no prompt to Claude. |
| Reachy Mini Wireless, conversation app 1.3.1, Python 3.12.13 | The installed MCP client called the Windows bridge over an authenticated SSH tunnel. Typed questions checked follow-up memory, progress and hang-up with real Codex. |
| Reachy Mini, automatic reply | We simulated a user speaking and a voice response in progress. The installed app queued one speech request after the pause. Cancelling a second call kept the partial answer out of the queue. The microphone, speaker and live voice model were off. Spoken timing and voice tool selection remain untested. |
| Raspberry Pi 5, Python 3.13.5, Node.js 24.24.0 | After restarting the v1 service, Reachy's saved LAN connection saw idle sessions for two fast-agent 0.11.10 agents and Pi 1.12.0 via pi-acp 0.0.36. This checked connectivity and session setup only. |

On Windows and the Pi, fast-agent 0.11.10 accepted v1. When offered v2 it claimed v2 but omitted the required `info` field. Keep it on v1 while [fast-agent #1273](https://github.com/evalstate/fast-agent/issues/1273) applies. See the [version survey](https://carbonbasedcontent.com/experiments/#/index/client-surveys/2026-12-31-acp-version-negotiation) for handshake evidence, including goose.

Run `uv run --frozen pytest -q` for the automated suite. The [Reachy v2 runbook](REACHY-V2.md) covers the real Codex check, silent robot setup and optional voice rehearsal.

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
