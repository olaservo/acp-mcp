"""End-to-end check against a running acp-mcp server (streamable HTTP) and goose serve.

    uv run python scripts/e2e.py [http://127.0.0.1:8765/mcp]

Runs: list_agents, a short ask_agent, then a long ask_agent with agent_status polling and a cancel.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765/mcp"


def show(label: str, result) -> dict:
    data = result.structuredContent or {}
    if "result" in data and len(data) == 1:
        data = data["result"]
    if not data and result.content:
        data = json.loads(result.content[0].text)
    print(f"\n== {label}\n{json.dumps(data, indent=2)[:3000]}")
    return data


async def main() -> None:
    async with (
        streamablehttp_client(URL) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()
        print("tools:", [t.name for t in tools.tools])

        show("list_agents", await session.call_tool("list_agents", {}))

        t0 = time.monotonic()
        short = show(
            "ask_agent (short)",
            await session.call_tool("ask_agent", {"prompt": "What files are in this directory? One line."}),
        )
        print(f"round trip {time.monotonic() - t0:.1f}s")
        sid = short.get("session")

        # Long prompt in the background of this client; poll status, then cancel.
        async def long_ask():
            return await session.call_tool(
                "ask_agent",
                {
                    "prompt": "Count slowly from 1 to 200, one number per line, no tools.",
                    "session": sid,
                },
            )

        task = asyncio.create_task(long_ask())
        await asyncio.sleep(4)
        status = show(
            "agent_status (mid-turn)",
            await session.call_tool("agent_status", {"session": sid}),
        )
        print(
            "state:",
            status.get("state"),
            "| partial answer chars:",
            len((status.get("turn") or {}).get("answer", "")),
        )
        show("cancel", await session.call_tool("cancel", {"session": sid}))
        final = show("ask_agent (long, after cancel)", await task)
        print(
            "stop_reason:",
            final.get("stop_reason"),
            "| answer chars:",
            len(final.get("answer", "")),
        )

        show(
            "agent_status (after)",
            await session.call_tool("agent_status", {"session": sid}),
        )


asyncio.run(main())
