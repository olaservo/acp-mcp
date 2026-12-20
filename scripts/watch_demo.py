"""Shows /watch with made-up calls: one friend, then two, then four. No agents or models run.

uv run python scripts/watch_demo.py
"""

import asyncio
import time

import uvicorn
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute

from acp_mcp.client import AgentSession, Broker, Turn
from acp_mcp.config import AgentConfig, PermissionPolicy
from acp_mcp.watch import Watch

PORT = 8771
FRIENDS = {
    "music-teacher": ("Music teacher", "#7a2fb5", "fast-agent-acp", "DeepSeek V4.1 Flash 1214"),
    "librarian": ("Librarian", "#0b6e4f", "goose", "GLM 5.3 Flash"),
    "coder": ("Coder", "#b3430b", "@agentclientprotocol/claude-agent-acp", "Opus 5.5"),
    "joker": ("Joke writer", "#1c56b8", "@agentclientprotocol/codex-acp", "GPT-6 Luna"),
}
CALLS = {
    "music-teacher": (
        "Which buttons make an E minor seven chord, and is it in any of the songs?",
        [("Looking in the songbook", "E minor seven"), ("Reading a note", "songs/Example song.md")],
        "Hold the Min and m7 buttons, then press the E key. It isn't in your songs yet, but plain E minor is.",
    ),
    "librarian": (
        "When was Silent Night first sung?",
        [("Searching the notes", "Silent Night")],
        "On Christmas Eve in 1818, in Oberndorf, Austria.",
    ),
    "coder": (
        "Can you make the lights blink in three-four time?",
        [("Reading a file", "lights/blink.py"), ("Writing a file", "lights/waltz.py")],
        "Yes. I wrote waltz.py. It blinks once on each bar and dims on beats two and three.",
    ),
    "joker": ("We need a short Christmas joke.", [], "What do you get if you cross a snowman and a robot? Frostbytes."),
}


async def play(broker: Broker, name: str, ring_s: float, pace: float) -> None:
    prompt, steps, answer = CALLS[name]
    session = broker.connections[name].sessions["demo"]
    turn = session.current = Turn(prompt=prompt)
    turn.hold_until = time.monotonic() + ring_s if ring_s else None
    await asyncio.sleep(ring_s + pace)
    for i, (title, what) in enumerate(steps):
        call = turn.tool_calls[str(i)] = {"id": str(i), "title": title, "kind": None, "status": "in_progress"}
        turn.inputs[str(i)] = {"text": what}
        await asyncio.sleep(pace)
        call["status"] = "completed"
    await asyncio.sleep(pace / 2)
    for word in answer.split(" "):
        turn.text.append(word + " ")
        await asyncio.sleep(0.08)
    turn.finished, turn.stop_reason, session.current = time.monotonic(), "end_turn", None
    session.history.append(turn)


async def main() -> None:
    broker = Broker(
        {
            n: AgentConfig(name=n, url="ws://demo", display={"title": t, "color": c, "model": m})
            for n, (t, c, _, m) in FRIENDS.items()
        },
        PermissionPolicy(),
        ".",
    )
    for name in FRIENDS:
        connection = broker.connection(name)
        connection.conn = object()
        connection.agent_info = {"name": FRIENDS[name][2]}
        connection.sessions["demo"] = AgentSession(connection, "demo")
    pages = set()

    async def robot(ws) -> None:
        await ws.accept()
        pages.add(ws)
        try:
            while True:
                request = await ws.receive_json()
                tools = ["dance", "orchid__play", "friends__ask_agent", "notes__read_note"]
                result = {"profile": "user_personalities/music", "enabled_tools": tools}
                await ws.send_json({"jsonrpc": "2.0", "id": request["id"], "result": result})
        except Exception:  # noqa: BLE001 - the page went away
            pages.discard(ws)

    async def tell(method: str, **params) -> None:
        for ws in list(pages):
            try:
                await ws.send_json({"method": f"conversation.{method}", "params": params})
            except Exception:  # noqa: BLE001
                pages.discard(ws)

    async def scene(asked: str, names: list[str], reply: str, ring_s: float) -> None:
        await tell("turn", state="listening")
        await tell("transcript", role="user", text=asked, final=True)
        await asyncio.sleep(3)
        await tell("turn", state="thinking")
        await asyncio.gather(*(play(broker, n, ring_s, 2 + i * 0.7) for i, n in enumerate(names)))
        await tell("turn", state="speaking")
        await tell("transcript", role="assistant", text=reply, final=True)
        await asyncio.sleep(7)
        await tell("turn", state="ready")
        await asyncio.sleep(6)

    async def show() -> None:
        while True:
            for session in (broker.connections[n].sessions["demo"] for n in FRIENDS):
                session.history.clear()
            await asyncio.sleep(4)
            await scene("How do I play E minor seven?", ["music-teacher"], "Hold Min and m7, then press E!", 4.5)
            await scene(
                "Ask two friends about Silent Night.", ["music-teacher", "librarian"], "It was first sung in 1818!", 0
            )
            await scene("Call everybody!", list(FRIENDS), "All four friends helped. I have the best friends!", 3)
            await asyncio.sleep(4)

    server = uvicorn.Server(
        uvicorn.Config(
            Watch(Starlette(routes=[WebSocketRoute("/rpc", robot)]), broker),
            host="127.0.0.1",
            port=PORT,
            log_level="warning",
        )
    )
    print(f"http://127.0.0.1:{PORT}/watch?linger=12&app=ws://127.0.0.1:{PORT}/rpc", flush=True)
    shows = asyncio.create_task(show())
    await server.serve()
    shows.cancel()


asyncio.run(main())
