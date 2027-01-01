"""Start a separate Reachy MCP endpoint using the installed ACP v2 adapters."""

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

from acp_mcp.server import main as serve

ADAPTERS = {
    "codex": ("codex-acp", "2.18.0"),
    "claude": ("claude-agent-acp", "0.120.1"),
}


def profile(friend: str, root: Path, npm_root: Path) -> dict:
    agents = {}
    for name in ADAPTERS if friend == "both" else [friend]:
        package, tested = ADAPTERS[name]
        folder = npm_root / "@agentclientprotocol" / package
        entry = folder / "dist" / "index.js"
        if not entry.is_file():
            raise SystemExit(f"Missing {entry}. Tested with @agentclientprotocol/{package}@{tested}.")
        version = json.loads((folder / "package.json").read_text(encoding="utf-8"))["version"]
        if version != tested:
            print(f"Using {package} {version}. Tested with {tested}.")
        workspace = root / name
        workspace.mkdir(parents=True, exist_ok=True)
        agents[name] = {
            "command": ["node", str(entry)],
            "cwd": str(workspace.resolve()),
            "protocol_version": 2,
            "file_access": "none",
            "description": f"Ask {name} a question. Keep the answer short enough to say aloud.",
        }
        # The adapter may bundle an older CLI than the user's native installation.
        if name == "claude" and not os.getenv("CLAUDE_CODE_EXECUTABLE") and (cli := shutil.which("claude")):
            agents[name]["env"] = {"CLAUDE_CODE_EXECUTABLE": cli}
    return agents


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--friend", choices=[*ADAPTERS, "both"], default="codex")
    parser.add_argument("--host", default="127.0.0.1", help="Use the bridge machine's LAN address for Reachy.")
    parser.add_argument("--port", type=int, default=8772)
    parser.add_argument("--workspace", type=Path, default=Path.home() / "reachy-v2")
    parser.add_argument("--npm-root", type=Path)
    parser.add_argument("--token-file", type=Path, help="Use an existing bearer token file instead of ACP_MCP_TOKEN.")
    args = parser.parse_args()
    if args.token_file:
        os.environ["ACP_MCP_TOKEN"] = args.token_file.read_text(encoding="utf-8-sig").strip()
    if not shutil.which("node"):
        parser.error("Node.js is required")
    npm_root = args.npm_root
    if npm_root is None:
        npm = shutil.which("npm")
        if not npm:
            parser.error("Set --npm-root to your global node_modules folder")
        npm_root = Path(subprocess.check_output([npm, "root", "-g"], text=True).strip())
    agents = profile(args.friend, args.workspace, npm_root)
    os.environ["ACP_MCP_AGENTS"] = json.dumps(agents)
    os.environ["ACP_MCP_WARM_UP"] = "1"
    os.environ["ACP_MCP_PERMISSION_DEFAULT"] = "deny"
    # Let the robot keep talking while the friend works.
    os.environ.setdefault("ACP_MCP_WAIT_S", "3")
    serve(["--transport", "streamable-http", "--host", args.host, "--port", str(args.port), "--watch"])


if __name__ == "__main__":
    main()
