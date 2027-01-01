import asyncio

import httpx
import pytest
from acp.schema import ConfigOptionUpdate, SessionConfigOptionSelect, ToolCallProgress, ToolCallStart
from starlette.applications import Starlette
from test_client import chunk
from test_server import TOKEN, call, make_broker

from acp_mcp.auth import BearerAuth
from acp_mcp.client import reported_model
from acp_mcp.config import AgentConfig
from acp_mcp.server import build_server
from acp_mcp.watch import Watch, detail, harness, model, snapshot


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
        for path in ("/watch", "/watch?view=reachysoft", "/watch/state"):
            assert await status(path, client="10.0.0.9") == 403
            assert await status(path, host="evil.example") == 403
            assert await status(path, host="localhost.evil.example") == 403
            assert await status(path, method="POST") == 403
        # Everything else still needs the token.
        assert await status("/mcp") == await status("/watch/other") == 401

    asyncio.run(check())


def test_classic_monitor_still_works_with_old_desktop_bookmarks():
    broker, _ = make_broker()
    app = Watch(Starlette(), broker)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as http:
            classic = await http.get("/watch")
            legacy = await http.get("/watch?view=reachysoft&linger=12")
            assert classic.status_code == legacy.status_code == 200
            assert legacy.content == classic.content
            for page in (classic, legacy):
                assert page.headers["cache-control"] == "no-store"
                assert page.headers["x-frame-options"] == "DENY"
                assert 'id="scene"' in page.text and 'id="call"' in page.text
                assert 'id="desktop"' not in page.text and "setupReachySoft" not in page.text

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


def test_harness_and_model():
    assert harness({"name": "fast-agent-acp"}) == "fast-agent"
    assert harness({"name": "@agentclientprotocol/codex-acp"}) == "codex"
    assert harness({"name": None}) is harness(None) is None

    def agent(*command, **display):
        return AgentConfig.from_dict("a", {"command": ["fast-agent", "acp", *command], "display": display})

    name = "hf.deepseek-ai/DeepSeek-V4.1-Flash-1214:crusoe?reasoning=low"
    assert model(agent("--model", name), None) == "DeepSeek V4.1 Flash 1214"
    assert model(agent(f"--model={name}", model="Old"), None) == "DeepSeek V4.1 Flash 1214"
    assert model(agent("--model"), None) is model(agent(), None) is None
    assert model(agent(model="Mine"), None) == "Mine"

    def options(current):
        choices = [{"value": "opus", "name": "Opus 5.5"}, {"value": "haiku", "name": "Haiku 5.5"}]
        pick = {"type": "select", "id": "m", "name": "Model", "category": "model", "options": choices}
        mode = {**pick, "id": "mode", "category": "mode", "currentValue": "haiku"}
        return [SessionConfigOptionSelect.model_validate(o) for o in (mode, {**pick, "currentValue": current})]

    async def check():
        broker, connection = make_broker()
        session = connection.sessions["s1"]
        session.model = reported_model(options("opus"))
        assert snapshot(broker)["agents"][0]["model"] == "Opus 5.5"
        update = ConfigOptionUpdate(session_update="config_option_update", config_options=options("haiku"))
        await connection.session_update("s1", update)
        assert snapshot(broker)["agents"][0]["model"] == "Haiku 5.5"

    asyncio.run(check())
    assert reported_model(None) is reported_model(options("haiku")[:1]) is None
