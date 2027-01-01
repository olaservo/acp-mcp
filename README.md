# acp-mcp

`acp-mcp` lets Reachy Mini and other [MCP clients](https://modelcontextprotocol.io/) call agents that speak the [Agent Client Protocol](https://agentclientprotocol.com/) (ACP). Ask a question, check progress, or hang up. Follow-ups keep the same session by default.

| Goal | Setup |
| --- | --- |
| Try the bridge locally with goose | [Run](#run) · ACP v1 · port 8765 |
| Call several agents from one client | [Phone a friend](#phone-a-friend) · Windows example · port 8770 |
| Try Codex or Claude with ACP v2 Preview | [Reachy v2 guide](REACHY-V2.md) · port 8772 |
| Keep chatting until Codex answers | [Automatic voice replies](REACHY-V2.md#keep-talking-while-codex-works) · temporary Reachy profile |

## How Reachy calls an agent

```mermaid
flowchart TB
    user(["Person"]) <-->|"Speech"| app["Reachy Mini conversation app<br/>MCP client"]
    app <-->|"MCP · Streamable HTTP"| bridge["acp-mcp<br/>MCP server and ACP client"]
    bridge <-->|"ACP v1 · default<br/>WebSocket or stdio"| legacy["v1 agent<br/>goose or fast-agent"]
    bridge <-->|"ACP v2 Preview · opt-in<br/>stdio"| preview["v2 adapter and agent<br/>Codex or Claude"]
```

Choose the ACP version per agent. One bridge can run both.

- **v1 (default)** ends the turn when the agent replies to the prompt.
- **v2 Preview** acknowledges receipt with a message ID. The bridge waits for both the ID and an idle update before reporting completion.

The [Reachy voice profile](REACHY-V2.md#rehearse-on-reachy-over-ssh) checks progress for you and queues a reply during a pause. With the MCP URL alone, the client needs to check progress itself. [See what we tested](#how-we-tested).

## Run

You need Python 3.12+, `uv` and a configured goose installation. Open two terminals in the repository root. Set `GOOSE_SERVER__SECRET_KEY` to the same private value in both.

In the first terminal, start goose on `ws://127.0.0.1:3284/acp`.

```sh
goose serve
```

In the second, start the bridge and its local monitor.

```sh
uv run --frozen acp-mcp --watch
```

Connect your MCP client to `http://127.0.0.1:8765/mcp` using Streamable HTTP. Call `list_agents` and look for an idle goose session, then open the [local monitor](http://127.0.0.1:8765/watch) to follow a call.

For an MCP client that launches the bridge itself, use `uv run --frozen acp-mcp --transport stdio`. Keep goose running and pass the same key to the bridge.

## Tools

| MCP tool | When to use it |
| --- | --- |
| `list_agents` | Inspect the configured agents, sessions and permission policy. |
| `ask_agent` | Send a `prompt`. Optionally choose an `agent`, a `session`, or a new session with `new_session: true`. |
| `agent_status` | Read the latest answer, progress, tool calls and stop reason. |
| `cancel` | Ask an agent to stop. Partial output stays available. **Omitting both agent and session cancels all active calls.** |

Try `ask_agent` with `{"agent":"goose","prompt":"What does ACP stand for?"}`.

- **`running`** means the agent is still working. Pass the returned `agent` and `session` to `agent_status`. Avoid resending the prompt.
- **`idle`** means the turn ended. Check `stop_reason` and `error` before using `answer`.

<details>
<summary>Sessions, timeouts and progress</summary>

- The first configured agent is the default. Each agent has its own default session. `new_session: true` replaces that default. Supply both identifiers if agents share a session ID.
- `wait_s` controls how long the caller waits. The default is 20 seconds, or 3 seconds in the v2 launcher. Use `wait_s: 0` to return immediately after starting the turn. The conversation app gives each remote tool call 30 seconds.
- Clients that supply a `progressToken` receive MCP progress notifications every 2 seconds while waiting.
- With no arguments, `agent_status` returns one result or a `tasks` list. Results include `state` (`running`, `idle`, or `closed`), `last_activity`, `elapsed_s`, `tool_calls` and `permissions`.
- `cancel` waits up to 3 seconds. Check for `stop_reason: cancelled` to confirm the hang-up. Detached v2 work can continue.

</details>

## Sign-in

`ACP_MCP_TOKEN` protects the **client-to-bridge** HTTP connection. Set a bearer token of at least 32 characters before binding to a non-loopback address. On loopback it's optional. When set, clients must send `Authorization: Bearer <token>` or receive HTTP 401.

On Reachy, add `http://<bridge-address>:<port>/mcp` and the bearer token on the conversation app's **Tools** page. Plain HTTP exposes the token and prompts to anyone who can observe the traffic. Use **Allow insecure HTTP** only on a trusted LAN. The [SSH rehearsal](REACHY-V2.md#rehearse-on-reachy-over-ssh) keeps the bridge on loopback.

[The PowerShell launcher](scripts/serve.ps1) starts goose locally and exposes the bridge on all IPv4 interfaces on port 8770. Review its paths, secret and approval defaults before running it.

## Phone a friend

The [Windows example](friends.example.json) uses goose, Claude Code, Codex and fast-agent over stdio. Configure sign-in and permissions for each agent first. Cache the pinned adapters first for `npx.cmd --offline`. Prompts can incur provider charges.

**Working folders do not isolate agents.** Agents can inherit credentials and run tools without asking the bridge. Use each agent's own sandbox and approval settings. Keep sensitive files out of the demo folders.

<details>
<summary>Start the four-agent example in PowerShell</summary>

Run in a fresh shell with `ACP_MCP_AGENTS` unset. Check that `goose` points to the intended executable.

```powershell
$env:CLAUDE_CODE_EXECUTABLE = (Get-Command claude.exe).Source
$env:ACP_MCP_AGENTS_FILE = (Resolve-Path .\friends.example.json).Path
$env:ACP_MCP_CWD = Join-Path $HOME "reachy-friends"
foreach ($name in "goose", "claude", "codex", "fast") {
    New-Item -ItemType Directory -Force -Path (Join-Path $env:ACP_MCP_CWD $name) | Out-Null
}
uv run --frozen acp-mcp --host 127.0.0.1 --port 8770 --watch
```

To check a real agent, run the following in another terminal with the same bearer token if set. Replace `goose` with another configured name to check that agent.

```powershell
uv run --frozen python scripts/e2e.py http://127.0.0.1:8770/mcp --agent goose
```

The check requests a short reply, starts a longer turn, checks progress over another MCP connection and cancels that session. It fails if the agent finishes before cancellation.

</details>

## Configuration

<details>
<summary>Agent registry and server settings</summary>

| Variable | Purpose |
| --- | --- |
| `ACP_MCP_AGENTS` | JSON object keyed by agent name. Takes precedence over the file. |
| `ACP_MCP_AGENTS_FILE` | Path to a [JSON registry](friends.example.json). Defaults to goose over WebSocket when neither source is set. |
| `ACP_MCP_CWD` | Base for relative agent folders. Defaults to the bridge's working directory. |
| `ACP_MCP_WARM_UP` | HTTP startup opens a session for every agent. Set to `0` to connect on first use. |
| `ACP_MCP_WAIT_S` | Default wait in seconds for `ask_agent`. |
| `ACP_MCP_TOKEN` | [HTTP bearer token](#sign-in). |
| `ACP_MCP_WATCH` | Set to `1` to enable the [local monitor](#watch-the-calls). |
| `ACP_MCP_HOST`, `ACP_MCP_PORT` | Default to `127.0.0.1` and `8765`. |
| `ACP_MCP_TRANSPORT`, `ACP_MCP_LOG_LEVEL` | Default to `streamable-http` and `INFO`. |

Each registry entry can include a `description` to help the caller choose an agent.

- **WebSocket** uses `url` and optionally `token_env` to name the environment variable holding the key.
- **stdio** uses a `command` array with optional `env` and `cwd`. The session and process share a folder. The child inherits the bridge environment except for `ACP_MCP_*`. Its stderr appears in the bridge log.

Set `"protocol_version": 2` only for a [compatible stdio adapter](REACHY-V2.md#what-changes-on-the-wire). The bridge requires a v2 session handshake and rejects permission requests in this mode.

</details>

<details>
<summary>ACP v1 permissions and file access</summary>

The bridge advertises no filesystem or terminal capabilities. These rules apply only when an agent sends a permission request.

- `ACP_MCP_PERMISSION_DEFAULT` defaults to `deny`. The alternative is `allow`.
- `ACP_MCP_ALLOW_TOOLS` and `ACP_MCP_DENY_TOOLS` match comma-separated substrings of tool titles. Deny rules take priority.
- If an agent sets `file_access` or `allow_tools`, the bridge grants only matching requests, once per approval. Global deny rules still apply.

| `file_access` | Eligible file requests |
| --- | --- |
| `none` | No file approvals through this setting. |
| `read` | Read one file inside the agent's explicit `cwd`. |
| `read_write` | Also write or edit one file inside that folder. |

The file check requires a recognized name (`Read`, `read_file`, `Write`, `write_file` or `Edit`), matching ACP kind, and one `path` or `file_path`. All reported locations must stay inside the folder. For WebSocket agents, the absolute path must refer to the same files at both ends. Shell commands and unfamiliar input shapes do not qualify for file approval.

`allow_tools` grants additional permissions by exact title, for example `["orchid/play", "notes/read_note"]`. fast-agent uses `server/tool` titles. A title containing extra arguments will not match.

</details>

## Watch the calls

Start the bridge with `--watch` and open `http://127.0.0.1:<port>/watch`. To try the display without agents or model calls, run `uv run --frozen python scripts/watch_demo.py`. Add `--idle` to browse the directory.

The monitor and its JSON feed at `GET /watch/state` are loopback-only and have no sign-in. **Both expose prompts and replies.** Use an SSH tunnel for remote viewing.

<details>
<summary>Display options, phone ring and ReachySoft</summary>

| Query parameter | Effect |
| --- | --- |
| `caller=Reachy` | Label the caller. |
| `app=ws://<robot>:7860/rpc` | Show conversation text, personality and configured MCP servers from the app’s RPC connection. |
| `linger=25` | Keep panels visible for 25 seconds after the last call ends. |

The monitor shows up to four agents. The feed's `agents` array includes connection state, display name, harness, model, protocol version when known and the latest turn.

Set these optional fields on an agent in the registry.

- `display` customizes the panel. For example, `{"title":"Music teacher","color":"#7a2fb5","tools":{"notes/read_note":"Read a note"}}`. The model label comes from the session, then the command's `--model`, then `display.model`.
- `first_ask` sends an asynchronous HTTP POST on the first call. For example, `{"url":"http://<robot>/ring","json":{},"again_after_s":1800}`. It rings again after 30 minutes without a task. Optional `hold_s` delays the answer by up to 10 seconds. Failures are logged.

ReachySoft and its Songbook live in the separate `reachysoft` repository. Old `?view=reachysoft` bookmarks open the classic monitor. In ReachySoft run `python serve.py --bridge-port 8770` with your bridge port. Point the kiosk at `http://127.0.0.1:8780/` and preserve any `app`, `caller` and `linger` settings.

</details>

## How we tested

We ran these checks on **31 December 2026**.

- **Windows 11 Pro x64** (build 26300) ran the bridge with Python 3.12.8, Node.js 24.19.0, `agent-client-protocol` 1.2.0 and MCP Python SDK 1.29.1.
- **Debian 13 ARM64** ran on the robot and the separate Raspberry Pi 5.

| Environment | What we verified |
| --- | --- |
| Windows, scripted peers | Mixed v1/v2 calls, streaming, permission denial, cancellation, reconnects and stale replies. A local WebSocket peer checked v1 setup and streaming. |
| Windows, real v2 adapters | Codex 0.180.0 with codex-acp 2.18.0 answered and stopped mid-stream. Claude Code 2.1.358 with claude-agent-acp 0.120.1 opened and closed a session only. |
| Reachy Mini Wireless, app 1.3.1, Python 3.12.13 | Typed calls through the installed MCP client and an SSH tunnel checked Codex follow-up memory, progress and hang-up. |
| Reachy Mini, simulated speech | The app queued one reply after a pause and withheld a cancelled answer. **Live voice timing and tool selection remain untested.** |
| Raspberry Pi 5, Python 3.13.5, Node.js 24.24.0 | Reachy's saved LAN connection saw two fast-agent 0.11.10 sessions and Pi 1.12.0 via pi-acp 0.0.36 on v1. Session setup only. |

Keep fast-agent 0.11.10 on v1. On Windows and the Pi it claimed v2 but omitted the required `info` field. See [fast-agent #1273](https://github.com/evalstate/fast-agent/issues/1273) and the [ACP negotiation survey](https://carbonbasedcontent.com/experiments/#/index/client-surveys/2026-12-31-acp-version-negotiation).

<details>
<summary>Earlier goose checks</summary>

**1.64.0 · 17 December 2026.** WebSocket and stdio worked. Cancelling a streamed turn preserved partial output and returned `cancelled`. With `smart_approve`, goose requested shell permission and respected a denial. Sessions created through `goose serve` did not appear in `goose session list`.

**1.47.0 · 24 August 2026.** Cancellation preserved partial output but returned `end_turn`. The default mode auto-approved tools. With `approve`, a denied shell request failed and the bridge recorded its input. Sessions saw skills from `~/.config/goose/skills`. Tool updates omitted `kind` and used titles such as `shell · dir /b`.

</details>

## Development

```sh
uv sync --frozen
uv run --frozen pytest -q
uv run --frozen ruff check .
uv run --frozen ruff format --check .
```

The automated suite uses scripted agents. For a real Codex turn and hang-up, follow the [v2 test instructions](REACHY-V2.md#try-it-on-the-bridge-machine).
