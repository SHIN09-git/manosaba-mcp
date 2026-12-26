import json

import pytest

from scripts.register_antigravity import register


def test_register_empty_and_idempotent(tmp_path):
    path = tmp_path / "mcp_config.json"
    path.touch()
    register(path, "python3")
    original = path.read_bytes()
    assert json.loads(original)["mcpServers"]["manosaba"]["args"] == ["-m", "manosaba_mcp", "stdio"]
    register(path, "other")
    assert path.read_bytes() == original


def test_preserve_other_servers(tmp_path):
    path = tmp_path / "cfg.json"
    path.write_text('{"mcpServers":{"existing":{"command":"app"}},"other":true}')
    register(path, "python3")
    obj = json.loads(path.read_bytes())
    assert obj["other"] and obj["mcpServers"]["existing"]["command"] == "app"
    path.write_text("!invalid!")
    with pytest.raises(ValueError):
        register(path, "ignored")
    assert path.read_text() == "!invalid!"
