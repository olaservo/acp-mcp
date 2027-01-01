import asyncio
import sys
from pathlib import Path

import pytest
from test_server import call

from acp_mcp.client import Broker
from acp_mcp.config import AgentConfig, PermissionPolicy
from acp_mcp.server import build_server
from acp_mcp.watch import snapshot


def setup(tmp_path, mode="normal"):
    config = AgentConfig.from_dict(
        "friend",
        {
            "command": [sys.executable, str(Path(__file__).with_name("preview_peer.py")), mode],
            "protocol_version": 2,
            "cwd": str(tmp_path),
        },
    )
    broker = Broker({"friend": config}, PermissionPolicy(default_allow=True))
    return broker, build_server(broker, wait_s=3)


def test_opt_in_only():
    assert AgentConfig.from_dict("friend", {"command": ["x"]}).protocol_version == 1
    for spec in [
        {"protocol_version": "2"},
        {"protocol_version": True},
        {"protocol_version": 3},
        {"url": "ws://example"},
        {"file_access": "read"},
        {"allow_tools": ["Run"]},
    ]:
        with pytest.raises(ValueError):
            AgentConfig.from_dict("bad", {"command": ["x"], "protocol_version": 2, **spec})


@pytest.mark.parametrize("mode", ["fallback", "malformed", "no-session"])
def test_require_v2_session_support(tmp_path, mode):
    async def run():
        broker, mcp = setup(tmp_path, mode)
        try:
            result = await call(mcp, "ask_agent", {"prompt": "hello"})
            assert "error" in result and "v2" in result["error"]
            conn = broker.connection("friend")
            assert conn.conn is None and conn.process is None and not conn.sessions
        finally:
            await broker.close()

    asyncio.run(run())


def test_voice_turns(tmp_path, monkeypatch):
    monkeypatch.setenv("ACP_MCP_TOKEN", "this should never go to the friend")

    async def run():
        broker, mcp = setup(tmp_path)
        try:
            async with asyncio.timeout(25):
                await broker.warm_up()
                info = await call(mcp, "list_agents")
                assert info["agents"][0]["protocol_version"] == 2
                assert info["sessions"][0]["state"] == "idle"
                first = await call(mcp, "ask_agent", {"prompt": "wait", "wait_s": 0})
                assert first["state"] == "running"
                while True:
                    status = await call(mcp, "agent_status")
                    if status.get("message_id") and status.get("answer"):
                        break
                    await asyncio.sleep(0.02)
                assert status["state"] == "running" and status["stop_reason"] is None
                assert status["answer"] == "Still working"
                assert status["acp_state"] == "running"
                assert snapshot(broker)["agents"][0]["protocol_version"] == 2
                assert "error" in await call(mcp, "ask_agent", {"prompt": "busy"})
                stopped = await call(mcp, "cancel")
                assert stopped["stop_reason"] == "cancelled" and stopped["answer"] == "Still working"
                for prompt, answer in [
                    ("late", "Reachy heard late"),
                    ("patch", "First!\nSecond"),
                    ("permission", "Permission denied"),
                ]:
                    result = await call(mcp, "ask_agent", {"prompt": prompt})
                    assert result["session"] == first["session"]
                    assert result["answer"] == answer and result["stop_reason"] == "end_turn", result
                    assert result["acp_state"] == result["state"] == "idle"
                    if prompt == "patch":
                        assert result["tool_calls"][0]["title"] == "Listen"
                        assert result["tool_calls"][0]["status"] == "completed"
                        assert result["background_count"] == 0
                    if prompt == "permission":
                        assert result["permissions"][0]["decision"] == "reject_once"
                bg = await call(mcp, "ask_agent", {"prompt": "background"})
                assert bg["background_count"] == 1 and bg["state"] == "idle"
                assert bg["answer"] == "Answer before background work ends"
                error = await call(mcp, "ask_agent", {"prompt": "error"})
                assert error["stop_reason"] == "error" and error["error"] == "Model unavailable"
                rejected = await call(mcp, "ask_agent", {"prompt": "reject"})
                assert rejected["stop_reason"] == "error"
                dead = await call(mcp, "ask_agent", {"prompt": "disconnect"})
                assert dead["state"] == "closed" and dead["error"]
                again = await call(mcp, "ask_agent", {"prompt": "hi"})
                assert again["answer"] == "Reachy heard hi"
        finally:
            await broker.close()

    asyncio.run(run())


def test_hang_up_before_acknowledgement(tmp_path):
    async def run():
        broker, mcp = setup(tmp_path)
        try:
            async with asyncio.timeout(20):
                session = await broker.resolve_session("friend", None, False)
                task = session.start("never submit this")
                assert await session.cancel()
                turn = await task
                assert turn.stop_reason == "cancelled" and not turn.foreground.submitted
                await call(mcp, "ask_agent", {"prompt": "held", "wait_s": 0})
                while session.status()["acp_state"] != "running":
                    await asyncio.sleep(0.02)
                result = await call(mcp, "cancel")
                assert result["state"] == "idle" and result["stop_reason"] == "cancelled"
                assert not result["error"] and result["message_id"] is None
                again = await call(mcp, "ask_agent", {"prompt": "hi"})
                assert again["answer"] == "Reachy heard hi"
        finally:
            await broker.close()

    asyncio.run(run())


def test_mixed_call(tmp_path):
    async def run():
        broker, _ = setup(tmp_path)
        broker.agents["legacy"] = AgentConfig.from_dict(
            "legacy",
            {
                "command": [sys.executable, str(Path(__file__).with_name("phone_peer.py"))],
                "cwd": str(tmp_path),
                "file_access": "none",
            },
        )
        mcp = build_server(broker, wait_s=0)
        try:
            async with asyncio.timeout(20):
                await broker.warm_up()
                await asyncio.gather(
                    *(call(mcp, "ask_agent", {"agent": name, "prompt": "wait"}) for name in broker.agents)
                )
                while not all(s["answer"] for s in (await call(mcp, "agent_status"))["tasks"]):
                    await asyncio.sleep(0.02)
                assert (await call(mcp, "cancel", {"agent": "friend"}))["stop_reason"] == "cancelled"
                assert (await call(mcp, "agent_status", {"agent": "legacy"}))["state"] == "running"
                assert (await call(mcp, "cancel", {"agent": "legacy"}))["stop_reason"] == "cancelled"
        finally:
            await broker.close()

    asyncio.run(run())


def test_process_exit_between_turns(tmp_path):
    async def run():
        broker, mcp = setup(tmp_path)
        try:
            async with asyncio.timeout(20):
                await broker.warm_up()
                conn = broker.connection("friend")
                old = conn.process
                old.terminate()
                await old.wait()
                after = await call(mcp, "ask_agent", {"prompt": "hello"})
                assert after["answer"] == "Reachy heard hello"
                assert conn.process is not old
        finally:
            await broker.close()

    asyncio.run(run())
