"""Add one local stdio server. Refuse to overwrite existing entries or malformed JSON."""

import json
import os
import sys
import tempfile
from pathlib import Path


def register(path: Path, python: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    orig = path.read_bytes() if path.exists() else b""
    data = json.loads(orig.decode("utf-8-sig")) if orig.strip() else {}
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise TypeError("Invalid mcp_config.json")
    servers = data.setdefault("mcpServers", {})
    if "manosaba" in servers:
        print("Antigravity: existing manosaba entry kept.")
        return
    servers["manosaba"] = {"command": python, "args": ["-m", "manosaba_mcp", "stdio"]}
    content = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with tempfile.NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf-8", delete=False
    ) as fh:
        tmp = Path(fh.name)
        fh.write(content)
    try:
        if (path.read_bytes() if path.exists() else b"") != orig:
            raise RuntimeError("Antigravity configuration was concurrently changed")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    print("Antigravity: registered manosaba in", path)


if __name__ == "__main__":
    register(Path.home() / ".gemini" / "config" / "mcp_config.json", sys.executable)
