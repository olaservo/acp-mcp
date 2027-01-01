"""Check the v2 endpoint like the voice app, with a fresh MCP session for each call."""

import argparse
import asyncio
import json
import os
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


async def check(url: str, name: str):
    if not __debug__:
        raise SystemExit("Run this check without Python optimization")
    headers = {}
    if token := os.getenv("ACP_MCP_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
        async with httpx.AsyncClient() as http:
            for auth in ({}, {"Authorization": "Bearer wrong"}):
                assert (await http.post(url, json={}, headers=auth)).status_code == 401
        print("Rejected missing and incorrect tokens", flush=True)

    async def call(tool, **kwargs):
        async with (
            streamablehttp_client(url, headers=headers) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            result = await session.call_tool(tool, kwargs)
            data = result.structuredContent or json.loads(result.content[0].text)
            if "result" in data and len(data) == 1:
                data = data["result"]
            if result.isError or data.get("error"):
                raise RuntimeError(f"{tool}: {data.get('error') or 'tool error'}")
            return data

    roster = await call("list_agents")
    assert any(a["name"] == name and a["protocol_version"] == 2 for a in roster["agents"])
    assert any(s["agent"] == name and s["state"] == "idle" and "prompt" not in s for s in roster["sessions"]), (
        "Use a freshly warmed v2 bridge for this check"
    )
    print("Connected to", name, "over ACP v2", flush=True)
    first = await call("ask_agent", agent=name, prompt="Reply with just the word hello. No tools.", wait_s=0)
    target = {"agent": name, "session": first["session"]}
    answer = await call("agent_status", **target)
    while answer["state"] == "running":
        await asyncio.sleep(0.4)
        answer = await call("agent_status", **target)
    assert answer["message_id"] and answer["stop_reason"] == "end_turn"
    assert answer["answer"].strip().lower().strip("!.") == "hello", answer["answer"][:120]
    print("Received hello and idle after disconnecting the caller", flush=True)
    started = await call("ask_agent", **target, prompt="Count from 1 to 500, one number per line. No tools.", wait_s=0)
    assert started["state"] == "running"
    try:
        while True:
            status = await call("agent_status", **target)
            assert status["state"] == "running", "Turn ended before cancellation"
            if status["message_id"] and status["acp_state"] == "running":
                break
            await asyncio.sleep(0.2)
    finally:
        result = await call("cancel", **target)
    assert result["cancelled"]
    while result["state"] == "running":
        await asyncio.sleep(0.4)
        result = await call("agent_status", **target)
    assert result["stop_reason"] == "cancelled" and result["state"] == "idle", result["stop_reason"]
    print("Cancellation confirmed by idle/cancelled", flush=True)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8772/mcp")
    parser.add_argument("--agent", default="codex")
    parser.add_argument("--token-file", type=Path)
    args = parser.parse_args()
    if args.token_file:
        os.environ["ACP_MCP_TOKEN"] = args.token_file.read_text(encoding="utf-8-sig").strip()
    async with asyncio.timeout(120):
        await check(args.url, args.agent)


if __name__ == "__main__":
    asyncio.run(main())
