"""ACP client side: one connection per configured agent, sessions on it, turns per prompt."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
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

from . import preview
from .config import AgentConfig, PermissionPolicy, allow_file_request

log = logging.getLogger(__name__)

MAX_EVENTS = 200
STDIO_LINE_LIMIT = 16 * 1024 * 1024


def reported_model(config_options: Any) -> str | None:
    """The name of the model a session says it uses, if its agent lists one among its settings."""
    for option in config_options or ():
        if getattr(option, "category", None) != "model" and getattr(option, "id", None) != "model":
            continue
        current = getattr(option, "current_value", None)
        choices = [c for o in getattr(option, "options", None) or () for c in getattr(o, "options", None) or [o]]
        return next((c.name for c in choices if getattr(c, "value", None) == current), None) or current or None
    return None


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
    inputs: dict[str, Any] = field(default_factory=dict)
    hold_until: float | None = None
    foreground: preview.Foreground | None = None
    message_id: str | None = None

    @property
    def answer(self) -> str:
        return self.foreground.answer if self.foreground else "".join(self.text)

    @property
    def elapsed_s(self) -> float:
        end = self.finished if self.finished is not None else time.monotonic()
        return round(end - self.started, 2)

    def last_activity(self) -> str | None:
        if self.tool_calls:
            last = list(self.tool_calls.values())[-1]
            return f"{last.get('status') or 'pending'}: {last.get('title')}"
        if answer := self.answer:
            return answer[-120:]
        if self.thoughts:
            return "thinking"
        return None

    def snapshot(self) -> dict:
        return {
            **({"message_id": self.message_id} if self.foreground else {}),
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
            self.inputs[update.tool_call_id] = update.raw_input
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
            if update.raw_input is not None:
                self.inputs[update.tool_call_id] = update.raw_input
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
        self.acp_state: str | None = None
        self.background_count: int | None = None
        self.model: str | None = None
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
            **(
                {"protocol_version": 2, "acp_state": self.acp_state, "background_count": self.background_count}
                if self.connection.config.protocol_version == 2
                else {}
            ),
            "session": self.session_id,
            "agent": self.agent_name,
            "state": self.state,
            **(turn.snapshot() if turn else {}),
        }

    def start(self, text: str) -> asyncio.Task[Turn]:
        """Begin a turn and return its task. The turn keeps running if the caller stops waiting."""
        if self.closed:
            raise UnknownSession(self.session_id)
        if self.current is not None or self.acp_state in ("running", "requires_action"):
            raise AgentBusy(self.session_id)
        turn = Turn(prompt=text)
        if self.connection.config.protocol_version == 2:
            turn.foreground = preview.Foreground()
        self.current = turn
        self._task = asyncio.create_task(self._run(turn), name=f"turn-{self.session_id}")
        return self._task

    async def _run(self, turn: Turn) -> Turn:
        try:
            if turn.foreground:
                await preview.prompt(self.connection.conn, self.session_id, turn, self.connection.process)
            else:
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
        if self.closed:
            return False
        if self.current is None:
            if self.acp_state in ("running", "requires_action"):
                await self.connection.conn.cancel_session(session_id=self.session_id)
                return True
            return False
        turn = self.current
        if turn.foreground and turn.foreground.idle.is_set():
            return False
        turn.cancel_requested = True
        if turn.foreground:
            if turn.foreground.submitted:
                await self.connection.conn.cancel_session(session_id=self.session_id)
        else:
            await self.connection.conn.cancel(session_id=self.session_id)
        return True

    def on_update(self, update: Any) -> None:
        if self.connection.config.protocol_version == 2 and update.session_update == "state_update":
            # This snapshot belongs to the session even after the voice turn has ended.
            self.acp_state = update.state
            background = getattr(update, "background", None)
            self.background_count = None if background is None else len(background)
        if (options := getattr(update, "config_options", None)) is not None:
            self.model = reported_model(options) or self.model
        if self.current is not None:
            if self.current.foreground:
                self.current.foreground.update(self.current, update)
            else:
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
        self.cwd = str((Path(cwd) / config.cwd).resolve()) if config.cwd else cwd
        self.conn: ClientSideConnection | preview.v2.ClientSideConnection | None = None
        self.process: asyncio.subprocess.Process | None = None
        self.sessions: dict[str, AgentSession] = {}
        self.agent_info: dict | None = None
        self._lock = asyncio.Lock()
        self._stdio_cm: Any = None
        self._stderr_task: asyncio.Task | None = None

    async def ensure_connected(self) -> ClientSideConnection | preview.v2.ClientSideConnection:
        async with self._lock:
            if self.process is not None and self.process.returncode is not None:
                await self.close()
            if self.conn is not None:
                return self.conn
            try:
                conn, init = await self._connect()
            except BaseException:
                await self.close()
                raise
            info = init.info if self.config.protocol_version == 2 else init.agent_info
            self.agent_info = {
                "protocol_version": init.protocol_version,
                "name": getattr(info, "name", None),
                "version": getattr(info, "version", None),
            }
            self.conn = conn
            log.info("connected to %s (%s)", self.config.name, self.agent_info)
            return conn

    async def _connect(self):
        if self.config.url:
            from acp.ws.client import create_websocket_stream

            headers = {}
            if token := self.config.resolve_token():
                headers["X-Secret-Key"] = token
            transport = await create_websocket_stream(self.config.url, headers=headers)
            conn = connect_to_agent(self, transport)
        else:
            from acp.transports import spawn_stdio_transport

            # Keep the owner's sign-in environment without passing the bridge token or other friends' config.
            env = {**os.environ, **(self.config.env or {})}
            env = {k: v for k, v in env.items() if not k.upper().startswith("ACP_MCP_")}
            transport_cm = spawn_stdio_transport(
                *self.config.command,
                env=env,
                cwd=self.cwd if self.config.cwd else None,
                limit=STDIO_LINE_LIMIT,
                stderr=asyncio.subprocess.PIPE,
            )
            reader, writer, self.process = await transport_cm.__aenter__()
            self._stdio_cm = transport_cm
            self._stderr_task = asyncio.create_task(self._log_stderr(self.process.stderr))
            if self.config.protocol_version == 2:
                return await preview.initialize(self, writer, reader)
            conn = connect_to_agent(self, writer, reader)
        try:
            init = await conn.initialize(
                protocol_version=PROTOCOL_VERSION,
                client_capabilities=ClientCapabilities(),
                client_info=Implementation(name="acp-mcp", version="0.1.0"),
            )
            return conn, init
        except BaseException:
            await conn.close()
            raise

    async def _log_stderr(self, stream: asyncio.StreamReader | None) -> None:
        """Drain the agent's stderr so it cannot fill up and stall, and keep it in the log."""
        while stream is not None and (line := await stream.readline()):
            log.info("[%s] %s", self.config.name, line.decode(errors="replace").rstrip())

    async def new_session(self) -> AgentSession:
        conn = await self.ensure_connected()
        if self.config.protocol_version == 2:
            try:
                async with asyncio.timeout(preview.SETUP_LIMIT_S):
                    response = await conn.new_session(cwd=self.cwd, mcp_servers=[])
            except (ConnectionError, TimeoutError):
                await self.drop()
                raise
        else:
            response = await conn.new_session(cwd=self.cwd)
        session = AgentSession(self, response.session_id)
        session.model = reported_model(response.config_options)
        self.sessions[session.session_id] = session
        log.info("new session %s on %s", session.session_id, self.config.name)
        return session

    async def drop(self) -> None:
        """Forget a dead connection. Sessions on it are closed; the next prompt reconnects and starts fresh."""
        await self.close()

    async def close(self) -> None:
        current = asyncio.current_task()
        pending = []
        for session in self.sessions.values():
            session.closed = True
            if session._task is not None and session._task is not current and not session._task.done():
                session._task.cancel()
                pending.append(session._task)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self.conn is not None:
            conn, self.conn = self.conn, None
            try:
                await conn.close()
            except Exception:  # noqa: BLE001, S110 - already dead
                pass
        if self._stdio_cm is not None:
            manager, self._stdio_cm = self._stdio_cm, None
            await manager.__aexit__(None, None, None)
            self.process = None
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            await asyncio.gather(self._stderr_task, return_exceptions=True)
            self._stderr_task = None

    # --- ACP Client protocol ---------------------------------------------------------------

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        session = self.sessions.get(session_id)
        if session is None:
            log.debug("update for unknown session %s", session_id)
            return
        session.on_update(update)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        # Adapters send their own notices, such as sign-in status. Nothing here acts on them.
        log.debug("[%s] notification %s", self.config.name, method)

    async def request_permission(
        self,
        session_id: str,
        tool_call: ToolCallUpdate,
        options: list[PermissionOption],
        **kwargs: Any,
    ) -> RequestPermissionResponse:
        title = tool_call.title or tool_call.tool_call_id
        access = self.config.file_access
        listed = self.config.allow_tools
        if access is None and listed is None:
            allow = self.policy.decide(title)
            wanted = ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
        else:
            allow = (
                session_id in self.sessions
                and self.sessions[session_id].current is not None
                and not any(part in title.lower() for part in self.policy.deny)
                and (title in (listed or ()) or allow_file_request(access or "none", self.cwd, tool_call))
            )
            wanted = ("allow_once", "reject_once") if allow else ("reject_once",)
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
        self._last: AgentSession | None = None
        self._session_locks: dict[str, asyncio.Lock] = {}

    @property
    def default_agent(self) -> str:
        return next(iter(self.agents))

    def connection(self, agent: str) -> AgentConnection:
        if agent not in self.agents:
            raise KeyError(f"unknown agent {agent!r}; configured: {sorted(self.agents)}")
        if agent not in self.connections:
            self.connections[agent] = AgentConnection(self.agents[agent], self.policy, self.cwd)
        return self.connections[agent]

    def find_session(self, session_id: str | None = None, agent: str | None = None) -> AgentSession:
        """The named session, or the one used most recently."""
        if session_id is None and self._last is not None and (not agent or agent == self._last.agent_name):
            return self._last
        matches = [
            conn.sessions[session_id]
            for name, conn in self.connections.items()
            if (not agent or agent == name) and session_id in conn.sessions
        ]
        if len(matches) > 1:
            raise ValueError("More than one agent uses this session ID. Specify the agent too.")
        if not matches:
            raise UnknownSession(session_id or "no session yet")
        return matches[0]

    def sessions_for(self, agent: str | None = None, session_id: str | None = None) -> list[AgentSession]:
        """What a status or cancel call means: a named session, one agent's session, or every agent's."""
        if session_id:
            return [self.find_session(session_id, agent)]
        if agent:
            if agent not in self.agents:
                raise KeyError(f"unknown agent {agent!r}; configured: {sorted(self.agents)}")
            if agent not in self.default_sessions:
                raise UnknownSession(f"{agent} has not been asked anything yet")
            return [self.find_session(self.default_sessions[agent], agent)]
        sessions = [self.find_session(sid, name) for name, sid in self.default_sessions.items()]
        # A warmed connection has no task to report until its first prompt.
        sessions = [s for s in sessions if s.current or s.history]
        sessions.extend(
            sess
            for conn in self.connections.values()
            for sess in conn.sessions.values()
            if sess not in sessions and (sess.current or sess is self._last)
        )
        if not sessions:
            raise UnknownSession("no session yet")
        return sessions

    async def resolve_session(self, agent: str | None, session_id: str | None, new_session: bool) -> AgentSession:
        if session_id and not new_session:
            session = self.find_session(session_id, agent)
        else:
            session = await self._resolve_session(agent or self.default_agent, new_session)
        self._last = session
        return session

    async def _resolve_session(self, agent: str, new_session: bool) -> AgentSession:
        connection = self.connection(agent)
        # A first call can arrive while this agent is warming up.
        async with self._session_locks.setdefault(agent, asyncio.Lock()):
            default = connection.sessions.get(self.default_sessions.get(agent, ""))
            if connection.process is not None and connection.process.returncode is not None:
                await connection.close()
            if not new_session and default and not default.closed:
                return default
            session = await connection.new_session()
            self.default_sessions[agent] = session.session_id
            return session

    async def warm_up(self) -> None:
        """Connect every agent and open its session, so the first ask does not pay for the start-up."""

        async def one(agent: str) -> None:
            try:
                await self._resolve_session(agent, False)
            except Exception as exc:  # noqa: BLE001 - the first ask will try again and report it
                log.warning("could not start %s: %s: %s", agent, type(exc).__name__, exc)

        await asyncio.gather(*(one(agent) for agent in self.agents))

    def list_sessions(self) -> list[dict]:
        return [s.status() for c in self.connections.values() for s in c.sessions.values()]

    async def close(self) -> None:
        for connection in self.connections.values():
            await connection.close()
