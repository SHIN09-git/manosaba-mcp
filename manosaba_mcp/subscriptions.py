"""CLI discovery, usage checks and child isolation. Live turns are implemented in live.py."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import StringConstraints

from . import __version__
from .store import Problem

SERVICE_PATTERN = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}"
MODEL_PATTERN = r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,159}"
CLI_PATTERN = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}"
Engine = Annotated[
    str,
    StringConstraints(
        pattern=rf"^(?:astra|neon|helium|(?:agy|codex):{CLI_PATTERN}|api:{SERVICE_PATTERN}:{MODEL_PATTERN})$"
    ),
]
NeonEffort = Literal["low", "medium", "high", "xhigh"]
Effort = Literal["low", "medium", "high", "xhigh", "max", "ultra", "persistent", "minimal", "none"]
EFFORTS: dict[Effort, str] = {
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "极高",
    "max": "Max",
    "ultra": "Ultra",
    "persistent": "持续",
    "minimal": "极低",
    "none": "关闭",
}
NEON_EFFORTS = {k: EFFORTS[k] for k in ("low", "medium", "high", "xhigh")}
NEON_MODELS: dict[Effort, str] = {
    "low": "gemini-4-neon-low",
    "medium": "gemini-4-neon-medium",
    "high": "gemini-4-neon-high",
    "xhigh": "gemini-4-neon-xhigh",
}
HELIUM_MODELS: dict[Effort, str] = {
    "low": "gemini-helium-low",
    "medium": "gemini-helium-medium",
    "high": "gemini-helium-high",
    "xhigh": "gemini-helium-xhigh",
}
NAMES = {"astra": "Astra · 中", "neon": "Neon · 高", "helium": "Helium · 高"}
SHORT_NAMES = {"astra": "Astra", "neon": "Neon", "helium": "Helium"}
MODEL = {
    "astra": "gpt-6.3-astra",
    "neon": NEON_MODELS["high"],
    "helium": HELIUM_MODELS["high"],
}


def is_api(engine: str) -> bool:
    return engine.startswith("api:")


def is_agy(engine: str) -> bool:
    return engine in ("neon", "helium", "agy-third") or engine.startswith("agy:")


def quota_bucket(engine: str) -> str:
    if is_api(engine):
        return "api"
    if engine == "agy-third" or engine.startswith("agy:claude-"):
        return "agy-third"
    return "neon" if is_agy(engine) else "astra"


def default_effort(engine: Engine) -> Effort:
    return "high" if is_agy(engine) else "medium"


def model_id(engine: Engine, effort: Effort = "high") -> str:
    if engine == "neon":
        return NEON_MODELS[effort]
    if engine == "helium":
        return HELIUM_MODELS[effort]
    if engine.startswith("codex:"):
        return engine.split(":", 1)[1]
    if engine.startswith("agy:"):
        return engine.split(":", 1)[1] + "-" + effort
    if is_api(engine):
        return engine.split(":", 2)[2]
    return MODEL[engine]


def short_name(engine: Engine) -> str:
    if engine in SHORT_NAMES:
        return SHORT_NAMES[engine]
    if is_api(engine):
        return "API · " + model_id(engine).rsplit("/", 1)[-1][:28]
    slug = engine.partition(":")[2]
    if is_agy(engine):
        slug = re.sub(r"^gemini-(?:[0-9.]+-)?", "", slug)
        slug = re.sub(r"(?<=\d)-(?=\d+$)", ".", slug)
        return slug.replace("-", " ").title()
    if slug.startswith("gpt-"):
        version, _, family = slug[4:].partition("-")
        return f"GPT-{version} {family.replace('-', ' ').title()}".strip()
    return slug


def engine_name(engine: Engine, effort: Effort | None = None) -> str:
    if is_api(engine):
        return f"{engine.split(':')[1]} · {model_id(engine)}"
    return f"{short_name(engine)} · {EFFORTS[effort or default_effort(engine)]}"


# These settings apply only to this child. The CLI must not use overage credits or tools.
NEON_SETTINGS = {
    "useG1Credits": False,
    "allowNonWorkspaceAccess": False,
    "agentMode": "",
    "toolPermission": "strict",
    "permissions": {
        "deny": [
            "command(*)",
            "read_file(*)",
            "write_file(*)",
            "read_url(*)",
            "execute_url(*)",
            "mcp(*)",
        ],
    },
}
CODEX_OPTS = [
    "-c",
    'forced_login_method="chatgpt"',
    "-c",
    'model_provider="openai"',
    "-c",
    'web_search="disabled"',
    "-c",
    "project_doc_max_bytes=0",
    "-c",
    "mcp_servers={}",
    "-c",
    'approval_policy="never"',
    "--disable",
    "shell_tool",
    "--disable",
    "multi_agent",
    "--disable",
    "plugins",
    "--disable",
    "hooks",
    "--disable",
    "apps",
    "--disable",
    "image_generation",
]


@dataclass(frozen=True)
class Quota:
    weekly: float
    reset: int
    short: float | None = None
    short_reset: int | None = None


@dataclass(frozen=True)
class Result:
    text: str
    refs: list[int]
    total: int | None
    cached: int = 0


def _percent(value) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 100 or not math.isfinite(value):
        raise ValueError("Invalid usage")
    return round(value, 4)


def _epoch(value):
    if isinstance(value, str):
        value = int(datetime.fromisoformat(value).timestamp())
    if type(value) is not int or value <= 0:
        raise ValueError("Invalid reset")
    return value


def codex_quota(account: dict, limits: dict) -> Quota:
    if (account.get("account") or {}).get("type") != "chatgpt":
        raise Problem("请先在 Codex 用 ChatGPT 订阅登录。不会切到 API。", 403)
    data = (limits.get("rateLimitsByLimitId") or {}).get("codex") or limits["rateLimits"]
    if (
        data.get("spendControlReached")
        or data.get("rateLimitReachedType")
        or limits.get("ordinaryUsageAllowed") is False
    ):
        raise Problem("Codex 当前没有可用的订阅额度。")
    windows = {
        f.get("windowDurationMins"): f for f in [data.get("primary"), data.get("secondary")] if f
    }
    week = windows[10080]
    short = windows.get(300)
    return Quota(
        100 - _percent(week["usedPercent"]),
        _epoch(week["resetsAt"]),
        100 - _percent(short["usedPercent"]) if short else None,
        _epoch(short["resetsAt"]) if short and short.get("resetsAt") else None,
    )


def neon_quota(payload: dict, bucket: str = "neon") -> Quota:
    def remaining(bucket):
        value = bucket["remaining_fraction"]
        if type(value) not in (int, float) or not 0 <= value <= 1:
            raise ValueError("Invalid fraction")
        return _percent(value * 100)

    groups = payload["command"]["data"]["groups"]
    buckets = {b["id"]: b for g in groups for b in g["buckets"]}
    prefix = "3p" if bucket == "agy-third" else "gemini"
    week, short = buckets[prefix + "-weekly"], buckets[prefix + "-5h"]
    return Quota(
        remaining(week),
        _epoch(week["reset_time"]),
        remaining(short),
        _epoch(short["reset_time"]) if short.get("reset_time") else None,
    )


def _child_env() -> dict[str, str]:
    # Exclude model API credentials, injected profiles, app-server routing and user API tokens.
    keep = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "USERNAME",
        "USERDOMAIN",
        "LANG",
        "LC_ALL",
        "TERM",
        "CODEX_HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS",
        "SYSTEMDRIVE",
        "COMPUTERNAME",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    if os.name == "nt":
        import winreg

        with (
            contextlib.suppress(OSError),
            winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key,
        ):
            for name in ("CODEX_HOME", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY"):
                if not env.get(name):
                    with contextlib.suppress(OSError):
                        value = winreg.QueryValueEx(key, name)[0]
                        if isinstance(value, str) and value:
                            env[name] = value
    env.update(NO_COLOR="1", AGY_CLI_GRAPHICS="off")
    return env


def executable(engine: Engine) -> str:
    engine = quota_bucket(engine)
    if engine == "api":
        raise Problem("API 模型不使用订阅客户端。", 422)
    app = "codex" if engine == "astra" else "agy"
    path = shutil.which(app + (".exe" if os.name == "nt" else ""))
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", Path.home()))
        # A stale standalone CLI can precede the desktop build and lack newer models.
        if engine == "astra":
            builds = [
                p
                for p in (local / "OpenAI/Codex/bin").glob("*/codex.exe")
                if p.is_file()
                and len(p.parent.name) == 16
                and all(c in "0123456789abcdef" for c in p.parent.name.lower())
            ]
            if path:
                builds.append(Path(path))
            if builds:
                return str(max(builds, key=lambda p: p.stat().st_mtime))
    if path:
        return path
    if os.name == "nt":
        for name in (
            ["Programs/OpenAI/Codex/bin/codex.exe"]
            if engine == "astra"
            else ["agy/bin/agy.exe", "ManosabaMCP/tools/agy.exe"]
        ):
            if (local / name).is_file():
                return str(local / name)
        if is_agy(engine):
            t3_base = Path.home() / ".t3/tools/antigravity-acp/win32-x64"
            active = t3_base / "active.json"
            if active.is_file():
                with contextlib.suppress(OSError, ValueError, TypeError):
                    rid = json.loads(active.read_text(encoding="utf-8")).get("releaseId")
                    if (
                        isinstance(rid, str)
                        and rid
                        and len(rid) <= 128
                        and all(c in "0123456789abcdefABCDEF-_" for c in rid)
                    ):
                        candidate = t3_base / "versions" / rid / "agy.exe"
                        if candidate.is_file():
                            return str(candidate)
            t3_builds = [p for p in (t3_base / "versions").glob("*/agy.exe") if p.is_file()]
            if t3_builds:
                return str(max(t3_builds, key=lambda p: p.stat().st_mtime))
    raise Problem(
        "未找到 Codex CLI。"
        if engine == "astra"
        else "未找到 Antigravity CLI，请运行 scripts/install_neon.ps1。",
        503,
    )


def _job(pid):
    """Closing a Windows job also stops any children of a CLI launcher."""
    if os.name != "nt":
        return None
    import win32api
    import win32con
    import win32job

    job = win32job.CreateJobObject(None, "Tongxi-" + uuid.uuid4().hex)
    try:
        kind = win32job.JobObjectExtendedLimitInformation
        info = win32job.QueryInformationJobObject(job, kind)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, kind, info)
        process = win32api.OpenProcess(
            win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid
        )
        try:
            win32job.AssignProcessToJobObject(job, process)
        finally:
            process.Close()
        return job
    except BaseException:
        job.Close()
        raise


@contextlib.asynccontextmanager
async def _process(args, cwd):
    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env=_child_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        limit=2**21,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    job = None
    try:
        if os.name == "nt":
            import pywintypes

            try:
                job = _job(process.pid)
            except pywintypes.error as exc:
                # Some hosts already run every child in a non-nestable job.
                if exc.winerror not in (5, 87):
                    raise
        yield process
    finally:
        if job is not None:
            job.Close()
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                process.kill()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.communicate(), 3)


async def _run(args, cwd, stdin=b""):
    async with _process(args, cwd) as p:
        out, _ = await p.communicate(stdin)
        if p.returncode:
            raise ValueError("CLI failed")
        return out.decode("utf-8-sig")


async def _codex_rpc(binary, cwd, *, models=False):
    async with _process([binary, "app-server", "--stdio", *CODEX_OPTS], cwd) as p:

        async def rpc(method, number=None, params=None):
            msg = {"method": method}
            if number is not None:
                msg["id"] = number
            if params is not None:
                msg["params"] = params
            p.stdin.write(json.dumps(msg).encode() + b"\n")
            await p.stdin.drain()
            if number is None:
                return
            while line := await p.stdout.readline():
                data = json.loads(line)
                if data.get("id") == number:
                    return data["result"]
            raise ValueError("No response")

        await rpc(
            "initialize",
            1,
            {"clientInfo": {"name": "manosaba", "title": "Tongxi", "version": __version__}},
        )
        await rpc("initialized")
        account = await rpc("account/read", 2, {"refreshToken": False})
        if models:
            if (account.get("account") or {}).get("type") != "chatgpt":
                raise Problem("请先用 ChatGPT 订阅登录 Codex。", 403)
            result = []
            cursor = None
            for n in range(3, 13):
                page = await rpc(
                    "model/list", n, {"limit": 100, "includeHidden": False, "cursor": cursor}
                )
                result.extend(page["data"])
                cursor = page.get("nextCursor")
                if not cursor:
                    return result
            raise ValueError("Too many model pages")
        return codex_quota(account, await rpc("account/rateLimits/read", 3, {}))


async def _codex_usage(binary, cwd):
    return await _codex_rpc(binary, cwd)


async def check_quota(engine: Engine) -> Quota:
    binary = executable(engine)
    try:
        async with asyncio.timeout(28):
            with tempfile.TemporaryDirectory(
                prefix="tongxi-check-", ignore_cleanup_errors=True
            ) as tmp:
                if is_agy(engine):
                    result = neon_quota(
                        json.loads(await _run([binary, "usage", "--json"], tmp)),
                        quota_bucket(engine),
                    )
                else:
                    result = await _codex_usage(binary, tmp)
                if result.reset <= time.time():
                    raise ValueError("Stale quota")
                return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        msg = (
            "请检查 Antigravity CLI 的订阅登录及网络。"
            if is_agy(engine)
            else "请检查 Codex 订阅登录及网络。"
        )
        raise Problem("未能确认额度，已停止本次请求。" + msg, 503) from exc


def _count(n):
    return n if type(n) is int and n >= 0 else 0
