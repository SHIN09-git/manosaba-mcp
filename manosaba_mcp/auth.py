"""Isolate the local player's private actions from API and MCP clients."""

from __future__ import annotations

import hashlib
import secrets
import time
from pathlib import Path

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import Settings

MAX_BODY = 128 * 1024


def ticket_path(home: Path, code: str):
    return home / "tickets" / (hashlib.sha256(code.encode()).hexdigest() + ".once")


def make_ticket(home: Path) -> str:
    folder = home / "tickets"
    folder.mkdir(exist_ok=True, parents=True, mode=0o700)
    for file in folder.glob("*.once"):
        try:
            if time.time() - file.stat().st_mtime > 120:
                file.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
    code = secrets.token_urlsafe(32)
    ticket_path(home, code).touch(0o600, exist_ok=False)
    return code


def consume_ticket(home: Path, code: str) -> bool:
    if len(code) != 43 or not code.isascii():
        return False
    file = ticket_path(home, code)
    try:
        age = time.time() - file.stat().st_mtime
        file.unlink()
    except FileNotFoundError:
        return False
    return 0 <= age < 120


class Guard:
    """Plain ASGI middleware to preserve streaming and cancellations on /mcp."""

    def __init__(self, app, *, settings: Settings, cookie: str, session: str):
        self.app = app
        self.cookie = cookie
        self.session = session
        self.auth = ("Bearer " + settings.token).encode("ascii")
        self.hosts = {f"{name}:{settings.port}" for name in ("127.0.0.1", "localhost")}
        self.origins = {"http://" + h for h in self.hosts}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        path = scope["path"]

        async def error(code, msg):
            return await JSONResponse({"detail": msg}, status_code=code)(scope, receive, send)

        if headers.get("host", "").lower() not in self.hosts:
            return await error(400, "仅允许本机访问。")
        if headers.get("origin") is not None and headers["origin"] not in self.origins:
            return await error(403, "拒绝跨站请求。")
        if headers.get("sec-fetch-site", "") == "cross-site" and path != "/":
            return await error(403, "拒绝跨站请求。")
        size = headers.get("content-length", "0")
        if not size.isdecimal() or len(size) > 10 or int(size) > MAX_BODY:
            return await error(413, "请求过大。")
        auth = headers.get("authorization", "").encode("latin-1")
        player = secrets.compare_digest(
            Request(scope).cookies.get(self.cookie, "").encode("utf-8"), self.session.encode()
        )
        trusted = secrets.compare_digest(auth, self.auth)
        if path.startswith("/ui/") and path != "/ui/session" and not player:
            return await error(401, "请双击启动脚本打开玩家面板。")
        if path.startswith("/v1") and not (player or trusted):
            return await error(401, "请提供本机 API 令牌。")
        if path.startswith("/mcp") and not trusted:
            return await error(401, "MCP 需要 Bearer 令牌。")
        # Reject oversized transfer-encoded bodies without requiring a Content-Length.
        if "transfer-encoding" in headers or (
            not int(size) and scope["method"] in ("POST", "PATCH", "PUT")
        ):
            buf = bytearray()
            while True:
                event = await receive()
                if event["type"] == "http.disconnect":
                    return
                buf.extend(event.get("body", b""))
                if len(buf) > MAX_BODY:
                    return await error(413, "请求过大。")
                if not event.get("more_body"):
                    break
            original = receive

            async def replay():
                nonlocal buf
                if buf is None:
                    return await original()
                data, buf = bytes(buf), None
                return {"type": "http.request", "body": data, "more_body": False}

            receive = replay
        scope.setdefault("state", {})["player"] = player and not trusted

        async def secured(message):
            if message["type"] == "http.response.start":
                message["headers"] = [
                    *message.get("headers", []),
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (
                        b"content-security-policy",
                        (
                            b"default-src 'self'; style-src 'self' 'unsafe-inline'; "
                            b"img-src 'self' blob: data:; object-src 'none'; base-uri 'none'; "
                            b"frame-ancestors 'none'; form-action 'self'"
                        ),
                    ),
                ]
            await send(message)

        await self.app(scope, receive, secured)
