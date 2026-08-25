"""Agent registry and permission policy, both read from the environment.

ACP_MCP_AGENTS              JSON object: name -> {url, token_env?, token?} or {command: [...], cwd?}
ACP_MCP_AGENTS_FILE         path to the same JSON, used when ACP_MCP_AGENTS is unset
ACP_MCP_PERMISSION_DEFAULT  allow | deny (default deny)
ACP_MCP_ALLOW_TOOLS         comma-separated substrings; a permission request whose tool title
                            contains one (case-insensitive) is allowed
ACP_MCP_DENY_TOOLS          same shape, checked first
ACP_MCP_CWD                 working directory handed to session/new (default: this process's cwd)
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_AGENTS: dict[str, dict] = {
    "goose": {
        "url": "ws://127.0.0.1:3284/acp",
        "token_env": "GOOSE_SERVER__SECRET_KEY",
    },
}


@dataclass(frozen=True)
class AgentConfig:
    name: str
    url: str | None = None
    token_env: str | None = None
    token: str | None = None
    command: tuple[str, ...] | None = None
    cwd: str | None = None

    @classmethod
    def from_dict(cls, name: str, data: Mapping) -> AgentConfig:
        command = data.get("command")
        if isinstance(command, str):
            command = (command,)
        elif command is not None:
            command = tuple(command)
        cfg = cls(
            name=name,
            url=data.get("url"),
            token_env=data.get("token_env"),
            token=data.get("token"),
            command=command,
            cwd=data.get("cwd"),
        )
        if not cfg.url and not cfg.command:
            raise ValueError(f"agent {name!r}: needs either 'url' or 'command'")
        return cfg

    def resolve_token(self) -> str | None:
        if self.token:
            return self.token
        if self.token_env:
            return os.environ.get(self.token_env)
        return None

    def describe(self) -> dict:
        return {
            "name": self.name,
            "transport": "websocket" if self.url else "stdio",
            "target": self.url or " ".join(self.command or ()),
            "authenticated": self.resolve_token() is not None,
        }


def load_agents(env: Mapping[str, str] | None = None) -> dict[str, AgentConfig]:
    env = os.environ if env is None else env
    raw = env.get("ACP_MCP_AGENTS")
    data = None
    if raw:
        data = json.loads(raw)
    elif path := env.get("ACP_MCP_AGENTS_FILE"):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data is None:
        data = DEFAULT_AGENTS
    return {name: AgentConfig.from_dict(name, spec) for name, spec in data.items()}


def _split(value: str | None) -> tuple[str, ...]:
    return tuple(part.strip().lower() for part in (value or "").split(",") if part.strip())


@dataclass(frozen=True)
class PermissionPolicy:
    """Decides session/request_permission without a human. Deny substrings win over allow."""

    default_allow: bool = False
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> PermissionPolicy:
        env = os.environ if env is None else env
        default = env.get("ACP_MCP_PERMISSION_DEFAULT", "deny").strip().lower()
        if default not in ("allow", "deny"):
            raise ValueError(f"ACP_MCP_PERMISSION_DEFAULT must be allow or deny, got {default!r}")
        return cls(
            default_allow=default == "allow",
            allow=_split(env.get("ACP_MCP_ALLOW_TOOLS")),
            deny=_split(env.get("ACP_MCP_DENY_TOOLS")),
        )

    def decide(self, title: str) -> bool:
        needle = title.lower()
        if any(part in needle for part in self.deny):
            return False
        if any(part in needle for part in self.allow):
            return True
        return self.default_allow

    def describe(self) -> dict:
        return {
            "default": "allow" if self.default_allow else "deny",
            "allow": list(self.allow),
            "deny": list(self.deny),
        }
