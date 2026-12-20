import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
import pytest
from acp.schema import PermissionOption, ToolCallLocation, ToolCallUpdate
from test_server import add_agent, call, make_broker

from acp_mcp.client import Broker
from acp_mcp.config import AgentConfig, PermissionPolicy, allow_file_request
from acp_mcp.server import build_server


def test_group_call(tmp_path, monkeypatch):
    monkeypatch.setenv("ACP_MCP_TOKEN", "test-only")
    agents = {}
    for name, mode in zip(("goose", "claude", "codex", "fast"), ("read", "read_write", "none", "read_write")):
        (tmp_path / name).mkdir()
        agents[name] = AgentConfig.from_dict(
            name,
            {
                "cwd": name,
                "file_access": mode,
                "command": [sys.executable, str(Path(__file__).with_name("phone_peer.py"))],
            },
        )

    async def rehearse():
        broker = Broker(agents, PermissionPolicy(default_allow=True), str(tmp_path))
        mcp = build_server(broker, wait_s=0)
        try:
            async with asyncio.timeout(20):
                await asyncio.gather(
                    broker.warm_up(),
                    *(call(mcp, "ask_agent", {"agent": name, "prompt": "Who is best?"}) for name in agents),
                )
                assert all(len(c.sessions) == 1 for c in broker.connections.values())
                while True:
                    tasks = (await call(mcp, "agent_status"))["tasks"]
                    if len(tasks) == 4 and all(t.get("answer", "").endswith("_once") for t in tasks):
                        break
                    await asyncio.sleep(0.02)
                for task in tasks:
                    name = task["agent"]
                    folders, decision = task["answer"].splitlines()
                    process, session, private = json.loads(folders)
                    assert private and Path(process) == Path(session) == tmp_path / name
                    assert decision == ("allow_once" if name in {"claude", "fast"} else "reject_once")
                assert "error" in await call(mcp, "cancel", {"session": "same"})
                assert "error" in await call(mcp, "ask_agent", {"session": "same", "prompt": "bad"})
                one = await call(mcp, "cancel", {"agent": "goose", "session": "same"})
                assert one["agent"] == "goose" and one["stop_reason"] == "cancelled"
                other = await call(mcp, "agent_status", {"agent": "claude"})
                assert other["state"] == "running" and other["agent"] == "claude"
                rest = await call(mcp, "cancel")
                assert set(rest["cancelled"]) == {"claude", "codex", "fast"}
                assert all(t["stop_reason"] == "cancelled" for t in rest["tasks"])
        finally:
            await broker.close()

    asyncio.run(rehearse())


def test_fails_closed(tmp_path):
    for bad in (None, "all", "read_write"):
        with pytest.raises(ValueError):
            AgentConfig.from_dict("bad", {"url": "ws://x", "file_access": bad})
    root = tmp_path / "friend"
    root.mkdir()

    def allowed(access="read_write", name="Read", kind="read", path="note.md", locations=None, **extra):
        tool = ToolCallUpdate(
            tool_call_id="x",
            name=name,
            kind=kind,
            title="Read note.md",
            raw_input={"path": path, **extra},
            locations=locations,
        )
        return allow_file_request(access, str(root), tool)

    assert allowed("read")
    assert allowed(name="Write", kind="edit", path=str(root / "script.py"), content="print(1)")
    assert not allowed("read", name="Write", kind="edit")
    assert not allowed("none")
    assert not allowed(name=None)
    assert not allowed(kind=None)
    assert not allowed(name="shell", kind="execute")
    assert not allowed(kind="execute")
    assert not allowed(command="dir")
    assert not allowed(file_path="second")
    assert not allowed(path="../note.md")
    assert not allowed(path=str(tmp_path / "friend2" / "note.md"))
    assert not allowed(locations=[ToolCallLocation(path=str(tmp_path / "other"))])
    assert not allowed(path="")
    assert not allowed(path=".")


