"""Deterministic stdio ACP peer for the group-call test. No models or tools run."""

import json
import os
import sys


def send(**data):
    print(json.dumps({"jsonrpc": "2.0", **data}), flush=True)


def update(text):
    send(
        method="session/update",
        params={
            "sessionId": "same",
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}},
        },
    )


for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send(id=msg["id"], result={"protocolVersion": 1, "agentCapabilities": {}})
    elif method == "session/new":
        folder = msg["params"]["cwd"]
        send(id=msg["id"], result={"sessionId": "same"})
    elif method == "session/prompt":
        turn = msg["id"]
        if msg["params"]["prompt"][0]["text"].startswith("Reply with just"):
            update("hello")
            send(id=turn, result={"stopReason": "end_turn"})
            continue
        update(json.dumps([os.getcwd(), folder, os.getenv("ACP_MCP_TOKEN") is None]) + "\n")
        send(
            id="check",
            method="session/request_permission",
            params={
                "sessionId": "same",
                "toolCall": {
                    "toolCallId": "write",
                    "name": "Write",
                    "kind": "edit",
                    "title": "Write answer",
                    "rawInput": {"file_path": "answer.txt", "content": "hello"},
                },
                "options": [{"kind": k, "optionId": k, "name": k} for k in ("allow_once", "reject_once")],
            },
        )
    elif msg.get("id") == "check":
        update(msg["result"]["outcome"]["optionId"])
    elif method == "session/cancel":
        send(id=turn, result={"stopReason": "cancelled"})
