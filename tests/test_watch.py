import asyncio

import httpx
import pytest
from acp.schema import ToolCallProgress, ToolCallStart
from starlette.applications import Starlette
from test_client import chunk
from test_server import TOKEN, call, make_broker

from acp_mcp.auth import BearerAuth
from acp_mcp.config import AgentConfig
from acp_mcp.server import build_server
from acp_mcp.watch import Watch, detail, snapshot


def test_only_this_machine():
    broker, _ = make_broker()
    app = Watch(BearerAuth(Starlette(), TOKEN), broker)

    async def status(path, client="127.0.0.1", host="127.0.0.1:8770", method="GET"):
        transport = httpx.ASGITransport(app=app, client=(client, 5))
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as http:
            return (await http.request(method, path, headers={"host": host})).status_code

    async def check():
        assert await status("/watch") == await status("/watch/state") == 200
        assert await status("/watch/state", client="::1", host="[::1]:8770") == 200
        for path in ("/watch", "/watch/state"):
            assert await status(path, client="10.0.0.9") == 403
            assert await status(path, host="evil.example") == 403
            assert await status(path, host="localhost.evil.example") == 403
            assert await status(path, method="POST") == 403
        # Everything else still needs the token.
        assert await status("/mcp") == await status("/watch/other") == 401

    asyncio.run(check())


def test_snapshot_follows_a_call(monkeypatch):
    class Http:
        def __init__(self, **_): ...
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_): ...
        async def post(self, url, json=None):
            raise httpx.ConnectError("robot is off")

    monkeypatch.setattr("acp_mcp.server.httpx.AsyncClient", Http)

    async def check():
        broker, connection = make_broker()
        show = {"title": "Teacher", "color": "#112233", "tools": {"notes/read_note": "Reading a note"}}
        hook = {"url": "http://x/ring", "hold_s": 0.3}
        broker.agents["fake"] = AgentConfig.from_dict("fake", {"url": "ws://x", "display": show, "first_ask": hook})
        mcp = build_server(broker, wait_s=0)

        def seen():
            (agent,) = snapshot(broker)["agents"]
            assert agent["title"] == "Teacher" and agent["color"] == "#112233" and agent["connected"]
            return agent["turn"]

        assert seen() is None
        asking = asyncio.create_task(call(mcp, "ask_agent", {"prompt": "Which chord?"}))
        await asyncio.sleep(0.05)
        await connection.session_update(
            "s1",
            ToolCallStart(
                session_update="tool_call",
                tool_call_id="1",
                title="notes/read_note",
                raw_input={"path": "music/songs/One.md"},
            ),
        )
        await connection.session_update("s1", chunk("E minor"))
        turn = seen()
        assert turn["state"] == "ringing" and turn["answer"] == "" and turn["ended_s_ago"] is None
        assert turn["steps"] == [{"text": "Reading a note", "detail": "One", "state": "busy"}]
        result = await asking
        assert "inputs" not in result and "raw_input" not in str(result)
        turn = seen()
        assert turn["state"] == "working" and turn["answer"] == "E minor" and turn["prompt"] == "Which chord?"
        done = ToolCallProgress(session_update="tool_call_update", tool_call_id="1", status="completed")
        await connection.session_update("s1", done)
        assert seen()["steps"][0]["state"] == "done"
        connection.conn.release.set()
        await asyncio.sleep(0.05)
        assert seen()["state"] == "done" and seen()["ended_s_ago"] is not None

    asyncio.run(check())


def test_detail():
    assert detail({"limit": 5, "query": " chords "}) == "chords"
    assert detail({"path": "/home/x/skills/songs/SKILL.md"}) == "songs"
    assert detail({"url": "https://a/b/c"}) == "https://a/b/c"
    assert len(detail({"text": "x" * 500})) == 70
    assert detail(None) == detail("text") == detail({"n": 1}) == ""


def test_display_settings():
    for bad in ("Teacher", {"name": "Teacher"}, {"tools": ["a"]}):
        with pytest.raises(ValueError):
            AgentConfig.from_dict("bad", {"url": "ws://x", "display": bad})
