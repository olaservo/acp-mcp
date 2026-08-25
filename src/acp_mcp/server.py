"""MCP server exposing ask_agent / agent_status / cancel / list_agents over an ACP client."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from contextlib import asynccontextmanager

from mcp.server.fastmcp import Context, FastMCP

from .client import AgentBusy, Broker, UnknownSession
from .config import PermissionPolicy, load_agents

log = logging.getLogger("acp_mcp")

INSTRUCTIONS = (
    "Delegates work to an ACP agent (goose by default). ask_agent blocks until the agent finishes "
    "a turn and returns its answer; while it runs, agent_status(session) shows streamed progress and "
    "cancel(session) stops it. Sessions persist across calls so follow-up prompts keep context."
)

PROGRESS_INTERVAL_S = 2.0


def build_server(broker: Broker | None = None, *, host: str = "127.0.0.1", port: int = 8765) -> FastMCP:
    broker = broker or Broker(load_agents(), PermissionPolicy.from_env(), os.environ.get("ACP_MCP_CWD"))

    @asynccontextmanager
    async def lifespan(_server: FastMCP):
        try:
            yield {"broker": broker}
        finally:
            await broker.close()

    mcp = FastMCP("acp-mcp", instructions=INSTRUCTIONS, host=host, port=port, lifespan=lifespan)

    @mcp.tool()
    async def ask_agent(
        prompt: str,
        agent: str = "goose",
        session: str | None = None,
        new_session: bool = False,
        timeout_s: float | None = None,
        ctx: Context | None = None,
    ) -> dict:
        """Send a prompt to an ACP agent and wait for its answer.

        Reuses the agent's default session unless `session` names one or `new_session` is true.
        On timeout the turn is cancelled and whatever was streamed so far is returned.
        """
        try:
            sess = await broker.resolve_session(agent, session, new_session)
        except (KeyError, UnknownSession) as exc:
            return {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - surface any transport failure to the caller
            return {"error": f"could not reach agent {agent!r}: {type(exc).__name__}: {exc}"}

        async def report() -> None:
            while True:
                await asyncio.sleep(PROGRESS_INTERVAL_S)
                turn = sess.current
                if ctx is not None and turn is not None:
                    await ctx.report_progress(turn.elapsed_s, None, turn.last_activity())

        reporter = asyncio.create_task(report()) if ctx is not None else None
        try:
            try:
                turn = await asyncio.wait_for(sess.prompt(prompt), timeout=timeout_s)
            except TimeoutError:
                await sess.cancel()
                turn = sess.history[-1]
                turn.stop_reason = "timeout"
            except AgentBusy:
                return {
                    "error": f"session {sess.session_id} is already running a prompt",
                    **sess.status(),
                }
            except Exception:  # noqa: BLE001 - the turn already recorded the error
                turn = sess.history[-1]
        finally:
            if reporter is not None:
                reporter.cancel()
        return {"session": sess.session_id, "agent": sess.agent_name, **turn.snapshot()}

    @mcp.tool()
    async def agent_status(session: str) -> dict:
        """Progress of a session: state, the current or last turn's partial answer, tool calls, permissions."""
        try:
            return broker.find_session(session).status()
        except UnknownSession:
            return {
                "error": f"unknown session {session}",
                "sessions": broker.list_sessions(),
            }

    @mcp.tool()
    async def cancel(session: str) -> dict:
        """Cancel the running turn on a session. The agent returns stop_reason=cancelled with partial output."""
        try:
            sess = broker.find_session(session)
        except UnknownSession:
            return {"error": f"unknown session {session}"}
        cancelled = await sess.cancel()
        return {"cancelled": cancelled, **sess.status()}

    @mcp.tool()
    async def list_agents() -> dict:
        """Configured agents, open sessions, and the permission policy in force."""
        return {
            "agents": [cfg.describe() for cfg in broker.agents.values()],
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
    build_server(host=args.host, port=args.port).run(transport=args.transport)
