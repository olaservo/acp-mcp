"""Offline ACP v2 stdio fixture. No credentials, model, file access or network."""

import json
import os
import sys

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"


def send(**obj):
    print(json.dumps({"jsonrpc": "2.0", **obj}), flush=True)


def update(kind, **extra):
    send(method="session/update", params={"sessionId": sid, "update": {"sessionUpdate": kind, **extra}})


def text(value):
    return {"type": "text", "text": value}


def state(value, **extra):
    update("state_update", state=value, **extra)


def say(message, value):
    update("agent_message_chunk", messageId=message, content=text(value))


def finish(reason="end_turn", **extra):
    state("idle", stopReason=reason, **extra)


for line in sys.stdin:
    msg = json.loads(line)
    args = msg.get("params", {})
    method = msg.get("method")
    ident = msg.get("id")
    if method == "initialize":
        assert args["protocolVersion"] == 2 and args["info"]["name"] == "acp-mcp"
        assert not any(k.upper().startswith("ACP_MCP_") for k in os.environ)
        if mode in ("fallback", "malformed"):
            send(
                id=ident,
                result={
                    "protocolVersion": 1 if mode == "fallback" else 2,
                    "agentInfo": {"name": "legacy", "version": "1"},
                    "agentCapabilities": {},
                },
            )
        else:
            send(
                id=ident,
                result={
                    "protocolVersion": 2,
                    "info": {"name": "rehearsal", "version": "1"},
                    "capabilities": {} if mode == "no-session" else {"session": {}},
                },
            )
    elif method == "session/new":
        assert os.path.samefile(args["cwd"], os.getcwd()) and not args.get("mcpServers")
        sid = f"session-{ident}"
        send(id=ident, result={"sessionId": sid})
    elif method == "session/prompt":
        sid = args["sessionId"]
        prompt = args["prompt"][0]["text"]
        uid = f"user-{ident}"
        if prompt == "held":
            held = ident
            state("running")
            continue
        if prompt == "reject":
            send(id=ident, error={"code": -32602, "message": "Rejected"})
            continue
        if prompt != "late":
            send(id=ident, result={"messageId": uid})
        state("running", background=[])
        update("user_message", messageId=uid, content=args["prompt"])
        mid = f"answer-{ident}"
        if prompt == "disconnect":
            break
        if prompt == "wait":
            say(mid, "Still working")
        elif prompt == "background":
            say(mid, "Answer before background work ends")
            update("tool_call_update", toolCallId=mid, title="Check", status="in_progress")
            finish(background=[{"type": "tool_call", "toolCallId": mid}])
        elif prompt == "error":
            finish("error", error={"code": -32603, "message": "Model unavailable"})
        elif prompt == "permission":
            state("requires_action")
            send(
                id="ask",
                method="session/request_permission",
                params={
                    "sessionId": sid,
                    "title": "Run command",
                    "options": [
                        {"name": "Yes", "kind": "allow_once", "optionId": "yes"},
                        {"name": "No", "kind": "reject_once", "optionId": "no"},
                    ],
                },
            )
        elif prompt == "patch":
            update("agent_thought_chunk", messageId=mid, content=text("private"))
            say(mid, "draft")
            say(mid + "b", "Second")
            update("agent_message", messageId=mid, content=[text("First")])
            say(mid, "!")
            update("tool_call_update", toolCallId=mid, title="Listen", status="in_progress")
            update("tool_call_update", toolCallId=mid, status="completed")
            finish(background=[])
        else:
            say(mid, "Reachy heard ")
            say(mid, prompt)
            finish()
        if prompt == "late":
            send(id=ident, result={"messageId": uid})
    elif method == "session/cancel":
        assert "id" not in msg
        sid = args["sessionId"]
        if prompt == "held":
            send(id=held, error={"code": -32800, "message": "Request cancelled"})
        finish("cancelled")
    elif ident == "ask":
        outcome = msg["result"]["outcome"]
        assert outcome["outcome"] == "selected" and outcome["optionId"] == "no"
        state("running")
        say(mid, "Permission denied")
        finish()
    elif method:
        send(id=ident, error={"code": -32601, "message": "Unknown method"})
