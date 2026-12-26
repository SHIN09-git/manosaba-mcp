"""Exercise a real MCP client subprocess outside the project directory."""

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def check(command: str, args: list[str], home=None):
    params = StdioServerParameters(
        command=command,
        args=args,
        cwd=str(Path.home()),
        env={"MANOSABA_HOME": str(home)} if home else {},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        tools = [item.name for item in (await client.list_tools()).tools]
        assert tools == ["sync", "find", "note", "look", "seal"], tools
        out = await client.call_tool("sync", {})
        assert not out.isError
        # Never print actual case content or a model credential.
        print("stdio OK:", ", ".join(tools), "sync OK")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--antigravity", action="store_true")
    args = ap.parse_args()
    if args.antigravity:
        config = json.loads((Path.home() / ".gemini/config/mcp_config.json").read_text("utf-8-sig"))
        spec = config["mcpServers"]["manosaba"]
        asyncio.run(check(spec["command"], spec["args"]))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(check(sys.executable, ["-m", "manosaba_mcp", "stdio"], tmp))
