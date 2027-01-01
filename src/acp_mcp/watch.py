"""A page that shows the agents at work, for a screen on the machine this server runs on."""

from __future__ import annotations

import json
import time
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs

from .auth import LOOPBACK_HOSTS
from .client import AgentSession, Broker, Turn
from .config import AgentConfig

PAGE = Path(__file__).with_name("watch.html")
DESKTOP = PAGE.with_name("reachysoft.html")
MAX_DETAIL = 70


def detail(raw_input: Any) -> str:
    """The first text argument of a tool call. For a file, its name, and for a skill, its folder."""
    if not isinstance(raw_input, dict):
        return ""
    text = next((v.strip() for v in raw_input.values() if isinstance(v, str) and v.strip()), "")
    if "/" in text and "\n" not in text and "://" not in text:
        path = PurePosixPath(text)
        text = path.parent.name if path.name == "SKILL.md" else path.stem
    return text if len(text) <= MAX_DETAIL else text[: MAX_DETAIL - 1] + "…"


def harness(info: dict | None) -> str | None:
    """The agent program's own name, without package details: "@scope/codex-acp" is "codex"."""
    name = (info or {}).get("name")
    return name.split("/")[-1].removesuffix("-acp") if name else None


def model(config: AgentConfig, session: AgentSession | None) -> str | None:
    """What the session reports, or the --model in the agent's command, or the one in its display settings."""
    if session is not None and session.model:
        return session.model
    command = list(config.command or ())
    for i, part in enumerate(command):
        value = command[i + 1] if part == "--model" and i + 1 < len(command) else part.partition("--model=")[2]
        if value:
            return value.split("?")[0].split("/")[-1].split(":")[0].replace("-", " ")
    return (config.display or {}).get("model")


def describe_turn(turn: Turn, labels: dict[str, str]) -> dict:
    now = time.monotonic()
    running = turn.finished is None
    ringing = turn.hold_until is not None and now < turn.hold_until
    if ringing:
        state = "ringing"
    elif running:
        state = "stopping" if turn.cancel_requested else "working"
    elif turn.stop_reason == "cancelled":
        state = "stopped"
    else:
        state = "error" if turn.error else "done"
    # A caller that is still being held has not been given the answer, so the page waits for it too.
    ended = None if running or ringing else now - max(turn.finished, turn.hold_until or 0)
    return {
        "id": turn.started,
        "state": state,
        "prompt": turn.prompt,
        "answer": "" if ringing else turn.answer,
        "steps": [
            {
                "text": labels.get(call["title"] or "", call["title"] or "tool"),
                "detail": detail(turn.inputs.get(call["id"])),
                "state": "failed"
                if call["status"] == "failed"
                else "done"
                if call["status"] == "completed"
                else "busy",
            }
            for call in turn.tool_calls.values()
        ],
        "seconds": turn.elapsed_s,
        "ended_s_ago": None if ended is None else round(ended, 1),
    }


def snapshot(broker: Broker) -> dict:
    agents = []
    for name, config in broker.agents.items():
        connection = broker.connections.get(name)
        sessions: list[AgentSession] = list(connection.sessions.values()) if connection else []
        turns = [t for s in sessions if (t := s.current or (s.history[-1] if s.history else None))]
        turn = max(turns, key=lambda t: (t.finished is None, t.started), default=None)
        # A session with no turn yet still knows its model.
        session = next((s for s in sessions if turn and turn in (s.current, *s.history[-1:])), (sessions or [None])[-1])
        display = config.display or {}
        agents.append(
            {
                "name": name,
                "title": display.get("title") or name.replace("-", " ").replace("_", " ").capitalize(),
                "color": display.get("color"),
                "harness": harness(connection.agent_info) if connection else None,
                "model": model(config, session),
                "connected": bool(
                    connection
                    and connection.conn
                    and (config.protocol_version == 1 or any(not s.closed for s in sessions))
                ),
                "protocol_version": (connection.agent_info or {}).get("protocol_version") if connection else None,
                "turn": describe_turn(turn, display.get("tools") or {}) if turn else None,
            }
        )
    return {"agents": agents}


def is_local(scope) -> bool:
    """Both the caller and the address it used are this machine, so a tunnel or another site's page does not count."""
    client = scope.get("client")
    host = next((v.decode("latin-1") for k, v in scope["headers"] if k == b"host"), "")
    host = host[1:].split("]")[0] if host.startswith("[") else host.split(":")[0]
    return bool(client) and client[0] in LOOPBACK_HOSTS and host in LOOPBACK_HOSTS


class Watch:
    """ASGI middleware: /watch and /watch/state for a browser on this machine, with no sign-in."""

    def __init__(self, app, broker: Broker) -> None:
        self.app = app
        self.broker = broker

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["path"] not in ("/watch", "/watch/state"):
            await self.app(scope, receive, send)
            return
        status, kind = 200, b"text/html; charset=utf-8"
        if not is_local(scope) or scope["method"] != "GET":
            status, kind, body = 403, b"text/plain", b"Only for a browser on this machine."
        elif scope["path"] == "/watch":
            body = PAGE.read_bytes()
            if parse_qs(scope.get("query_string", b"").decode("latin-1")).get("view") == ["reachysoft"]:
                body = body.replace(b"<!-- Optional desktop -->", DESKTOP.read_bytes())
        else:
            kind, body = b"application/json", json.dumps(snapshot(self.broker)).encode()
        headers = [
            (b"content-type", kind),
            (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"),
            (b"x-frame-options", b"DENY"),
        ]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})
