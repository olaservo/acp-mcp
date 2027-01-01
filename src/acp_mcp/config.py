"""Agent registry and permission policy, both read from the environment.

ACP_MCP_AGENTS              JSON object: name -> {url, token_env?, token?} or {command: [...], cwd?, env?},
                            each with an optional description that tells the caller what the agent is for
ACP_MCP_AGENTS_FILE         path to the same JSON, used when ACP_MCP_AGENTS is unset
ACP_MCP_PERMISSION_DEFAULT  allow | deny (default deny)
ACP_MCP_ALLOW_TOOLS         comma-separated substrings; a permission request whose tool title
                            contains one (case-insensitive) is allowed
ACP_MCP_DENY_TOOLS          same shape, checked first
ACP_MCP_WARM_UP             0 to connect to an agent only when it is first asked (default: connect at start)
ACP_MCP_CWD                 working directory handed to session/new (default: this process's cwd)
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from acp.schema import ToolCallUpdate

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
    env: Mapping[str, str] | None = None
    description: str | None = None
    file_access: str | None = None
    allow_tools: tuple[str, ...] | None = None
    first_ask: Mapping | None = None
    display: Mapping | None = None
    protocol_version: int = 1

    @classmethod
    def from_dict(cls, name: str, data: Mapping) -> AgentConfig:
        version = data.get("protocol_version", 1)
        if type(version) is not int or version not in (1, 2):
            raise ValueError(f"agent {name!r}: protocol_version must be 1 or 2")
        if version == 2:
            if data.get("url") or not data.get("command"):
                raise ValueError(f"agent {name!r}: ACP v2 needs a stdio command")
            if data.get("file_access", "none") != "none" or data.get("allow_tools"):
                raise ValueError(f"agent {name!r}: ACP v2 rejects all permission requests")
        command = data.get("command")
        if isinstance(command, str):
            command = (command,)
        elif command is not None:
            command = tuple(command)
        cfg = cls(
            name=name,
            protocol_version=version,
            url=data.get("url"),
            token_env=data.get("token_env"),
            token=data.get("token"),
            command=command,
            cwd=data.get("cwd"),
            env=data.get("env"),
            description=data.get("description"),
            file_access=data.get("file_access"),
        )
        if "allow_tools" in data:
            tools = data["allow_tools"]
            if not isinstance(tools, list) or not all(isinstance(t, str) and t.strip() for t in tools):
                raise ValueError(f"agent {name!r}: allow_tools must be a list of tool titles")
            cfg = replace(cfg, allow_tools=tuple(tools))
        if "first_ask" in data:
            hook = data["first_ask"]
            if not isinstance(hook, dict) or not str(hook.get("url", "")).startswith(("http://", "https://")):
                raise ValueError(f"agent {name!r}: first_ask needs an http url")
            if hook.keys() - {"url", "json", "again_after_s", "hold_s"}:
                raise ValueError(f"agent {name!r}: first_ask takes url, json, again_after_s and hold_s")
            hold = hook.get("hold_s", 0)
            if not isinstance(hold, (int, float)) or not 0 <= hold <= 10:
                raise ValueError(f"agent {name!r}: hold_s must be from 0 to 10")
            cfg = replace(cfg, first_ask=hook)
        if "display" in data:
            show = data["display"]
            if not isinstance(show, dict) or show.keys() - {"title", "color", "tools", "model"}:
                raise ValueError(f"agent {name!r}: display takes title, color, tools and model")
            if not isinstance(show.get("tools", {}), dict):
                raise ValueError(f"agent {name!r}: display tools must map a tool title to a label")
            cfg = replace(cfg, display=show)
        if cfg.cwd is not None and not (isinstance(cfg.cwd, str) and cfg.cwd.strip()):
            raise ValueError(f"agent {name!r}: cwd must be a non-empty path")
        if "file_access" in data:
            if cfg.file_access not in ("none", "read", "read_write"):
                raise ValueError(f"agent {name!r}: file_access must be none, read or read_write")
            if cfg.file_access != "none" and not cfg.cwd:
                raise ValueError(f"agent {name!r}: file access needs an explicit cwd")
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
            "protocol_version": self.protocol_version,
            **({"permissions": "reject all"} if self.protocol_version == 2 else {}),
            "description": self.description,
            "file_access": self.file_access,
            "allow_tools": None if self.allow_tools is None else list(self.allow_tools),
            "transport": "websocket" if self.url else "stdio",
            "target": self.url or " ".join(self.command or ()),
            "authenticated": self.resolve_token() is not None,
        }


# Only recognise single-file operations with an explicit path. A title is display
# text, and an execution request can mention any filename or tool name there.
_FILE_TOOLS = {
    "read": ("read", {"offset", "limit", "pages"}),
    "read_file": ("read", {"offset", "limit"}),
    "write": ("edit", {"content"}),
    "write_file": ("edit", {"content"}),
    "edit": ("edit", {"old_string", "new_string", "replace_all"}),
}


def allow_file_request(access: str, cwd: str, tool: ToolCallUpdate) -> bool:
    spec = _FILE_TOOLS.get((tool.name or "").lower())
    if not spec or access not in ("read", "read_write"):
        return False
    kind, fields = spec
    if tool.kind != kind or (kind == "edit" and access != "read_write"):
        return False
    args = tool.raw_input
    if not isinstance(args, dict):
        return False
    keys = args.keys() & {"path", "file_path"}
    if len(keys) != 1 or args.keys() - keys - fields:
        return False
    paths = [args[keys.pop()], *(loc.path for loc in tool.locations or [])]
    try:
        root = Path(cwd).resolve(strict=True)
        if not root.is_dir():
            return False
        for value in paths:
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                return False
            path = Path(value)
            if ".." in path.parts or (path.anchor and not path.is_absolute()):
                return False
            if os.name == "nt" and (
                path.drive.startswith("\\\\") or ":" in value[len(path.drive) :] or path.is_reserved()
            ):
                return False
            target = (root / path).resolve()
            if root not in target.parents or target.is_dir():
                return False
    except (OSError, ValueError, RuntimeError):
        return False
    return True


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
