import asyncio
import json

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from test_client import FakeConn, chunk

from acp_mcp.auth import BearerAuth
from acp_mcp.client import AgentConnection, AgentSession, Broker
from acp_mcp.config import AgentConfig, PermissionPolicy
from acp_mcp.server import build_server

TOKEN = "t" * 32


def test_bearer_auth():
    async def ok(_request):
        return PlainTextResponse("ok")

    client = TestClient(BearerAuth(Starlette(routes=[Route("/mcp", ok)]), TOKEN))
    assert client.get("/mcp").status_code == 401
    wrong = client.get("/mcp", headers={"Authorization": "Bearer " + "x" * 32})
    assert wrong.status_code == 401 and wrong.headers["www-authenticate"] == "Bearer"
    assert client.get("/mcp", headers={"Authorization": f"Bearer {TOKEN}"}).text == "ok"
    with pytest.raises(ValueError):
        BearerAuth(None, "short")


def make_broker():
    broker = Broker({"fake": AgentConfig(name="fake", url="ws://x")}, PermissionPolicy(), cwd=".")
    connection = AgentConnection(broker.agents["fake"], broker.policy, cwd=".")
    connection.conn = FakeConn()
    session = AgentSession(connection, "s1")
    connection.sessions["s1"] = session
    broker.connections["fake"] = connection
    broker.default_sessions["fake"] = "s1"
    return broker, connection


async def call(mcp, name, args=None):
    result = await mcp.call_tool(name, args or {})
    if isinstance(result, tuple):
        return result[1]
    return json.loads(result[0].text)


async def _ask_returns_while_the_turn_runs():
    broker, connection = make_broker()
    mcp = build_server(broker, wait_s=0.05)

    started = await call(mcp, "ask_agent", {"prompt": "go"})
    assert started["state"] == "running" and started["session"] == "s1" and "note" in started

    await connection.session_update("s1", chunk("half"))
    status = await call(mcp, "agent_status")
    assert status["state"] == "running" and status["answer"] == "half"

    busy = await call(mcp, "ask_agent", {"prompt": "again"})
    assert "error" in busy and busy["prompt"] == "go"

    stopped = await call(mcp, "cancel")
    assert stopped["cancelled"] and stopped["state"] == "idle"
    done = await call(mcp, "agent_status")
    assert done["state"] == "idle" and done["stop_reason"] == "cancelled" and done["answer"] == "half"


def test_ask_returns_while_the_turn_runs():
    asyncio.run(_ask_returns_while_the_turn_runs())


async def _ask_returns_the_answer_when_quick():
    broker, connection = make_broker()
    connection.conn.release.set()
    done = await call(build_server(broker), "ask_agent", {"prompt": "go"})
    assert done["state"] == "idle" and done["stop_reason"] == "end_turn" and "note" not in done
    assert "error" in await call(build_server(Broker(broker.agents, broker.policy)), "agent_status")


def test_ask_returns_the_answer_when_quick():
    asyncio.run(_ask_returns_the_answer_when_quick())
