"""Opt-in ACP v2 Preview client for Reachy's stdio friends."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from acp import RequestError
from acp.experimental import v2
from acp.experimental.v2 import schema as wire
from pydantic import ValidationError

if TYPE_CHECKING:
    from .client import AgentConnection, Turn

# Distinct from the short MCP wait: an abandoned or broken friend cannot keep a turn forever.
TURN_LIMIT_S = 900
SETUP_LIMIT_S = 60


@dataclass
class Foreground:
    """One voice request at a time. Insertion and foreground completion can arrive in either order."""

    idle: asyncio.Event = field(default_factory=asyncio.Event)
    submitted: bool = False
    started: bool = False
    messages: dict[str, list[str]] = field(default_factory=dict)

    @property
    def answer(self) -> str:
        return "\n".join("".join(m) for m in self.messages.values() if m)

    def update(self, turn: Turn, update: Any) -> None:
        if self.idle.is_set():
            return
        kind = update.session_update
        if kind == "state_update":
            if update.state in ("running", "requires_action"):
                self.started = True
            if update.state == "idle" and not self.started:
                return  # Initial session snapshot, before foreground work.
            if update.state == "idle":
                turn.stop_reason = update.stop_reason or "unknown"
                if update.stop_reason == "error" or update.error:
                    turn.error = update.error.message if update.error else "Agent reported an error"
                self.idle.set()
        elif isinstance(update, (wire.AgentMessageUpdate, wire.AgentMessageChunk)):
            # IDs can interleave. A full content array replaces any chunks already received.
            parts = self.messages.setdefault(update.message_id, [])
            if isinstance(update, wire.AgentMessageChunk):
                if isinstance(update.content, wire.TextContentBlock):
                    parts.append(update.content.text)
            elif "content" in update.model_fields_set:
                parts[:] = [b.text for b in update.content or () if isinstance(b, wire.TextContentBlock)]

        elif isinstance(update, wire.SessionToolCallUpdate):
            key = update.tool_call_id
            entry = turn.tool_calls.setdefault(key, {"id": key, "title": None, "kind": None, "status": "pending"})
            for name in ("title", "kind", "status"):
                if name in update.model_fields_set:
                    entry[name] = getattr(update, name)
            if "raw_input" in update.model_fields_set:
                turn.inputs[key] = update.raw_input
        else:
            # Never mix user echoes, reasoning or subagent messages into Reachy's answer.
            turn._event(kind)


class Callbacks:
    def __init__(self, owner: AgentConnection):
        self.owner = owner

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        if session := self.owner.sessions.get(session_id):
            session.on_update(update)

    async def request_permission(
        self, session_id: str, title: str, options: list[wire.PermissionOption], **kwargs: Any
    ) -> wire.RequestPermissionResponse:
        # Unattended voice profile. Never infer authorization from a spoken request or a tool title.
        session = self.owner.sessions.get(session_id)
        choice = next((o for o in options if o.kind == "reject_once"), None)
        if session and session.current:
            session.current.permissions.append({"tool": title, "decision": "reject_once" if choice else "cancelled"})
        if choice:
            outcome = wire.SelectedPermissionOutcomeVariant(outcome="selected", option_id=choice.option_id)
        else:
            outcome = wire.CancelledPermissionOutcome(outcome="cancelled")
        return wire.RequestPermissionResponse(outcome=outcome)


async def initialize(owner: AgentConnection, writer: asyncio.StreamWriter, reader: asyncio.StreamReader):
    conn = v2.connect_to_agent(Callbacks(owner), writer, reader)
    try:
        async with asyncio.timeout(SETUP_LIMIT_S):
            try:
                init = await conn.initialize(
                    protocol_version=2,
                    info=wire.Implementation(name="acp-mcp", version="0.1.0"),
                    capabilities=wire.ClientCapabilities(),
                )
            except ValidationError:
                # Validation errors can include parts of the peer's response.
                raise ValueError(
                    "Expected an ACP v2 initialize reply. Check the adapter or use protocol_version 1."
                ) from None
            if init.protocol_version != 2 or init.capabilities.session is None:
                raise ValueError("The configured friend must negotiate ACP v2 and advertise session support.")
            return conn, init
    except BaseException:
        await conn.close()
        raise


async def prompt(conn: v2.ClientSideConnection, session_id: str, turn: Turn, process: asyncio.subprocess.Process):
    progress = turn.foreground
    assert progress is not None

    async def run():
        if turn.cancel_requested:
            # A hang-up can arrive before this task gets its first timeslice.
            turn.stop_reason = "cancelled"
            return
        progress.submitted = True
        try:
            receipt = await conn.prompt(session_id=session_id, prompt=[wire.TextContentBlock(text=turn.prompt)])
        except RequestError as exc:
            # A held prompt dropped before insertion gets a cancellation error, not a message ID.
            if exc.code != -32800 or not turn.cancel_requested:
                raise
            if progress.started:
                await progress.idle.wait()
            turn.stop_reason = "cancelled"
            return
        turn.message_id = receipt.message_id
        await progress.idle.wait()

    # A disconnect after the prompt reply no longer fails an outstanding RPC.
    work = asyncio.create_task(run())
    exit_task = asyncio.create_task(process.wait())
    try:
        async with asyncio.timeout(TURN_LIMIT_S):
            await asyncio.wait({work, exit_task}, return_when=asyncio.FIRST_COMPLETED)
            if not work.done():
                raise ConnectionError("ACP v2 friend exited before completing the turn")
            await work
    except TimeoutError as exc:
        raise TimeoutError("ACP v2 friend did not finish the turn in time") from exc
    finally:
        for task in (work, exit_task):
            task.cancel()
        await asyncio.gather(work, exit_task, return_exceptions=True)
