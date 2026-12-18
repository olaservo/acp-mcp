"""End-to-end check against a running acp-mcp server (streamable HTTP) and its default agent.

    uv run python scripts/e2e.py [http://127.0.0.1:8765/mcp]

Reads the bearer token from ACP_MCP_TOKEN. Runs: a request without the token (expects 401 when one is
set), list_agents, a short ask_agent, then a long ask_agent that returns while the agent still runs,
with agent_status polling and a cancel from a second MCP session.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765/mcp"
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

        show("list_agents", await session.call_tool("list_agents", {}))

        t0 = time.monotonic()
        short = show(
            "ask_agent (short)",
            await session.call_tool(
                "ask_agent", {"prompt": "What files are in this directory? One line.", "wait_s": 120}
            ),
        )
        print(f"round trip {time.monotonic() - t0:.1f}s")
        assert short.get("state") == "idle" and short.get("answer"), "short ask did not finish with an answer"

        t0 = time.monotonic()
        started = show(
            "ask_agent (long, returns early)",
            await session.call_tool(
                "ask_agent",
                {"prompt": "Count slowly from 1 to 3000, one number per line, no tools.", "wait_s": 3},
            ),
        )
        print(f"returned after {time.monotonic() - t0:.1f}s, state: {started.get('state')}")
        assert started.get("state") == "running", "long ask should still be running"

    # A new MCP session, as the Reachy Mini conversation app opens one per tool call.
    async with (
        streamablehttp_client(URL, headers=HEADERS) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        await asyncio.sleep(2)
        status = show("agent_status (mid-turn)", await session.call_tool("agent_status", {}))
        print("state:", status.get("state"), "| partial answer chars:", len(status.get("answer", "")))
        assert status.get("state") == "running", "the turn did not outlive the MCP session that started it"

        show("cancel", await session.call_tool("cancel", {}))
        for _ in range(20):
            final = parse(await session.call_tool("agent_status", {}))
            if final.get("state") != "running":
                break
            await asyncio.sleep(0.5)
        show("agent_status (after cancel)", await session.call_tool("agent_status", {}))
        print(
            "stop_reason:",
            final.get("stop_reason"),
            "| cancel_requested:",
            final.get("cancel_requested"),
            "| answer chars:",
            len(final.get("answer", "")),
        )
        assert final.get("state") == "idle", "turn did not end after cancel"


asyncio.run(main())
