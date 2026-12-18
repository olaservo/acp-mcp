import asyncio

import pytest
from acp.schema import (
    AgentMessageChunk,
    PermissionOption,
    PromptResponse,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
)

from acp_mcp.client import AgentBusy, AgentConnection, AgentSession, Broker, Turn
from acp_mcp.config import AgentConfig, PermissionPolicy, load_agents


def chunk(text: str) -> AgentMessageChunk:
    return AgentMessageChunk(
        session_update="agent_message_chunk",
        content=TextContentBlock(type="text", text=text),
    )


def test_turn_accumulates_text_and_tool_calls():
    turn = Turn(prompt="hi")
    turn.apply(chunk("hel"))
    turn.apply(chunk("lo"))
    turn.apply(
        ToolCallStart(
            session_update="tool_call",
            tool_call_id="t1",
            title="developer__shell",
            kind="execute",
        )
    )
    assert turn.last_activity() == "pending: developer__shell"
    turn.apply(ToolCallProgress(session_update="tool_call_update", tool_call_id="t1", status="completed"))
    assert turn.answer == "hello"
    assert turn.tool_calls["t1"]["status"] == "completed"
    snap = turn.snapshot()
    assert snap["answer"] == "hello" and snap["tool_calls"][0]["title"] == "developer__shell"


def test_permission_policy_precedence():
    policy = PermissionPolicy(default_allow=False, allow=("reachy",), deny=("reachy_danger",))
    assert policy.decide("reachy__move_head")
    assert not policy.decide("reachy_danger__shutdown")
    assert not policy.decide("developer__shell")
    assert PermissionPolicy.from_env({"ACP_MCP_PERMISSION_DEFAULT": "allow"}).decide("anything")
    with pytest.raises(ValueError):
        PermissionPolicy.from_env({"ACP_MCP_PERMISSION_DEFAULT": "maybe"})


def test_load_agents_default_and_json():
    assert "goose" in load_agents({})
    agents = load_agents({"ACP_MCP_AGENTS": '{"cc": {"command": ["claude", "acp"]}}'})
    assert agents["cc"].command == ("claude", "acp")
    with pytest.raises(ValueError):
        load_agents({"ACP_MCP_AGENTS": '{"bad": {}}'})


class FakeConn:
    def __init__(self):
        self.cancelled = []
        self.release = asyncio.Event()
        self.connection = None

    async def prompt(self, session_id, prompt):
        await self.release.wait()
        reason = "cancelled" if session_id in self.cancelled else "end_turn"
        return PromptResponse(stop_reason=reason)

    async def cancel(self, session_id):
        self.cancelled.append(session_id)
        self.release.set()


def make_session(policy=None):
    connection = AgentConnection(AgentConfig(name="fake", url="ws://x"), policy or PermissionPolicy(), cwd=".")
    connection.conn = FakeConn()
    session = AgentSession(connection, "s1")
    connection.sessions["s1"] = session
    return connection, session


async def _run_prompt_with_updates_and_cancel():
    connection, session = make_session()
    task = asyncio.create_task(session.prompt("go"))
    await asyncio.sleep(0)
    assert session.state == "running"
    await connection.session_update("s1", chunk("partial "))
    with pytest.raises(AgentBusy):
        await session.prompt("again")
    assert await session.cancel()
    turn = await task
    assert turn.stop_reason == "cancelled"
    assert turn.answer == "partial "
    assert session.state == "idle" and session.history == [turn]
    assert not await session.cancel()
    status = session.status()
    assert status["state"] == "idle" and status["answer"] == "partial " and status["cancel_requested"]


def test_prompt_updates_and_cancel():
    asyncio.run(_run_prompt_with_updates_and_cancel())


async def _run_permission(policy, expected_kind):
    connection, session = make_session(policy)
    task = asyncio.create_task(session.prompt("go"))
    await asyncio.sleep(0)
    options = [
        PermissionOption(option_id=k, name=k, kind=k)
        for k in ("allow_always", "allow_once", "reject_once", "reject_always")
    ]
    response = await connection.request_permission(
        "s1",
        ToolCallUpdate(tool_call_id="t1", title="developer__shell", kind="execute"),
        options,
    )
    connection.conn.release.set()
    turn = await task
    assert turn.permissions[0]["decision"] == expected_kind
    return response


def test_permission_denied_by_default():
    response = asyncio.run(_run_permission(PermissionPolicy(), "reject_once"))
    assert response.outcome.outcome == "selected" and response.outcome.option_id == "reject_once"


def test_permission_allowed_by_allowlist():
    response = asyncio.run(_run_permission(PermissionPolicy(allow=("developer",)), "allow_once"))
    assert response.outcome.option_id == "allow_once"


def test_broker_unknown_agent_and_session():
    broker = Broker({"goose": AgentConfig(name="goose", url="ws://x")}, PermissionPolicy())
    with pytest.raises(KeyError):
        broker.connection("nope")
    with pytest.raises(KeyError):
        broker.find_session("missing")
    with pytest.raises(KeyError):
        broker.find_session()
    assert broker.default_agent == "goose"
