"""User-profile discovery and temporary data isolation, with no real profile writes."""

import os
import sys
import tempfile
from pathlib import Path

import pytest

from manosaba_mcp import cli, config
from manosaba_mcp.subscriptions import _child_env


def test_explicit_home_precedes_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "windows_user_home", lambda: str(tmp_path / "other"))
    assert config.Settings().db == tmp_path.resolve() / "cases.sqlite3"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows per-user environment")
def test_filtered_environment_still_reads_user_profile(tmp_path, monkeypatch):
    import winreg

    monkeypatch.delenv("MANOSABA_HOME")
    monkeypatch.setenv("TEST_HOME_ROOT", str(tmp_path))

    def query(key, name):
        assert name == "MANOSABA_HOME"
        return r"%TEST_HOME_ROOT%\统一 目录", winreg.REG_EXPAND_SZ

    monkeypatch.setattr(winreg, "QueryValueEx", query)
    assert config.Settings().home == tmp_path.resolve() / "统一 目录"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows per-user environment")
def test_missing_user_setting_keeps_old_default(tmp_path, monkeypatch):
    import winreg

    def missing(*_):
        raise FileNotFoundError

    monkeypatch.delenv("MANOSABA_HOME")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(winreg, "QueryValueEx", missing)
    assert config.Settings().home == tmp_path / "ManosabaMCP"


def test_profile_temp_visible_to_cli_children(tmp_path, monkeypatch):
    for k in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(k, str(tmp_path / "old"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "old"))
    home = tmp_path / "陪玩"
    cli.use_profile_temp(home)
    env = _child_env()
    for k in ("TEMP", "TMP", "TMPDIR"):
        assert env[k] == os.environ[k] == str(home / "tmp")
    with tempfile.TemporaryDirectory() as path:
        assert Path(path).parent == home / "tmp"
    assert not Path(path).exists()


def test_cli_home_option_never_opens_the_default_profile(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("MANOSABA_HOME")
    monkeypatch.setattr(config, "windows_user_home", lambda: pytest.fail("read real profile"))
    monkeypatch.setattr(sys, "argv", ["manosaba", "--home", str(tmp_path), "config"])
    cli.main()
    assert "--home" in capsys.readouterr().out
