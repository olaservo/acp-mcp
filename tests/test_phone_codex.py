"""Exercise the robot-side tool without importing the robot's media stack."""

import asyncio
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture
def phone(monkeypatch):
    client = AsyncMock()
    sdk = SimpleNamespace(RemoteMcpServerConfig=lambda **kw: kw, RemoteMcpToolClient=lambda config: client)
    monkeypatch.setenv("MCP_TOKEN_FRIENDSV2", "test")
    with patch.dict(
        "sys.modules",
        {
            "reachy_mini_conversation_app.mcp_client": sdk,
            "reachy_mini_conversation_app.tools.core_tools": SimpleNamespace(Tool=object),
        },
    ):
        module = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "phone_codex.py"))
    tool = module["PhoneCodex"]()
    monkeypatch.setitem(tool.__call__.__globals__, "POLL_S", 0.01)
    monkeypatch.setitem(tool.__call__.__globals__, "QUIET_S", 0.01)
    return tool


def reply(state="running", **overrides):
    data = {
        "agent": "codex",
        "session": "s",
        "protocol_version": 2,
        "state": state,
        "acp_state": state,
        "answer": "partial",
        "message_id": "m",
        "stop_reason": "end_turn" if state == "idle" else None,
    }
    return {"structured_content": {"result": data | overrides}}


def deps(quiet=True):
    return SimpleNamespace(movement_manager=SimpleNamespace(is_idle=lambda: quiet))


def test_chat_can_continue_and_only_final_answer_returns(phone):
    async def run():
        async with asyncio.timeout(3):
            robot = deps(False)
            phone.client.call_tool.side_effect = [
                reply(message_id=None),
                reply(),
                reply("idle", answer="apricot", background_count=1),
            ]
            ask = asyncio.create_task(phone(robot, action="ask", question="fruit?"))
            await asyncio.sleep(0)
            assert (await phone(robot, "status"))["status"] == "calling Codex"
            assert "Already" in (await phone(robot, "ask", "duplicate"))["status"]
            while phone.phase != "answer ready":
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.13)
            assert not ask.done()
            robot.movement_manager.is_idle = lambda: True
            assert await ask == {"status": "Codex got back to you", "answer": "apricot"}
            calls = phone.client.call_tool.await_args_list
            assert calls[0].args == ("friendsv2__ask_agent", {"agent": "codex", "prompt": "fruit?", "wait_s": 0})
            assert [c.args for c in calls[1:]] == [("friendsv2__agent_status", {"session": "s", "agent": "codex"})] * 2
            assert phone.phase == "idle"

    asyncio.run(run())


@pytest.mark.parametrize(
    "end",
    [
        reply("idle", message_id="another"),
        reply("idle", session="other"),
        reply("idle", prompt="unrelated task"),
        reply("idle", stop_reason="cancelled"),
        reply("idle", cancel_requested=True),
        reply("idle", error="failed"),
        reply("closed"),
        reply("idle", stop_reason="error"),
        reply("idle", acp_state="running"),
        reply("idle", answer=""),
        {"status": "error"},
        TimeoutError(),
    ],
)
def test_do_not_read_stale_partial_or_failed_answers(phone, end):
    async def run():
        phone.client.call_tool.side_effect = [reply(), end]
        result = await phone(deps(), "ask", "hello")
        assert "answer" not in result and "partial" not in str(result)
        assert phone.pending is None and phone.client.call_tool.await_count == 2

    asyncio.run(run())


def test_hang_up_during_submission(phone):
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def call(name, args):
            if name == "friendsv2__ask_agent":
                started.set()
                await release.wait()
                return reply(message_id=None)
            assert name == "friendsv2__cancel" and args == {"session": "s", "agent": "codex"}
            return reply("idle", stop_reason="cancelled")

        phone.client.call_tool.side_effect = call
        async with asyncio.timeout(3):
            task = asyncio.create_task(phone(deps(), "ask", "count"))
            await started.wait()
            await phone(deps(), "cancel")
            release.set()
            assert (await task) == {"status": "Codex stopped."}
            assert phone.client.call_tool.await_count == 2

    asyncio.run(run())


def test_dismiss_answer_during_conversation(phone):
    async def run():
        phone.client.call_tool.return_value = reply("idle")
        task = asyncio.create_task(phone(deps(False), "ask", "hello"))
        await asyncio.sleep(0)
        assert phone.phase == "answer ready"
        await phone(deps(), "cancel")
        assert "answer" not in await task
        assert phone.client.call_tool.await_count == 1

    asyncio.run(run())


def test_new_question_after_completion_and_shutdown(phone):
    async def run():
        async with asyncio.timeout(3):
            phone.client.call_tool.side_effect = [
                reply("idle", answer="apricot"),
                reply(message_id="second"),
                reply("idle", message_id="second", stop_reason="cancelled"),
            ]
            assert (await phone(deps(), "ask", "fruit"))["answer"] == "apricot"
            task = asyncio.create_task(phone(deps(), "ask", "count"))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert phone.client.call_tool.await_args.args == ("friendsv2__cancel", {"agent": "codex", "session": "s"})
            assert phone.pending is None

    asyncio.run(run())


def test_claude_native_override_and_bundle(monkeypatch, tmp_path):
    launcher = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "reachy_v2.py"))
    package = tmp_path / "@agentclientprotocol" / "claude-agent-acp"
    (package / "dist").mkdir(parents=True)
    (package / "dist" / "index.js").touch()
    (package / "package.json").write_text('{"version":"0.120.1"}')

    def profile():
        return launcher["profile"]("claude", tmp_path, tmp_path)["claude"]

    monkeypatch.delenv("CLAUDE_CODE_EXECUTABLE", raising=False)
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert "env" not in profile()
    monkeypatch.setattr("shutil.which", lambda name: "/bin/claude")
    assert profile()["env"] == {"CLAUDE_CODE_EXECUTABLE": "/bin/claude"}
    monkeypatch.setenv("CLAUDE_CODE_EXECUTABLE", "/custom/claude")
    assert "env" not in profile()
