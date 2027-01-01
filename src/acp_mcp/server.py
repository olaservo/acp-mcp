"""MCP server exposing ask_agent / agent_status / cancel / list_agents over an ACP client."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field

from .auth import LOOPBACK_HOSTS, BearerAuth
from .client import AgentBusy, Broker, UnknownSession
from .config import PermissionPolicy, load_agents
from .watch import Watch

log = logging.getLogger("acp_mcp")

INSTRUCTIONS = (
    "Hands tasks to an assistant agent on the owner's computer. ask_agent starts a task and returns the answer "
    "if it comes quickly; otherwise the task keeps running, agent_status reports on it and cancel stops it. "
    "The agent remembers earlier tasks, so follow-up prompts keep context."
)

ASK_AGENT = """Hand a task to an assistant agent that runs on the owner's computer, and get its answer.

Use it for anything you cannot do or do not know yourself: work in files and projects, research,
tasks with several steps, or questions that need tools. Follow-up tasks can be short, because the
agent remembers the earlier ones.

If `state` is "idle" the task is finished: tell the person what `answer` says, in your own words.
If `state` is "running" the agent is still working: say you are checking, keep talking with the
person, and call agent_status later for the answer. Do not call ask_agent again for the same task."""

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

    ask_description = ASK_AGENT
    if len(broker.agents) > 1:
        friends = "\n".join(
            f"- {cfg.name}: {cfg.description}" if cfg.description else f"- {cfg.name}" for cfg in broker.agents.values()
        )
        ask_description += (
            f"\n\nAgents you can ask, by their `agent` name:\n{friends}\n"
            f"With no `agent`, {broker.default_agent} gets the task. Several agents can work at the same time, "
            "each on its own task, so you can ask more than one."
        )
    elif (only := next(iter(broker.agents.values()))).description:
        ask_description += f"\n\nThe agent is {only.name}: {only.description}"

    if any(agent.protocol_version == 2 for agent in broker.agents.values()):
        ask_description += (
            "\n\nFor ACP v2, a message ID only confirms receipt. Wait for idle before speaking the final answer. "
            "If there is an error, tell the person what failed. A positive background_count means separate work "
            "may continue after the answer."
        )

    last_asked: dict[str, float] = {}
    hooks: set[asyncio.Task] = set()

    async def post_first_ask(agent: str, hook: Mapping) -> None:
        try:
            async with httpx.AsyncClient(timeout=3) as http:
                (await http.post(hook["url"], json=hook.get("json"))).raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("first_ask for %s failed: %s", agent, exc or type(exc).__name__)

    def announce(agent: str) -> float:
        """Sends the agent's first_ask request, without holding up the task. Returns how long to hold the answer."""
        now, before = time.monotonic(), last_asked.get(agent)
        last_asked[agent] = now
        hook = broker.agents[agent].first_ask
        if hook is None:
            return 0
        again = hook.get("again_after_s")
        if before is None or (again is not None and now - before >= again):
            task = asyncio.create_task(post_first_ask(agent, hook))
            hooks.add(task)
            task.add_done_callback(hooks.discard)
            return hook.get("hold_s", 0)
        return 0

    @mcp.tool(description=ask_description)
    async def ask_agent(
        prompt: Annotated[
            str,
            Field(
                description="The task, in full. The agent has not heard the conversation, so include every "
                "detail the person gave."
            ),
        ],
        agent: Annotated[
            str | None, Field(description="Which agent to ask. Leave empty unless the person names one.")
        ] = None,
        session: Annotated[str | None, Field(description="Leave empty to continue the current session.")] = None,
        new_session: Annotated[
            bool, Field(description="True only when the person asks to start over with no memory of earlier tasks.")
        ] = False,
        wait_s: Annotated[
            float | None, Field(description="Seconds to wait for the answer before returning. Leave empty.")
        ] = None,
        ctx: Context | None = None,
    ) -> dict:
        try:
            sess = await broker.resolve_session(agent, session, new_session)
        except (KeyError, ValueError) as exc:
            return {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - surface any transport failure to the caller
            return {"error": f"could not reach agent {agent or broker.default_agent!r}: {type(exc).__name__}: {exc}"}

        try:
            task = sess.start(prompt)
        except AgentBusy:
            return {
                **sess.status(),
                "error": f"{sess.agent_name} is still working on its earlier task. Wait for it, or cancel it first.",
            }
        hold_until = time.monotonic() + (hold := announce(sess.agent_name))
        turn = sess.current
        if hold and turn is not None:
            turn.hold_until = hold_until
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
            if (left := hold_until - time.monotonic()) > 0:
                await asyncio.sleep(left)
                if turn is not None:
                    turn.hold_until = time.monotonic()  # the sleep can end a little early
        finally:
            if reporter is not None:
                reporter.cancel()
        result = sess.status()
        if result["state"] == "running":
            result["note"] = "Still working. Call agent_status later for the answer."
        return result

    def found_sessions(agent: str | None, session: str | None) -> list | dict:
        try:
            return broker.sessions_for(agent, session)
        except UnknownSession:
            return {"error": "No such task. Nothing has been asked yet."}
        except (KeyError, ValueError) as exc:
            return {"error": str(exc.args[0])}

    @mcp.tool()
    async def agent_status(
        agent: Annotated[str | None, Field(description="Which agent to check. Leave empty for all of them.")] = None,
        session: Annotated[str | None, Field(description="Leave empty.")] = None,
    ) -> dict:
        """Check on the tasks given to agents with ask_agent.

        `state` "running" means the agent is still working: `last_activity` says what it is doing and `answer`
        holds what it has written so far. `state` "idle" means it has finished and `answer` is the result.
        When more than one agent has been asked, `tasks` lists each agent's task.
        """
        found = found_sessions(agent, session)
        if isinstance(found, dict):
            return found
        if len(found) == 1:
            return found[0].status()
        return {"tasks": [sess.status() for sess in found]}

    @mcp.tool()
    async def cancel(
        agent: Annotated[
            str | None, Field(description="Which agent to stop. Leave empty to stop every agent that is working.")
        ] = None,
        session: Annotated[str | None, Field(description="Leave empty.")] = None,
    ) -> dict:
        """Stop the task an agent is working on. Use it when the person says to stop, hang up or never mind.

        What the agent had written so far stays in `answer`.
        """
        found = found_sessions(agent, session)
        if isinstance(found, dict):
            return found
        tasks = [sess._task for sess in found if sess.current is not None and sess._task is not None]
        stopped = [sess.agent_name for sess in found if await sess.cancel()]
        log.info("cancel: %s", ", ".join(stopped) or "nothing running")
        if tasks:
            # Give the agents a moment to end their turns, so the reply says they stopped.
            await asyncio.wait(tasks, timeout=CANCEL_WAIT_S)
        if len(found) == 1:
            return {"cancelled": bool(stopped), **found[0].status()}
        return {"cancelled": stopped, "tasks": [sess.status() for sess in found]}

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
    parser.add_argument(
        "--watch",
        action="store_true",
        default=os.environ.get("ACP_MCP_WATCH") == "1",
        help="serve /watch, a page showing the agents at work, to a browser on this machine",
    )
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
    warm = os.environ.get("ACP_MCP_WARM_UP", "1") != "0"
    sessions = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(starlette_app):
        async with sessions(starlette_app):
            # Some agents take longer to start than a caller will wait for a tool call.
            warm_up = asyncio.create_task(broker.warm_up()) if warm else None
            try:
                yield
            finally:
                if warm_up is not None:
                    warm_up.cancel()
                    await asyncio.gather(warm_up, return_exceptions=True)
                await broker.close()

    app.router.lifespan_context = lifespan
    token = os.environ.get("ACP_MCP_TOKEN")
    if token:
        app = BearerAuth(app, token)
    elif args.host not in LOOPBACK_HOSTS:
        parser.error(f"ACP_MCP_TOKEN is required when listening on {args.host}. Set it, or use --host 127.0.0.1.")
    else:
        log.warning("ACP_MCP_TOKEN is not set: no sign-in, loopback only")
    if args.watch:
        app = Watch(app, broker)
        # The page asks several times a second.
        logging.getLogger("uvicorn.access").addFilter(lambda record: "/watch/state" not in record.getMessage())
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level.lower())
