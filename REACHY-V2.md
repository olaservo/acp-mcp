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

The launcher respects `CLAUDE_CODE_EXECUTABLE`, then looks for `claude` on PATH. If neither is available, the adapter uses its bundled CLI. This matters because Claude ACP 0.120.1 ships with Claude Code 2.1.355. The native CLI checked here was 2.1.358. Codex ACP 2.18.0 includes Codex 0.180.0 and honors `CODEX_PATH` for an explicit override. These versions were checked on 2026-12-31.

Open [the local monitor](http://127.0.0.1:8772/watch) on the same computer. Wait for an open session before asking the first question. With v2 the monitor only lists a friend once a session is ready. Check the server log if a friend never appears. Some adapters may take longer to start than the voice app's request timeout.

To exercise a freshly started instance, run the following in another terminal. This uses the signed-in account for two real turns, a greeting and a counting request interrupted by a hang-up. The check makes a new MCP connection for every tool call. If the server requires a token, use the same `ACP_MCP_TOKEN` or supply the same `--token-file` to the check.

```powershell
uv run --frozen python scripts/check_v2.py --agent codex
```

For an offline check, run `uv run --frozen pytest -q tests/test_preview.py`. It uses scripted stdio peers only.

## Rehearse on Reachy over SSH

For a temporary profile on a wireless Reachy Mini with the v1.3.1 conversation app, start a fresh Codex bridge on loopback. Set the same private `ACP_MCP_TOKEN` in both terminals. Use a trusted SSH host with a verified key. Leave the robot idle and keep its normal app stopped during the rehearsal.

```powershell
# Terminal 1
uv run --frozen python scripts/reachy_v2.py

# Terminal 2 (use your SSH host alias)
python scripts/reachy_voice.py reachy
```

The default check loads the temporary profile and verifies Codex v2 without starting audio or motion. It uses an SSH tunnel on port 8772. No saved Tools entries change.

Only when the room is ready, run `python scripts/reachy_voice.py reachy --live`. The robot can wake and move. The app sends microphone audio to its configured voice service and uses the signed-in Codex account. Camera tools and memory are disabled. The helper runs outside the daemon's app manager and requests shutdown after two minutes by default. Add `--minutes 5` to allow a longer conversation.

### Keep talking while Codex works

1. Say “Ask Codex to think of three names for a robot jazz band and pick its favorite.”
2. Change the subject while it works. Try “Reachy, what instrument would you play?” You can keep talking without asking for progress.
3. Listen for Reachy to tell you which name Codex picked when there is a pause. Check the [monitor](http://127.0.0.1:8772/watch) for the actual answer.
4. To try a hang-up, ask Codex to count to 600, then say “Hang up on Codex.” Reachy should withhold the unfinished count. Stop the bridge with Ctrl+C afterwards.

The temporary profile loads [phone_codex](scripts/phone_codex.py) as an external conversation app tool. It sends one question with `wait_s=0`. The app runs the tool in the background while the tool checks `agent_status` about once a second. Only a completed foreground reply goes to the app for speech. The tool waits for a brief pause using Reachy's listening signal. The app queues the spoken follow-up behind its current response. The voice model chooses the wording.

One call can be pending. Ask for status or cancel it by voice. A follow-up uses the same Codex session. The app and bridge must remain connected. There is no replay after a disconnect or announcement for detached work. This behavior belongs to the temporary voice profile. Adding the MCP URL alone leaves the normal conversation app unchanged.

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

For an existing `ACP_MCP_AGENTS_FILE`, set `"protocol_version": 2` on individual stdio entries with `"file_access": "none"` and no allowed tools. Use the regular `uv run --frozen acp-mcp` command for custom registries. The dedicated launcher supplies its own registry. V1 remains the default, including for WebSocket goose. A v2 entry requires a valid v2 reply with session support. No automatic downgrade. Keep goose 1.64.0 and fast-agent 0.11.10 on v1. In the [handshake survey](https://carbonbasedcontent.com/experiments/#/index/client-surveys/2026-12-31-acp-version-negotiation), fast-agent returned version 2 with a v1 response shape. See [fast-agent #1273](https://github.com/evalstate/fast-agent/issues/1273).

See [v2 initialization](https://agentclientprotocol.com/protocol/v2/initialization) and [prompt lifecycle](https://agentclientprotocol.com/protocol/v2/prompt-lifecycle).
