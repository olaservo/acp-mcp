"""Fixed bearer token check for the Streamable HTTP transport."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging

log = logging.getLogger(__name__)

MIN_TOKEN_LENGTH = 32
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")

_UNAUTHORIZED = json.dumps(
    {"jsonrpc": "2.0", "error": {"code": -32001, "message": "Unauthorized"}, "id": None}
).encode()


def _digest(value: bytes) -> bytes:
    return hashlib.sha256(value).digest()


class BearerAuth:
    """ASGI middleware: 401 unless the request carries `Authorization: Bearer <token>`."""

    def __init__(self, app, token: str) -> None:
        if len(token) < MIN_TOKEN_LENGTH:
            raise ValueError(f"ACP_MCP_TOKEN must be at least {MIN_TOKEN_LENGTH} characters.")
        self.app = app
        self._expected = _digest(f"Bearer {token}".encode())

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        header = next((value for name, value in scope["headers"] if name == b"authorization"), b"")
        if hmac.compare_digest(_digest(header), self._expected):
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        log.warning(
            "rejected %s %s from %s: bad or missing token", scope["method"], scope["path"], client and client[0]
        )
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b"Bearer"),
                    (b"content-length", str(len(_UNAUTHORIZED)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": _UNAUTHORIZED})
