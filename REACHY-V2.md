# Reachy with ACP v2 Preview

Reachy still calls the same four MCP tools over Streamable HTTP. The bridge talks ACP v2 to local Codex or Claude adapters over stdio. This profile uses port 8772. Keep the existing v1 service on its own port and choose one bridge at a time in the conversation app.

## Try it on the bridge machine

In this checkout with Python 3.12+, uv, Node.js and your usual adapter sign-in, run

```powershell
uv run --frozen python scripts/reachy_v2.py
```

This starts Codex on loopback. You can choose `--friend claude` or `--friend both`. In a pair, Codex gets calls that omit the agent name. The launcher looks in `npm root -g` for the installed adapter packages. Use `--npm-root PATH` to point at another node_modules directory. It never installs an adapter. These versions ran on Windows.

| Adapter | What was checked |
| --- | --- |
| `@agentclientprotocol/codex-acp@2.18.0` | v2 initialization, session setup, streamed text, status across MCP connections and confirmed cancellation |
| `@agentclientprotocol/claude-agent-acp@0.120.1` | v2 initialization, session setup and close |

Open [the local monitor](http://127.0.0.1:8772/watch) on the same computer. Wait for an open session before asking the first question. With v2 the monitor only lists a friend once a session is ready. Check the server log if a friend never appears. Some adapters may take longer to start than the voice app's request timeout.

To exercise a freshly started instance, run the following in another terminal. This uses the signed-in account for two real turns, a greeting and a counting request interrupted by a hang-up. The check makes a new MCP connection for every tool call. If the server requires a token, use the same `ACP_MCP_TOKEN` or supply the same `--token-file` to the check.

```powershell
uv run --frozen python scripts/check_v2.py --agent codex
```

For an offline check, run `uv run --frozen pytest -q tests/test_preview.py`. It uses scripted stdio peers only.

## Connect the robot

1. Stop the loopback instance with Ctrl+C. Use a private network and a bearer token of at least 32 characters. Keep the token outside the repository. Use a dedicated token file or the bridge's existing `ACP_MCP_TOKEN` environment setting.
2. Start the server on the bridge machine. Use `--host 0.0.0.0` only on a trusted LAN with appropriate firewall rules. It listens on all IPv4 interfaces. You can bind a single LAN address instead, in which case the loopback-only monitor will be unavailable.
3. In the Reachy Mini conversation app's Tools page, add `http://<bridge-LAN-address>:8772/mcp` and set its bearer token. Plain HTTP exposes the token and prompts to anyone who can observe that traffic. Prefer an HTTPS endpoint where available. For trusted local testing only, the app has an Allow insecure HTTP option.
4. Disable the other bridge in the test profile so the tool names do not collide. Ask Reachy to call Codex, check progress, then say “never mind” during a longer answer. To switch back, disable this entry, re-enable the original and stop the v2 process. No robot code or service installation is required.

This example reads the existing token file.

```powershell
uv run --frozen python scripts/reachy_v2.py --host 0.0.0.0 --token-file "$HOME/.acp-mcp-token"
```

The monitor is local and unauthenticated. The launcher creates separate working folders under `~/reachy-v2/` or the supplied `--workspace`. Each adapter inherits the owner's sign-in environment with `ACP_MCP_*` stripped. The bridge refuses all v2 permission requests. Working folders and permission replies cannot constrain actions an adapter takes on its own. Set restrictions in the agent itself before giving it unattended access.

## What changes on the wire

- `session/prompt` returns a user message ID when the prompt is inserted. The bridge waits for both that reply and the end of foreground work. The two can arrive in either order. The default voice wait is three seconds in this launcher. Override it with `ACP_MCP_WAIT_S`. A short wait never resends a prompt.
- `agent_status` returns the partial or final answer, plus `protocol_version`, `message_id`, `acp_state` and `background_count`. A null count means unreported. Zero means the latest state had an empty background list. Idle ends the voice turn even if detached work remains. Only agent text feeds the spoken answer.
- `cancel` requests foreground cancellation. A hang-up before submission prevents the send. A held prompt can end with a cancellation error before receiving an ID. Check `stop_reason` for confirmation. Detached work can continue.
- One voice turn at a time per session. Use the existing `new_session` option for independent work. No replay, automatic retries, background result announcements or tool-level cancellation. A stuck turn expires after 15 minutes and drops that friend's connection, closing its other sessions too.

For an existing `ACP_MCP_AGENTS_FILE`, set `"protocol_version": 2` on individual stdio entries with `"file_access": "none"` and no allowed tools. Use the regular `uv run --frozen acp-mcp` command for custom registries. The dedicated launcher supplies its own registry. V1 remains the default, including for WebSocket goose. A v2 entry requires a valid v2 reply with session support. No automatic downgrade. Keep goose 1.64.0 and fast-agent 0.11.5 or 0.11.10 on v1 given the [handshake results](https://carbonbasedcontent.com/experiments/#/index/client-surveys/2026-12-31-acp-version-negotiation).

See [v2 initialization](https://agentclientprotocol.com/protocol/v2/initialization) and [prompt lifecycle](https://agentclientprotocol.com/protocol/v2/prompt-lifecycle).
