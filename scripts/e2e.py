"""End-to-end check against a running acp-mcp server (streamable HTTP) and one named or default agent.

    uv run python scripts/e2e.py [http://127.0.0.1:8765/mcp] [--agent goose]

Reads the bearer token from ACP_MCP_TOKEN. Runs: a request without the token (expects 401 when one is
set), list_agents, a short ask_agent, then a long ask_agent that returns while the agent still runs,
with agent_status polling and a cancel from a second MCP session.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("url", nargs="?", default="http://127.0.0.1:8765/mcp")
parser.add_argument("--agent", help="Only ask, check and cancel this agent (default: first configured)")
args = parser.parse_args()
URL = args.url
TOKEN = os.environ.get("ACP_MCP_TOKEN")
HEADERS = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}


def parse(result) -> dict:
    data = result.structuredContent or {}
    if "result" in data and len(data) == 1:
        data = data["result"]
    if not data and result.content:
        data = json.loads(result.content[0].text)
    return data


def show(label: str, result) -> dict:
    data = parse(result)
    print(f"\n== {label}\n{json.dumps(data, indent=2)[:1500]}")
    return data


async def main() -> None:
    if TOKEN:
        probe = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        async with httpx.AsyncClient() as http:
            for label, headers in (("no token", {}), ("wrong token", {"Authorization": "Bearer " + "x" * 32})):
                status = (await http.post(URL, json=probe, headers=headers)).status_code
                print(f"{label}: HTTP {status}")
                assert status == 401, f"expected 401 with {label}, got {status}"

    async with (
        streamablehttp_client(URL, headers=HEADERS) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()
        print("tools:", [t.name for t in tools.tools])

        roster = parse(await session.call_tool("list_agents", {}))
        name = args.agent or roster["default_agent"]
        if name not in {agent["name"] for agent in roster["agents"]}:
            raise ValueError(f"unknown agent: {name}")
        print("testing:", name)

        t0 = time.monotonic()
        short = show(
            "ask_agent (short)",
            await session.call_tool(
                "ask_agent", {"agent": name, "prompt": "Reply with just the word hello. No tools.", "wait_s": 120}
            ),
        )
        print(f"round trip {time.monotonic() - t0:.1f}s")
        assert short.get("agent") == name and short.get("state") == "idle" and not short.get("error")
        assert short.get("answer", "").strip().lower().strip("!.") == "hello", "unexpected reply or adapter notice"
        target = {"agent": name, "session": short["session"]}

        t0 = time.monotonic()
        started = show(
            "ask_agent (long, returns early)",
            await session.call_tool(
                "ask_agent",
                {**target, "prompt": "Count slowly from 1 to 3000, one number per line, no tools.", "wait_s": 3},
            ),
        )
        print(f"returned after {time.monotonic() - t0:.1f}s, state: {started.get('state')}")
        if started.get("error") or started.get("state") != "running" or started.get("agent") != name:
            raise RuntimeError("long ask did not start a new running turn on the selected agent")

    # A new MCP session, as the Reachy Mini conversation app opens one per tool call.
    async with (
        streamablehttp_client(URL, headers=HEADERS) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        await asyncio.sleep(2)
        status = show("agent_status (mid-turn)", await session.call_tool("agent_status", target))
        print("state:", status.get("state"), "| partial answer chars:", len(status.get("answer", "")))
        assert status.get("state") == "running", "the turn did not outlive the MCP session that started it"

        stopped = show("cancel", await session.call_tool("cancel", target))
        assert stopped.get("agent") == name and stopped.get("cancelled") is True
        for _ in range(20):
            final = parse(await session.call_tool("agent_status", target))
            if final.get("state") != "running":
                break
            await asyncio.sleep(0.5)
        show("agent_status (after cancel)", await session.call_tool("agent_status", target))
        print(
            "stop_reason:",
            final.get("stop_reason"),
            "| cancel_requested:",
            final.get("cancel_requested"),
            "| answer chars:",
            len(final.get("answer", "")),
        )
        assert final.get("state") == "idle" and final.get("cancel_requested"), "turn did not end after cancel"
        assert final.get("stop_reason") == "cancelled", "agent did not confirm cancellation"


asyncio.run(main())