def test_link_outside_folder(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "friend"
    root.mkdir()
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    tool = ToolCallUpdate(tool_call_id="x", name="Read", kind="read", raw_input={"path": "link/file"})
    assert not allow_file_request("read", str(root), tool)


def test_warm_sessions_and_explicit_agent():
    async def check():
        broker, _ = make_broker()
        add_agent(broker, "other", "s2")
        mcp = build_server(broker, wait_s=0)
        assert "error" in await call(mcp, "agent_status")
        await call(mcp, "ask_agent", {"prompt": "go"})
        assert (await call(mcp, "agent_status"))["agent"] == "fake"
        assert "error" in await call(mcp, "cancel", {"agent": "other", "session": "s1"})
        assert (await call(mcp, "cancel"))["cancelled"] is True

    asyncio.run(check())


def test_no_permanent_file_grant(tmp_path):
    async def check():
        _, conn = make_broker()
        conn.config = AgentConfig(name="fake", url="ws://x", file_access="read", cwd=str(tmp_path))
        conn.cwd = str(tmp_path)
        task = conn.sessions["s1"].start("go")
        tool = ToolCallUpdate(tool_call_id="x", name="Read", kind="read", title="Read", raw_input={"path": "a"})
        options = [PermissionOption(option_id=k, name=k, kind=k) for k in ("allow_always", "reject_once")]
        answer = await conn.request_permission("s1", tool, options)
        assert answer.outcome.option_id == "reject_once"
        denied = await conn.request_permission("s1", tool, options[:1])
        assert denied.outcome.outcome == "cancelled"
        conn.conn.release.set()
        await task

    asyncio.run(check())


def test_allow_tools_matches_whole_titles():
    async def check():
        _, conn = make_broker()
        conn.config = AgentConfig.from_dict("fake", {"url": "ws://x", "allow_tools": ["orchid/play"]})
        conn.policy = PermissionPolicy(default_allow=True)
        task = conn.sessions["s1"].start("go")
        options = [PermissionOption(option_id=k, name=k, kind=k) for k in ("allow_always", "allow_once", "reject_once")]

        async def ask(title, session="s1"):
            tool = ToolCallUpdate(tool_call_id="x", title=title)
            return (await conn.request_permission(session, tool, options)).outcome.option_id

        assert await ask("orchid/play") == "allow_once"
        for title in ("orchid/play_all", "shell orchid/play", "orchid/set_sound", "notes/read_note"):
            assert await ask(title) == "reject_once"
        assert await ask("orchid/play", "unknown") == "reject_once"
        conn.policy = PermissionPolicy(deny=("orchid",))
        assert await ask("orchid/play") == "reject_once"
        conn.conn.release.set()
        await task

    asyncio.run(check())
    for bad in (None, "orchid/play", [1], [""]):
        with pytest.raises(ValueError):
            AgentConfig.from_dict("bad", {"url": "ws://x", "allow_tools": bad})


def test_a_lone_agent_is_described():
    async def check():
        broker, _ = make_broker()
        broker.agents["fake"] = AgentConfig(name="fake", url="ws://x", description="knows songs")
        tools = {t.name: t for t in await build_server(broker).list_tools()}
        assert "fake: knows songs" in tools["ask_agent"].description

    asyncio.run(check())


def test_first_ask_is_sent_once(monkeypatch):
    sent = []

    class Http:
        def __init__(self, **_): ...
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_): ...
        async def post(self, url, json=None):
            sent.append((url, json))
            raise httpx.ConnectError("robot is off")

    async def check():
        broker, conn = make_broker()
        conn.conn.release.set()
        hook = {"url": "http://x/ring", "json": {"file": "ring.wav"}}
        for extra, expected in (({}, 1), ({"again_after_s": 0}, 3)):
            broker.agents["fake"] = AgentConfig.from_dict("fake", {"url": "ws://x", "first_ask": hook | extra})
            mcp = build_server(broker)
            for _ in range(2):
                assert (await call(mcp, "ask_agent", {"prompt": "go"}))["state"] == "idle"
                await asyncio.sleep(0)
            assert sent == [("http://x/ring", {"file": "ring.wav"})] * expected

    monkeypatch.setattr("acp_mcp.server.httpx.AsyncClient", Http)
    asyncio.run(check())
    for bad in (None, {}, {"url": "file:///x"}, {"url": "http://x", "cmd": "x"}):
        with pytest.raises(ValueError):
            AgentConfig.from_dict("bad", {"url": "ws://x", "first_ask": bad})


def test_first_answer_is_held(monkeypatch):
    class Http:
        def __init__(self, **_): ...
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_): ...
        async def post(self, url, json=None):
            raise httpx.ConnectError("robot is off")

    async def check():
        broker, conn = make_broker()
        conn.conn.release.set()
        hook = {"url": "http://x/ring", "hold_s": 0.3}
        broker.agents["fake"] = AgentConfig.from_dict("fake", {"url": "ws://x", "first_ask": hook})
        mcp = build_server(broker)
        took = []
        for _ in range(2):
            start = time.monotonic()
            assert (await call(mcp, "ask_agent", {"prompt": "go"}))["state"] == "idle"
            took.append(time.monotonic() - start)
        assert took[0] >= 0.28 and took[1] < 0.2

    monkeypatch.setattr("acp_mcp.server.httpx.AsyncClient", Http)
    asyncio.run(check())
    for bad in (-1, 11, "2", None):
        with pytest.raises(ValueError):
            AgentConfig.from_dict("bad", {"url": "ws://x", "first_ask": {"url": "http://x", "hold_s": bad}})
