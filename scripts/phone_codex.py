"""External tool for the temporary Reachy voice profile. Runs on the robot."""

import asyncio
import json
import logging
import os
from typing import ClassVar

from reachy_mini_conversation_app.mcp_client import RemoteMcpServerConfig, RemoteMcpToolClient
from reachy_mini_conversation_app.tools.core_tools import Tool

log = logging.getLogger(__name__)
POLL_S = 1.0
QUIET_S = 0.8


class PhoneCodex(Tool):
    # The app runs each invocation in its background tool manager. Only the
    # original ask returns the answer, through the app's normal speech queue.
    name = "phone_codex"
    description = (
        "Ask Codex in the background. Keep chatting. The answer will arrive automatically. "
        "Use status only on request. Use cancel for hang up or never mind."
    )
    parameters_schema: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["ask", "status", "cancel"]},
            "question": {"type": "string", "description": "The question for Codex. Only for ask."},
        },
        "required": ["action"],
        "additionalProperties": False,
    }

    def __init__(self):
        self.client = RemoteMcpToolClient(
            RemoteMcpServerConfig(
                alias="friendsv2",
                url="http://127.0.0.1:8772/mcp",
                headers={"Authorization": "Bearer " + os.environ["MCP_TOKEN_FRIENDSV2"]},
            )
        )
        self.pending = None
        self.phase = "idle"

    async def _call(self, name, **args):
        reply = await self.client.call_tool("friendsv2__" + name, {"agent": "codex", **args})
        if reply.get("status") == "error":
            raise RuntimeError("Codex bridge call failed")
        data = reply.get("structured_content") or json.loads(reply["text"])
        if isinstance(data, dict) and list(data) == ["result"]:
            data = data["result"]
        if (
            not isinstance(data, dict)
            or data.get("error")
            or data.get("agent") != "codex"
            or data.get("protocol_version") != 2
        ):
            raise RuntimeError("No valid Codex v2 result")
        return data

    async def __call__(self, deps, action, question="", **kwargs):
        if action == "status":
            return {"status": self.phase}
        if action == "cancel":
            if self.pending is None:
                return {"status": "No pending Codex call."}
            self.pending.set()
            self.phase = "hang-up requested"
            return {"status": self.phase}
        if action != "ask" or not isinstance(question, str) or not question.strip():
            return {"error": "Ask Codex a question."}
        if self.pending is not None:
            return {"status": "Already waiting for Codex. No new question sent."}

        self.pending = stop = asyncio.Event()
        self.phase = "calling Codex"
        session = None
        running = False
        try:
            # Never retry a submission. Short MCP requests keep the robot's 30s
            # transport timeout independent of how long Codex takes to finish.
            result = await self._call("ask_agent", prompt=question, wait_s=0)
            session = result["session"]
            message = result.get("message_id")
            while result["state"] == "running":
                running = True
                if not stop.is_set():
                    self.phase = "Codex is working" if message else "calling Codex"
                    try:
                        await asyncio.wait_for(stop.wait(), POLL_S)
                    except TimeoutError:
                        pass
                if stop.is_set():
                    stopped = await self._call("cancel", session=session)
                    if stopped.get("stop_reason") == "cancelled":
                        return {"status": "Codex stopped."}
                    return {"status": "Answer dismissed. Codex may still be working."}
                result = await self._call("agent_status", session=session)
                if (
                    result["session"] != session
                    or result.get("prompt", question) != question
                    or (message and result.get("message_id") != message)
                ):
                    return {"error": "The Codex call changed. No answer to read."}
                message = result.get("message_id")
            running = False
            if stop.is_set() or result.get("stop_reason") == "cancelled" or result.get("cancel_requested"):
                return {"status": "Codex call dismissed."}
            if (
                result["state"] != "idle"
                or result.get("acp_state") != "idle"
                or not message
                or result.get("stop_reason") != "end_turn"
                or not isinstance(result.get("answer"), str)
                or not result["answer"].strip()
            ):
                return {"error": "Codex did not return a complete answer."}

            self.phase = "answer ready"
            # is_idle() is false while the app detects speech. The app also
            # serializes spoken tool results behind its current response.
            loop = asyncio.get_running_loop()
            since = loop.time()
            while not stop.is_set():
                if not deps.movement_manager.is_idle():
                    since = loop.time()
                elif loop.time() - since >= QUIET_S:
                    return {"status": "Codex got back to you", "answer": result["answer"]}
                await asyncio.sleep(0.1)
            return {"status": "Codex answer dismissed."}
        except asyncio.CancelledError:
            if running:
                try:
                    async with asyncio.timeout(4):
                        await self._call("cancel", session=session)
                except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
                    log.warning("Could not confirm Codex cancellation: %s", type(exc).__name__)
            raise
        except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
            log.warning("Codex call failed: %s", type(exc).__name__)
            return {"error": "Lost contact with Codex or the call failed. No automatic retry."}
        finally:
            self.pending = None
            self.phase = "idle"
