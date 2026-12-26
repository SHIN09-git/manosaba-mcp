from __future__ import annotations

from pathlib import Path

import pytest

from manosaba_mcp.config import Settings
from manosaba_mcp.store import Ledger


def pytest_configure():
    # Keep test-only player profiles separate from other Windows Python installations.
    import os

    root = Path(__file__).resolve().parents[1] / ".local" / "pytest"
    root.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", str(root))


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.delenv("MANOSABA_API_TOKEN", raising=False)
    monkeypatch.delenv("MANOSABA_SERVICE", raising=False)
    monkeypatch.setenv("MANOSABA_HOME", str(tmp_path))


@pytest.fixture
def cfg(tmp_path):
    return Settings(home=tmp_path)


@pytest.fixture
def db(cfg):
    return Ledger(cfg.db)
