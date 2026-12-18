"""MCP server exposing ask_agent / agent_status / cancel / list_agents over an ACP client."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Annotated

from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field

from .auth import LOOPBACK_HOSTS, BearerAuth
from .client import AgentBusy, Broker, UnknownSession
from .config import PermissionPolicy, load_agents

log = logging.getLogger("acp_mcp")

INSTRUCTIONS = (
    "Hands tasks to an assistant agent on the owner's computer. ask_agent starts a task and returns the answer "
    "if it comes quickly; otherwise the task keeps running, agent_status reports on it and cancel stops it. "
    "The agent remembers earlier tasks, so follow-up prompts keep context."
)

PROGRESS_INTERVAL_S = 2.0
# The Reachy Mini conversation app gives a remote tool call 30 s.
DEFAULT_WAIT_S = 20.0
CANCEL_WAIT_S = 3.0


def build_server(
    broker: Broker | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    wait_s: float | None = None,
) -> FastMCP:
    broker = broker or Broker(load_agents(), PermissionPolicy.from_env(), os.environ.get("ACP_MCP_CWD"))
    default_wait_s = wait_s if wait_s is not None else float(os.environ.get("ACP_MCP_WAIT_S", DEFAULT_WAIT_S))

    # No FastMCP lifespan: it runs once per MCP session, and a client such as the Reachy Mini
    # conversation app opens a session per tool call. The broker has to outlive them.
    mcp = FastMCP("acp-mcp", instructions=INSTRUCTIONS, host=host, port=port)

    @mcp.tool()
    async def ask_agent(
        prompt: Annotated[
            str,
            Field(
                description="The task, in full. The agent has not heard the conversation, so include every "
                "detail the person gave."
            ),
        ],
        agent: Annotated[str | None, Field(description="Leave empty unless the person names an agent.")] = None,
        session: Annotated[str | None, Field(description="Leave empty to continue the current session.")] = None,
        new_session: Annotated[
            bool, Field(description="True only when the person asks to start over with no memory of earlier tasks.")
        ] = False,
        wait_s: Annotated[
            float | None, Field(description="Seconds to wait for the answer before returning. Leave empty.")
        ] = None,
        ctx: Context | None = None,
    ) -> dict:
        """Hand a task to an assistant agent that runs on the owner's computer, and get its answer.

        Use it for anything you cannot do or do not know yourself: work in files and projects, research,
        tasks with several steps, or questions that need tools. Follow-up tasks can be short, because the
        agent remembers the earlier ones.

        If `state` is "idle" the task is finished: tell the person what `answer` says, in your own words.
        If `state` is "running" the agent is still working: say you are checking, keep talking with the
        person, and call agent_status later for the answer. Do not call ask_agent again for the same task.
        """
        try:
            sess = await broker.resolve_session(agent, session, new_session)
        except (KeyError, UnknownSession) as exc:
            return {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - surface any transport failure to the caller
            return {"error": f"could not reach agent {agent or broker.default_agent!r}: {type(exc).__name__}: {exc}"}

        try:
            task = sess.start(prompt)
        except AgentBusy:
            return {
                "error": "The agent is still working on the earlier task. Wait for it, or cancel it first.",
                **sess.status(),
            }
        log.info("ask_agent on %s (%s): %.200s", sess.session_id, sess.agent_name, prompt)

        async def report() -> None:
            while True:
                await asyncio.sleep(PROGRESS_INTERVAL_S)
                turn = sess.current
                if ctx is not None and turn is not None:
                    await ctx.report_progress(turn.elapsed_s, None, turn.last_activity())

        reporter = asyncio.create_task(report()) if ctx is not None else None
        try:
            # The turn is its own task, so it carries on if this wait ends or the client goes away.
            await asyncio.wait({task}, timeout=default_wait_s if wait_s is None else wait_s)
        finally:
            if reporter is not None:
                reporter.cancel()
        result = sess.status()
        if result["state"] == "running":
            result["note"] = "Still working. Call agent_status later for the answer."
        return result

    @mcp.tool()
    async def agent_status(
        session: Annotated[str | None, Field(description="Leave empty for the most recent task.")] = None,
    ) -> dict:
        """Check on the task given to the agent with ask_agent.

        `state` "running" means it is still working: `last_activity` says what it is doing and `answer`
        holds what it has written so far. `state` "idle" means it has finished and `answer` is the result.
        """
        try:
            return broker.find_session(session).status()
        except UnknownSession:
            return {"error": "No such task. Nothing has been asked yet.", "sessions": broker.list_sessions()}

    @mcp.tool()
    async def cancel(
        session: Annotated[str | None, Field(description="Leave empty for the most recent task.")] = None,
    ) -> dict:
        """Stop the task the agent is working on. Use it when the person says to stop or never mind.

        What the agent had written so far stays in `answer`.
        """
        try:
            sess = broker.find_session(session)
        except UnknownSession:
            return {"error": "No such task. Nothing has been asked yet."}
        task = sess._task
        cancelled = await sess.cancel()
        if cancelled and task is not None:
            # Give the agent a moment to end the turn, so the reply says it stopped.
            await asyncio.wait({task}, timeout=CANCEL_WAIT_S)
        log.info("cancel on %s: %s", sess.session_id, "sent" if cancelled else "nothing running")
        return {"cancelled": cancelled, **sess.status()}

    @mcp.tool()
    async def list_agents() -> dict:
        """List the agents that ask_agent can use, their open sessions, and what they may do unattended."""
        return {
            "agents": [cfg.describe() for cfg in broker.agents.values()],
            "default_agent": broker.default_agent,
            "default_sessions": dict(broker.default_sessions),
            "sessions": broker.list_sessions(),
            "permission_policy": broker.policy.describe(),
        }

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="acp-mcp", description="MCP server fronting an ACP client")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default=os.environ.get("ACP_MCP_TRANSPORT", "streamable-http"),
    )
    parser.add_argument("--host", default=os.environ.get("ACP_MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("ACP_MCP_PORT", "8765")))
    parser.add_argument("--log-level", default=os.environ.get("ACP_MCP_LOG_LEVEL", "INFO"))
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    broker = Broker(load_agents(), PermissionPolicy.from_env(), os.environ.get("ACP_MCP_CWD"))
    mcp = build_server(broker, host=args.host, port=args.port)
    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return

    import uvicorn

    app = mcp.streamable_http_app()
    sessions = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(starlette_app):
        async with sessions(starlette_app):
            try:
                yield
            finally:
                await broker.close()

    app.router.lifespan_context = lifespan
    token = os.environ.get("ACP_MCP_TOKEN")
    if token:
        app = BearerAuth(app, token)
    elif args.host not in LOOPBACK_HOSTS:
        parser.error(f"ACP_MCP_TOKEN is required when listening on {args.host}. Set it, or use --host 127.0.0.1.")
    else:
        log.warning("ACP_MCP_TOKEN is not set: no sign-in, loopback only")
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level.lower())
