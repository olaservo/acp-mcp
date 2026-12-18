"""ACP client side: one connection per configured agent, sessions on it, turns per prompt."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

from acp import PROTOCOL_VERSION, RequestError, connect_to_agent
from acp.client.connection import ClientSideConnection
from acp.schema import (
    AgentMessageChunk,
    AgentThoughtChunk,
    AllowedOutcome,
    ClientCapabilities,
    DeniedOutcome,
    Implementation,
    PermissionOption,
    RequestPermissionResponse,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
    UserMessageChunk,
)

from .config import AgentConfig, PermissionPolicy

log = logging.getLogger(__name__)

MAX_EVENTS = 200


class AgentBusy(Exception):
    pass


class UnknownSession(KeyError):
    pass


@dataclass
class Turn:
    prompt: str
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    stop_reason: str | None = None
    cancel_requested: bool = False
    error: str | None = None
    text: list[str] = field(default_factory=list)
    thoughts: list[str] = field(default_factory=list)
    tool_calls: dict[str, dict] = field(default_factory=dict)
    permissions: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)

    @property
    def answer(self) -> str:
        return "".join(self.text)

    @property
    def elapsed_s(self) -> float:
        end = self.finished if self.finished is not None else time.monotonic()
        return round(end - self.started, 2)

    def last_activity(self) -> str | None:
        if self.tool_calls:
            last = list(self.tool_calls.values())[-1]
            return f"{last.get('status') or 'pending'}: {last.get('title')}"
        if self.text:
            return self.answer[-120:]
        if self.thoughts:
            return "thinking"
        return None

    def snapshot(self) -> dict:
        return {
            "prompt": self.prompt,
            "stop_reason": self.stop_reason,
            "cancel_requested": self.cancel_requested,
            "error": self.error,
            "elapsed_s": self.elapsed_s,
            "answer": self.answer,
            "tool_calls": list(self.tool_calls.values()),
            "permissions": list(self.permissions),
            "last_activity": self.last_activity(),
        }

    def apply(self, update: Any) -> None:
        kind = getattr(update, "session_update", type(update).__name__)
        if isinstance(update, AgentMessageChunk):
            content = update.content
            if getattr(content, "type", None) == "text":
                self.text.append(content.text)
            else:
                self._event(kind, content_type=getattr(content, "type", None))
        elif isinstance(update, AgentThoughtChunk):
            content = update.content
            if getattr(content, "type", None) == "text":
                self.thoughts.append(content.text)
        elif isinstance(update, ToolCallStart):
            self.tool_calls[update.tool_call_id] = {
                "id": update.tool_call_id,
                "title": update.title,
                "kind": update.kind,
                "status": update.status or "pending",
            }
        elif isinstance(update, ToolCallProgress):
            entry = self.tool_calls.setdefault(
                update.tool_call_id,
                {
                    "id": update.tool_call_id,
                    "title": None,
                    "kind": None,
                    "status": None,
                },
            )
            for name in ("title", "kind", "status"):
                value = getattr(update, name, None)
                if value is not None:
                    entry[name] = value
        elif isinstance(update, UserMessageChunk):
            return
        else:
            self._event(kind)

    def _event(self, kind: str, **extra: Any) -> None:
        if len(self.events) >= MAX_EVENTS:
            del self.events[0]
        self.events.append({"type": kind, "t": round(time.monotonic() - self.started, 2), **extra})


class AgentSession:
    def __init__(self, connection: AgentConnection, session_id: str) -> None:
        self.connection = connection
        self.session_id = session_id
        self.current: Turn | None = None
        self.history: list[Turn] = []
        self.closed = False
        self._task: asyncio.Task[Turn] | None = None

    @property
    def agent_name(self) -> str:
        return self.connection.config.name

    @property
    def state(self) -> str:
        if self.closed:
            return "closed"
        return "running" if self.current else "idle"

    def status(self) -> dict:
        """The current turn, or the last one. Same shape as an ask_agent result."""
        turn = self.current or (self.history[-1] if self.history else None)
        return {
            "session": self.session_id,
            "agent": self.agent_name,
            "state": self.state,
            **(turn.snapshot() if turn else {}),
        }

    def start(self, text: str) -> asyncio.Task[Turn]:
        """Begin a turn and return its task. The turn keeps running if the caller stops waiting."""
        if self.closed:
            raise UnknownSession(self.session_id)
        if self.current is not None:
            raise AgentBusy(self.session_id)
        turn = Turn(prompt=text)
        self.current = turn
        self._task = asyncio.create_task(self._run(turn), name=f"turn-{self.session_id}")
        return self._task

    async def _run(self, turn: Turn) -> Turn:
        try:
            response = await self.connection.conn.prompt(
                session_id=self.session_id, prompt=[TextContentBlock(text=turn.prompt)]
            )
            turn.stop_reason = response.stop_reason
        except RequestError as exc:
            turn.error = f"agent error: {exc}"
            turn.stop_reason = "error"
            log.warning("prompt on %s rejected: %s", self.session_id, turn.error)
        except asyncio.CancelledError:
            turn.error = "acp-mcp shut down during the turn"
            turn.stop_reason = "error"
            raise
        except Exception as exc:  # noqa: BLE001 - the turn records the failure
            turn.error = f"{type(exc).__name__}: {exc}"
            turn.stop_reason = "error"
            log.warning("prompt on %s failed, dropping connection: %s", self.session_id, turn.error)
            await self.connection.drop()
        finally:
            turn.finished = time.monotonic()
            self.history.append(turn)
            self.current = None
        log.info("turn on %s ended: %s after %ss", self.session_id, turn.stop_reason, turn.elapsed_s)
        return turn

    async def prompt(self, text: str) -> Turn:
        return await self.start(text)

    async def cancel(self) -> bool:
        if self.current is None:
            return False
        self.current.cancel_requested = True
        await self.connection.conn.cancel(session_id=self.session_id)
        return True

    def on_update(self, update: Any) -> None:
        if self.current is not None:
            self.current.apply(update)
        else:
            log.debug(
                "update outside a turn on %s: %s",
                self.session_id,
                getattr(update, "session_update", update),
            )


class AgentConnection:
    """Implements the ACP Client protocol for one agent endpoint. Routes by session id."""

    def __init__(self, config: AgentConfig, policy: PermissionPolicy, cwd: str) -> None:
        self.config = config
        self.policy = policy
        self.cwd = cwd
        self.conn: ClientSideConnection | None = None
        self.sessions: dict[str, AgentSession] = {}
        self.agent_info: dict | None = None
        self._lock = asyncio.Lock()
        self._stdio_cm: Any = None

    async def ensure_connected(self) -> ClientSideConnection:
        async with self._lock:
            if self.conn is not None:
                return self.conn
            if self.config.url:
                from acp.ws.client import create_websocket_stream

                headers = {}
                if token := self.config.resolve_token():
                    headers["X-Secret-Key"] = token
                transport = await create_websocket_stream(self.config.url, headers=headers)
                conn = connect_to_agent(self, transport)
            else:
                from acp import spawn_agent_process

                command = list(self.config.command or ())
                self._stdio_cm = spawn_agent_process(self, command[0], *command[1:], cwd=self.config.cwd)
                conn, _process = await self._stdio_cm.__aenter__()
            init = await conn.initialize(
                protocol_version=PROTOCOL_VERSION,
                client_capabilities=ClientCapabilities(),
                client_info=Implementation(name="acp-mcp", version="0.1.0"),
            )
            info = init.agent_info
            self.agent_info = {
                "protocol_version": init.protocol_version,
                "name": getattr(info, "name", None),
                "version": getattr(info, "version", None),
            }
            self.conn = conn
            log.info("connected to %s (%s)", self.config.name, self.agent_info)
            return conn

    async def new_session(self) -> AgentSession:
        conn = await self.ensure_connected()
        response = await conn.new_session(cwd=self.cwd)
        session = AgentSession(self, response.session_id)
        self.sessions[session.session_id] = session
        log.info("new session %s on %s", session.session_id, self.config.name)
        return session

    async def drop(self) -> None:
        """Forget a dead connection. Sessions on it are closed; the next prompt reconnects and starts fresh."""
        await self.close()

    async def close(self) -> None:
        current = asyncio.current_task()
        for session in self.sessions.values():
            session.closed = True
            if session._task is not None and session._task is not current and not session._task.done():
                session._task.cancel()
        if self.conn is not None:
            conn, self.conn = self.conn, None
            try:
                await conn.close()
            except Exception:  # noqa: BLE001, S110 - already dead
                pass
        if self._stdio_cm is not None:
            await self._stdio_cm.__aexit__(None, None, None)
            self._stdio_cm = None

    # --- ACP Client protocol ---------------------------------------------------------------

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        session = self.sessions.get(session_id)
        if session is None:
            log.debug("update for unknown session %s", session_id)
            return
        session.on_update(update)

    async def request_permission(
        self,
        session_id: str,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        **kwargs: Any,
    ) -> RequestPermissionResponse:
        title = tool_call.title or tool_call.tool_call_id
        allow = self.policy.decide(title)
        wanted = ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
        chosen = next((o for k in wanted for o in options if o.kind == k), None)
        session = self.sessions.get(session_id)
        record = {
            "tool": title,
            "kind": tool_call.kind,
            "decision": chosen.kind if chosen else "cancelled",
            "raw_input": tool_call.raw_input,
        }
        log.info("permission %s -> %s", title, record["decision"])
        if session is not None and session.current is not None:
            session.current.permissions.append(record)
        if chosen is None:
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
        return RequestPermissionResponse(outcome=AllowedOutcome(outcome="selected", option_id=chosen.option_id))


class Broker:
    """Owns one AgentConnection per configured agent and a default session per agent."""

    def __init__(
        self,
        agents: dict[str, AgentConfig],
        policy: PermissionPolicy,
        cwd: str | None = None,
    ) -> None:
        self.agents = agents
        self.policy = policy
        self.cwd = cwd or os.getcwd()
        self.connections: dict[str, AgentConnection] = {}
        self.default_sessions: dict[str, str] = {}
        self.last_session: str | None = None

    @property
    def default_agent(self) -> str:
        return next(iter(self.agents))

    def connection(self, agent: str) -> AgentConnection:
        if agent not in self.agents:
            raise KeyError(f"unknown agent {agent!r}; configured: {sorted(self.agents)}")
        if agent not in self.connections:
            self.connections[agent] = AgentConnection(self.agents[agent], self.policy, self.cwd)
        return self.connections[agent]

    def find_session(self, session_id: str | None = None) -> AgentSession:
        """The named session, or the one used most recently."""
        session_id = session_id or self.last_session
        if session_id is None:
            raise UnknownSession("no session yet")
        for connection in self.connections.values():
            if session_id in connection.sessions:
                return connection.sessions[session_id]
        raise UnknownSession(session_id)

    async def resolve_session(self, agent: str | None, session_id: str | None, new_session: bool) -> AgentSession:
        session = await self._resolve_session(agent or self.default_agent, session_id, new_session)
        self.last_session = session.session_id
        return session

    async def _resolve_session(self, agent: str, session_id: str | None, new_session: bool) -> AgentSession:
        if session_id and not new_session:
            return self.find_session(session_id)
        connection = self.connection(agent)
        if not new_session:
            default = self.default_sessions.get(agent)
            if default and default in connection.sessions and not connection.sessions[default].closed:
                return connection.sessions[default]
        session = await connection.new_session()
        if not new_session or agent not in self.default_sessions:
            self.default_sessions[agent] = session.session_id
        return session

    def list_sessions(self) -> list[dict]:
        return [s.status() for c in self.connections.values() for s in c.sessions.values()]

    async def close(self) -> None:
        for connection in self.connections.values():
            await connection.close()
