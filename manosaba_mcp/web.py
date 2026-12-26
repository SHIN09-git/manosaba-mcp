"""One loopback server with a separate player session, REST/SSE, and Streamable HTTP."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, capture, responses
from .auth import Guard, consume_ticket
from .companion import Companion
from .companion_store import Chat, Resend, Start
from .config import Settings
from .context import line, packet, sync_wait
from .mcp_server import build_server
from .models import Ask, Correction, Guess, Layout, NewCase, Note, Observation, Reveal
from .provider import ask
from .store import Ledger, Problem, as_event
from .watcher import Watcher, image_bytes, status

STATIC = Path(__file__).parent / "static"


def create_app(settings: Settings, *, watch=False, demo=False, on_ready=None):
    ledger = Ledger(settings.db)
    companion = Companion(ledger, demo=demo, settings=settings)
    watcher = Watcher(ledger, on_record=companion.notify)
    server = build_server(ledger)
    mcp_app = server.streamable_http_app()
    cookie = f"tongxi_{settings.port}"
    session = secrets.token_urlsafe(32)
    asking = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(_):
        async with server.session_manager.run():
            if watch and not demo:
                watcher.enable()
            if on_ready:
                asyncio.get_running_loop().call_later(0.8, on_ready)
            try:
                yield
            finally:
                await companion.stop()
                await companion.catalog.close()
                await asyncio.to_thread(watcher.disable)

    app = FastAPI(
        title="同席 · 魔裁陪玩 API",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
        description="只处理本机当前案件。API 令牌不能代替玩家封存、揭晓或切换案件。",
    )
    app.state.ledger = ledger
    app.state.watcher = watcher
    app.state.companion = companion
    app.add_middleware(Guard, settings=settings, cookie=cookie, session=session)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.exception_handler(Problem)
    async def problem(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation(_, exc):
        err = exc.errors()[0]
        loc = ".".join(map(str, err["loc"][1:]))[:60]
        return JSONResponse(
            {"detail": f"请检查字段 {loc or '请求体'}（{err['type']}）。"}, status_code=422
        )

    @app.get("/", include_in_schema=False)
    def root():
        return FileResponse(STATIC / "index.html")

    @app.get("/health", summary="检查本机服务", response_model=responses.Health)
    def health():
        return {"name": "manosaba-mcp", "version": __version__, "demo": demo}

    @app.post("/ui/session", include_in_schema=False)
    def login(request: Request):
        ticket = request.headers.get("authorization", "").removeprefix("Bearer ")
        if not demo and not consume_ticket(settings.home, ticket):
            raise Problem("打开链接已失效。请重新双击启动脚本。", 401)
        response = JSONResponse({"ok": True})
        response.set_cookie(cookie, session, httponly=True, samesite="strict", path="/")
        return response

    @app.get("/v1/status", summary="当前案号、同步状态和模型开关", response_model=responses.Status)
    def service_status():
        case = ledger.current()
        return {
            "case_id": case["id"],
            "title": case["title"],
            "count": case["counter"],
            "capture": status(ledger),
            "service": None if demo else settings.service,
            "demo": demo,
            "version": __version__,
        }

    @app.get(
        "/v1/sync",
        summary="增量同步，首次省略 after 取近况，传 0 从头读",
        response_model=responses.SyncPage,
    )
    async def sync(
        after: str | None = None,
        limit: int = Query(12, ge=1, le=100),
        wait: int = Query(0, ge=0, le=30),
    ):
        return await sync_wait(ledger, after, limit, wait)

    @app.get(
        "/v1/find",
        summary="按说话人、关键词、笔记类型或记录号查原文",
        response_model=responses.SearchPage,
    )
    def find(
        q: str = Query("", max_length=200),
        speaker: str = Query("", max_length=48),
        kind: str = Query("", max_length=32),
        at: int | None = Query(None, ge=1, le=2147483647),
        before: int | None = Query(None, ge=1, le=2147483647),
        limit: int = Query(15, ge=1, le=100),
        case_id: int | None = Query(None, ge=1, le=2147483647),
    ):
        return ledger.find(q, speaker, kind, at, before, limit, case_id=case_id)

    @app.get(
        "/v1/stream",
        summary="SSE 订阅新增记录，支持 Last-Event-ID 断线续传",
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
    )
    async def stream(request: Request, after: str | None = None):
        cursor = request.headers.get("last-event-id") or after or ledger.sync()["cursor"]
        ledger.sync(cursor, 1)

        async def feed():
            nonlocal cursor
            ticks = 0
            yield ": connected\n\n"
            while not await request.is_disconnected():
                try:
                    page = await asyncio.to_thread(ledger.sync, cursor, 50)
                except Problem:
                    yield "event: reset\ndata: {}\n\n"
                    return
                for ev in page["events"]:
                    cursor = f"{ev['case_id']}:{ev['seq']}"
                    raw = json.dumps(ev, ensure_ascii=False, separators=(",", ":"))
                    yield f"id: {cursor}\nevent: record\ndata: {raw}\n\n"
                if page["has_more"]:
                    continue
                ticks += 1
                if ticks % 30 == 0:
                    yield ": ping\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(
            feed(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
        )

    @app.post(
        "/v1/observations",
        response_model=responses.Record,
        summary="接收已显示的画面文字。visible 必须为 true，建议传 case_id 与 event_key",
    )
    def ingest(data: Observation, request: Request):
        event = ledger.observe(data, "player" if request.state.player else "bridge")
        companion.notify(event["case_id"], event["seq"])
        return event

    @app.post(
        "/v1/notes",
        summary="保存或修订自己的笔记，refs 引用当前案件记录号",
        response_model=responses.Record,
    )
    def add_note(data: Note, request: Request):
        return ledger.note(data, "player" if request.state.player else "partner")

    @app.get(
        "/v1/seals",
        summary="揭晓前只返回双方是否已交卷",
        response_model=responses.Seals,
        response_model_exclude_none=True,
    )
    def seals():
        return ledger.seals()

    @app.post(
        "/v1/guess", summary="提交搭档的猜测，成功后不可修改", response_model=responses.Receipt
    )
    def guess(data: Guess, request: Request):
        if request.state.player:
            raise Problem("玩家请在密封推理页提交。", 403)
        return ledger.seal(data, "partner")

    @app.get(
        "/v1/screen",
        summary="按需查看当前游戏窗口，暂停时不可用",
        responses={
            200: {"content": {"image/jpeg": {"schema": {"type": "string", "format": "binary"}}}}
        },
        response_class=Response,
    )
    def screen(area: Literal["dialogue", "scene", "detail"] = "dialogue"):
        if demo:
            raise Problem("练习模式不访问游戏窗口。")
        return Response(image_bytes(ledger, area), media_type="image/jpeg")

    @app.post(
        "/v1/context",
        summary="只在本机挑选相关的记录原文，不调用模型",
        response_model=responses.Context,
    )
    def get_context(data: Ask):
        return packet(ledger, data.question, full=data.full, case_id=data.case_id)

    @app.post(
        "/v1/ask",
        summary="向已启用的模型提问，可能消耗额度。默认关闭",
        response_model=responses.Answer,
    )
    async def ask_model(data: Ask):
        if demo:
            raise Problem("练习模式禁用模型接口。", 403)
        if asking.locked():
            raise Problem("已经有一个问题在处理中。", 429)
        async with asking:
            return await ask(settings, ledger, data)

    @app.get(
        "/v1/comments",
        summary="查看本案主动短评，不含玩家私聊与助手答复",
        response_model=list[responses.Comment],
    )
    def comments(limit: int = Query(20, ge=1, le=100), case_id: int | None = Query(None, ge=1)):
        return companion.db.chat(case_id, limit, public=True)

    @app.get("/ui/companion/models", include_in_schema=False)
    async def companion_models():
        return companion.catalog.snapshot()

    @app.post("/ui/companion/models/refresh", include_in_schema=False)
    async def refresh_models():
        return await companion.catalog.refresh()

    @app.post("/ui/companion/models/api/{service_id}", include_in_schema=False)
    async def api_models(service_id: str):
        return await companion.catalog.refresh(service_id)

    @app.post("/ui/companion/start", include_in_schema=False)
    async def start_companion(data: Start):
        return await companion.enable(data)

    @app.post("/ui/companion/stop", include_in_schema=False)
    async def stop_companion():
        return await companion.stop()

    @app.post("/ui/companion/check/{engine}", include_in_schema=False)
    async def check_companion(engine: Literal["astra", "neon", "helium", "agy-third"]):
        return await companion.check(engine)

    @app.post("/ui/companion/message", include_in_schema=False)
    async def talk(data: Chat):
        return companion.ask(data)

    @app.post("/ui/companion/resend", include_in_schema=False)
    async def resend(data: Resend):
        return companion.resend(data)

    @app.get("/ui/state", include_in_schema=False)
    async def desk(revision: str = ""):
        meta = service_status()
        seals_data = ledger.seals()
        live = companion.view(meta["case_id"])
        rev = hashlib.sha256(
            json.dumps([meta, seals_data["player"], seals_data["partner"], live]).encode()
        ).hexdigest()[:16]
        if revision == rev:
            return Response(status_code=204)
        snap = ledger.sync(None, 36)
        cid = snap["case_id"]
        notes = ledger.find(kind="notes", limit=50, case_id=cid)["events"]
        with ledger.active(cid) as (db, _):
            rows = db.execute(
                """SELECT speaker, COUNT(*) AS count, MAX(seq) AS recent
            FROM events WHERE case_id=? AND speaker<>'' AND superseded_by IS NULL
            AND kind IN ('line','testimony') GROUP BY speaker ORDER BY recent DESC""",
                (cid,),
            )
            people = [dict(row) for row in rows]
            for person in people:
                person["latest"] = db.execute(
                    "SELECT text FROM events WHERE case_id=? AND seq=?", (cid, person["recent"])
                ).fetchone()[0]
            note_count = db.execute(
                """SELECT count(*) FROM events WHERE case_id=?
                AND source IN ('partner','player') AND superseded_by IS NULL
                AND kind IN ('clue','question','conflict','hypothesis','alibi','relation')""",
                (cid,),
            ).fetchone()[0]
            observation_count = db.execute(
                """SELECT count(*) FROM events WHERE case_id=?
                 AND superseded_by IS NULL AND kind IN ('line','testimony','evidence','scene','choice')""",
                (cid,),
            ).fetchone()[0]
        if cid != meta["case_id"] or cid != ledger.current()["id"]:
            raise Problem("正在切换案件，请刷新。")
        return {
            **meta,
            "companion": live,
            "cases": ledger.cases(),
            "events": snap["events"],
            "notes": notes,
            "seals": seals_data,
            "layout": ledger.layout(),
            "cursor": snap["cursor"],
            "people": people,
            "note_count": note_count,
            "observation_count": observation_count,
            "revision": rev,
        }

    @app.get("/ui/connection", include_in_schema=False)
    def connection():
        return {
            "mcpServers": {
                "manosaba": {
                    "command": sys.executable,
                    "args": ["-m", "manosaba_mcp", "--home", str(settings.home), "stdio"],
                }
            },
            "credential": "MANOSABA_API_TOKEN"
            if os.getenv("MANOSABA_API_TOKEN")
            else str(settings.home / "api.key"),
        }

    @app.post("/ui/watch", include_in_schema=False)
    async def control(enabled: bool):
        if demo:
            raise Problem("练习模式不访问游戏窗口。")
        if enabled:
            watcher.enable()
        else:
            await companion.stop("同步与陪玩均已暂停。")
            await asyncio.to_thread(watcher.disable)
        return {"requested": enabled}

    @app.post("/ui/game", include_in_schema=False)
    def launch():
        if demo:
            raise Problem("练习模式不启动游戏。")
        try:
            if not capture.game_window():
                capture.launch_game()
            watcher.enable()
        except (RuntimeError, OSError):
            raise Problem("无法调用 Steam，请从游戏库启动魔裁。", 503) from None
        return {"requested": True}

    @app.post("/ui/layout", include_in_schema=False)
    def layout(data: Layout):
        ledger.set_layout(data)
        return data

    @app.post("/ui/layout/test", include_in_schema=False)
    async def test_layout(data: Layout):
        if demo:
            raise Problem("练习模式不访问游戏窗口。")
        return await asyncio.to_thread(watcher.test_layout, data)

    @app.post("/ui/cases", include_in_schema=False)
    async def new_case(data: NewCase):
        await companion.stop("新案已就绪，按需开启陪玩。")
        await asyncio.to_thread(watcher.disable)
        watcher.last_seq = None
        return ledger.switch(data)

    @app.post("/ui/cases/{cid}", include_in_schema=False)
    async def switch_case(cid: int):
        if cid <= 0 or cid > 2147483647:
            raise Problem("案号无效。", 422)
        await companion.stop("已切换案件，按需开启陪玩。")
        await asyncio.to_thread(watcher.disable)
        watcher.last_seq = None
        return ledger.switch(cid)

    @app.post("/ui/correct", include_in_schema=False)
    def correct(data: Correction):
        return ledger.correct(data)

    @app.post("/ui/guess", include_in_schema=False)
    def player_guess(data: Guess):
        return ledger.seal(data, "player")

    @app.post("/ui/reveal", include_in_schema=False)
    async def reveal(data: Reveal):
        result = ledger.reveal(data)
        await companion.stop("本案已揭晓，已暂停陪玩。")
        return result

    @app.get("/ui/export", include_in_schema=False)
    def export():
        with ledger.active() as (db, case):
            rows = db.execute("SELECT * FROM events WHERE case_id=? ORDER BY seq", (case["id"],))
            lines = [case["title"], ""] + [line(as_event(r)) for r in rows]
        return Response(
            "\ufeff" + "\r\n".join(lines),
            media_type="text/plain",
            headers={"Content-Disposition": f"attachment; filename=case-{case['id']}.txt"},
        )

    def openapi():
        if app.openapi_schema is None:
            spec = get_openapi(
                title=app.title, version=app.version, description=app.description, routes=app.routes
            )
            spec.setdefault("components", {})["securitySchemes"] = {
                "Bearer": {"type": "http", "scheme": "bearer"}
            }
            spec["security"] = [{"Bearer": []}]
            schemas = spec["components"].setdefault("schemas", {})
            schemas["Error"] = responses.Error.model_json_schema()
            for unused in ("HTTPValidationError", "ValidationError"):
                schemas.pop(unused, None)
            for path, methods in spec["paths"].items():
                if path.startswith("/v1/"):
                    for method in methods.values():
                        replies = method["responses"]
                        replies.pop("422", None)
                        replies["default"] = {
                            "description": "请求失败，具体原因见 detail。",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Error"}
                                }
                            },
                        }
            spec["paths"]["/health"]["get"]["security"] = []
            spec["servers"] = [{"url": settings.url}]
            app.openapi_schema = spec
        return app.openapi_schema

    app.openapi = openapi
    # Route directly at /mcp to avoid redirects on POST; FastAPI owns the lifespan.
    app.mount("/", mcp_app)
    return app
