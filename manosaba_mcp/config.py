from __future__ import annotations

import os
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.fernet import Fernet

DEFAULT_PORT = 31040


def windows_user_home() -> str | None:
    """Some MCP hosts filter child environments or predate a Windows profile change."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, kind = winreg.QueryValueEx(key, "MANOSABA_HOME")
    except FileNotFoundError:
        return None
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
        raise RuntimeError("请检查用户环境变量 MANOSABA_HOME 的类型。")
    return os.path.expandvars(value) if kind == winreg.REG_EXPAND_SZ else value


def data_path() -> Path:
    custom = os.environ.get("MANOSABA_HOME")
    if not custom and sys.platform == "win32":
        custom = windows_user_home()
    if custom:
        return Path(custom).expanduser().resolve()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ManosabaMCP"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "manosaba-mcp"


def get_secret(path: Path, *, encryption=False) -> str:
    """Create once, never overwrite another process's new secret."""
    path.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
    try:
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600),
            "wb",
        ) as fp:
            value = Fernet.generate_key() if encryption else secrets.token_urlsafe(32).encode()
            fp.write(value)
    except FileExistsError:
        pass
    for _ in range(20):
        token = path.read_text(encoding="ascii").strip()
        if len(token) >= 32:
            return token
        time.sleep(0.025)
    raise RuntimeError(f"请检查本地密钥文件 {path.name}，内容不完整。")


@dataclass(frozen=True)
class Settings:
    home: Path = field(default_factory=data_path)
    port: int = DEFAULT_PORT
    service: str | None = field(default_factory=lambda: os.getenv("MANOSABA_SERVICE") or None)
    registry: Path = field(
        default_factory=lambda: Path(
            os.getenv("MANOSABA_REGISTRY", str(Path.home() / ".config/ai/api-registry.json"))
        )
    )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def token(self) -> str:
        value = os.getenv("MANOSABA_API_TOKEN")
        if value is not None:
            if len(value) < 24 or not value.isascii() or not value.isprintable() or " " in value:
                raise RuntimeError("MANOSABA_API_TOKEN 至少需要 24 个无空格的可打印 ASCII 字符。")
            return value
        return get_secret(self.home / "api.key")

    @property
    def db(self) -> Path:
        return self.home / "cases.sqlite3"
