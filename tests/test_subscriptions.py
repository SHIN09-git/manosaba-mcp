"""Sanitized fixtures only. These tests never start either subscription CLI."""

import asyncio
import time

import pytest

from manosaba_mcp import subscriptions as s
from manosaba_mcp.store import Problem


def codex_data():
    return (
        {"account": {"type": "chatgpt"}},
        {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {
                        "windowDurationMins": 300,
                        "usedPercent": 40,
                        "resetsAt": 1800000000,
                    },
                    "secondary": {
                        "windowDurationMins": 10080,
                        "usedPercent": 27,
                        "resetsAt": 1800001000,
                    },
                }
            }
        },
    )


def neon_data():
    return {
        "command": {
            "data": {
                "groups": [
                    {
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "remaining_fraction": 0.45135,
                                "reset_time": "2027-01-01T00:00:00Z",
                            },
                            {
                                "id": "gemini-5h",
                                "remaining_fraction": 0.82,
                                "reset_time": "2027-01-01T01:00:00+01:00",
                            },
                        ]
                    }
                ]
            }
        }
    }


def test_limits_by_duration_and_login():
    account, limits = codex_data()
    assert s.codex_quota(account, limits) == s.Quota(73, 1800001000, 60, 1800000000)
    bare = {"rateLimits": {"primary": limits["rateLimitsByLimitId"]["codex"]["secondary"]}}
    assert s.codex_quota(account, bare) == s.Quota(73, 1800001000)
    for acc in ({}, {"account": {"type": "apiKey"}}):
        with pytest.raises(Problem, match="订阅登录"):
            s.codex_quota(acc, limits)
    for reason in ({"rateLimitReachedType": "week"}, {"spendControlReached": True}):
        with pytest.raises(Problem):
            s.codex_quota(account, {"rateLimits": {**bare["rateLimits"], **reason}})
    with pytest.raises(Problem):
        s.codex_quota(account, {**bare, "ordinaryUsageAllowed": False})


def test_neon_buckets_by_id():
    both = neon_data()
    assert s.neon_quota(both) == s.Quota(45.135, 1798761600, 82, 1798761600)
    both["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = 1.2
    with pytest.raises(ValueError):
        s.neon_quota(both)


@pytest.mark.parametrize("bad", [False, "2", None, -1, 101, float("inf"), float("nan")])
def test_no_guesses_about_invalid_usage(bad):
    with pytest.raises(ValueError):
        s._percent(bad)


def test_narrow_environment(monkeypatch):
    blocked = (
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "CODEX_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "CODEX_CONFIG",
        "AGY_API_KEY",
        "MANOSABA_API_TOKEN",
    )
    for key in blocked:
        monkeypatch.setenv(key, "dummy")
    env = s._child_env()
    assert all(key not in env for key in blocked)


async def test_invalid_or_expired_cli_is_fail_closed(monkeypatch):
    monkeypatch.setattr(s, "executable", lambda engine: "noop")

    async def stale(*args):
        return s.Quota(90, int(time.time()) - 1)

    async def garbled(*args):
        return "bad-output-not-for-display"

    monkeypatch.setattr(s, "_codex_usage", stale)
    monkeypatch.setattr(s, "_run", garbled)
    for engine in ("neon", "astra"):
        with pytest.raises(Problem, match="确认额度") as blocked:
            await s.check_quota(engine)
        assert "bad-output" not in str(blocked.value)


async def test_subprocess_teardown_on_cancel(tmp_path):
    import sys

    entered = asyncio.Event()
    children = []

    async def fake_long_runner():
        async with s._process(
            [sys.executable, "-c", "import time;time.sleep(30)"], tmp_path
        ) as child:
            children.append(child)
            entered.set()
            await child.communicate()

    job = asyncio.create_task(fake_long_runner())
    await asyncio.wait_for(entered.wait(), 4)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(job, 5)
    assert children[0].returncode is not None


def test_executable_finds_t3_managed_agy(monkeypatch, tmp_path):
    import os
    from pathlib import Path

    if os.name != "nt":
        pytest.skip("Windows-only path lookup")
    monkeypatch.setattr(s.shutil, "which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    base = tmp_path / ".t3/tools/antigravity-acp/win32-x64"
    active_bin = base / "versions/abc123/agy.exe"
    other_bin = base / "versions/def456/agy.exe"
    active_bin.parent.mkdir(parents=True)
    other_bin.parent.mkdir(parents=True)
    active_bin.write_bytes(b"")
    other_bin.write_bytes(b"")
    (base / "active.json").write_text('{"releaseId":"abc123"}', encoding="utf-8")
    assert s.executable("neon") == str(active_bin)
    assert s.executable("helium") == str(active_bin)
    assert s.quota_bucket("helium") == "neon"
    assert s.quota_bucket("astra") == "astra"
    assert s.SHORT_NAMES == {"astra": "Astra", "neon": "Neon", "helium": "Helium"}


def test_job_object_closes_handle_on_assign_failure(monkeypatch):
    import os
    import sys
    import types

    if os.name != "nt":
        pytest.skip("Windows-only JobObject test")
    closed = []

    class FakeHandle:
        def __init__(self, label):
            self.label = label

        def Close(self):
            closed.append(self.label)

    fake_win32job = types.SimpleNamespace(
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE=0x2000,
        JobObjectExtendedLimitInformation=9,
        CreateJobObject=lambda *_args: FakeHandle("job"),
        QueryInformationJobObject=lambda *_args: {"BasicLimitInformation": {"LimitFlags": 0}},
        SetInformationJobObject=lambda *_args: None,
        AssignProcessToJobObject=lambda *_args: (_ for _ in ()).throw(
            RuntimeError("assign failed")
        ),
    )
    fake_win32api = types.SimpleNamespace(
        OpenProcess=lambda *_args: FakeHandle("proc"),
    )
    fake_win32con = types.SimpleNamespace(PROCESS_SET_QUOTA=0x100, PROCESS_TERMINATE=0x1)
    monkeypatch.setitem(sys.modules, "win32job", fake_win32job)
    monkeypatch.setitem(sys.modules, "win32api", fake_win32api)
    monkeypatch.setitem(sys.modules, "win32con", fake_win32con)
    with pytest.raises(RuntimeError, match="assign failed"):
        s._job(12345)
    assert closed == ["proc", "job"]
