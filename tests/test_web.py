import asyncio
import io
import socket
import sys
import threading
import time
from dataclasses import replace

import httpx
import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from PIL import Image

from manosaba_mcp.auth import make_ticket
from manosaba_mcp.models import Observation
from manosaba_mcp.web import create_app

GUESS = {
    "case_id": 1,
    "suspect": "甲",
    "method": "模拟手法",
    "motive": "模拟动机",
    "confidence": 65,
}
LINE = {"visible": True, "text": "昨天没人经过北站。", "speaker": "守卫", "case_id": 1}


@pytest.fixture
async def clients(cfg):
    app = create_app(cfg)
    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(base_url=cfg.url, transport=transport) as ui,
        httpx.AsyncClient(
            base_url=cfg.url, transport=transport, headers={"Authorization": "Bearer " + cfg.token}
        ) as api,
    ):
        yield app, ui, api


async def login(ui, cfg):
    key = make_ticket(cfg.home)
    h = {"Authorization": "Bearer " + key}
    r = await ui.post("/ui/session", headers=h)
    assert r.status_code == 200 and "HttpOnly" in r.headers["set-cookie"]
    assert (await ui.post("/ui/session", headers=h)).status_code == 401


async def test_interface_boundary(cfg, clients):
    _app, ui, api = clients
    body = {"case_id": 1, "message_id": 1, "target": "astra"}
    assert (await api.post("/ui/companion/resend", json=body)).status_code == 401
    for path in ["/ui/state", "/v1/sync", "/v1/status", "/mcp", "/ui/export"]:
        assert (await ui.get(path)).status_code == 401
    assert (await api.get("/ui/state")).status_code == 401
    assert (await api.post("/ui/reveal", json={})).status_code == 401
    assert (await api.post("/ui/guess", json=GUESS)).status_code == 401
    assert (await api.post("/ui/watch?enabled=true")).status_code == 401
    assert (await api.get("/v1/screen")).status_code == 409
    assert (
        await api.get("/v1/status", headers={"Origin": "https://random.invalid"})
    ).status_code == 403
    assert (await api.get("/v1/status", headers={"Host": "random.invalid"})).status_code == 400
    assert (await api.post("/v1/notes", content=b"x" * 140000)).status_code == 413
    assert (await api.post("/v1/ask", json={"question": "谁？"})).status_code == 403
    assert (await ui.get("/health")).json()["demo"] is False
    spec = (await ui.get("/openapi.json")).json()
    assert "/v1/stream" in spec["paths"]
    assert not any(p.startswith("/ui") for p in spec["paths"])
    await login(ui, cfg)
    assert (await ui.get("/mcp")).status_code == 401
    assert (await ui.post("/v1/guess", json=GUESS)).status_code == 403
    assert (await ui.get("/ui/state")).json()["case_id"] == 1


async def test_rest_end_to_end(cfg, clients):
    _app, ui, api = clients
    await login(ui, cfg)
    assert (await api.post("/v1/observations", json={**LINE, "visible": False})).status_code == 422
    assert (await api.post("/v1/observations", json={**LINE, "future": True})).status_code == 422
    assert (await api.post("/v1/observations", json=LINE)).json()["source"] == "bridge"
    assert (
        await api.post("/v1/notes", json={"kind": "question", "refs": [1], "text": "核对北站"})
    ).json()["source"] == "partner"
    assert (await ui.post("/v1/notes", json={"kind": "clue", "text": "灯灭"})).json()[
        "source"
    ] == "player"
    assert (await api.get("/v1/sync?after=1:2")).json()["cursor"] == "1:3"
    assert (await api.get("/v1/find", params={"speaker": "守卫"})).json()["events"][0][
        "text"
    ] == LINE["text"]
    ctx = (await api.post("/v1/context", json={"question": "北站"})).json()
    assert ctx["ids"] == [1, 2, 3] and LINE["text"] in ctx["text"]
    assert (await ui.post("/ui/guess", json=GUESS)).status_code == 200
    assert (await api.post("/v1/guess", json={**GUESS, "suspect": "乙"})).status_code == 200
    assert "模拟手法" not in (await ui.get("/ui/export")).text
    assert "模拟手法" not in (await ui.get("/ui/state")).text
    assert "模拟手法" not in (await api.get("/v1/seals")).text
    assert (
        await ui.post("/ui/reveal", json={"confirmed": False, "truth": "test"})
    ).status_code == 422
    assert (
        await ui.post("/ui/reveal", json={"confirmed": True, "truth": "甲开门了"})
    ).status_code == 200
    assert "模拟手法" in (await api.get("/v1/sync")).text
    assert (await ui.post("/ui/cases", json={"title": "不看前案"})).json()["id"] == 2
    assert (await api.get("/v1/sync?after=1:3")).status_code == 409
    assert "模拟手法" not in (await api.get("/v1/sync")).text
    assert (await api.post("/v1/observations", json=LINE)).status_code == 409


async def test_preview_and_layout(cfg, clients, monkeypatch):
    import manosaba_mcp.watcher as w

    _app, ui, api = clients
    await login(ui, cfg)
    assert (await ui.post("/ui/layout", json={"body": [0, 0, 2, 1]})).status_code == 422
    assert (await ui.post("/ui/layout", json={"name": None})).status_code == 200
    monkeypatch.setattr(w, "status", lambda _: {"state": "live"})
    monkeypatch.setattr(w.capture, "snapshot", lambda: Image.new("RGB", (2560, 1440), "white"))
    for area, width in [("scene", 1024), ("detail", 1920), ("dialogue", 1120)]:
        r = await api.get("/v1/screen", params={"area": area})
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
        assert Image.open(io.BytesIO(r.content)).size[0] == width
    assert (await api.get("/v1/screen?area=desktop")).status_code == 422

    # POST /ui/layout/test is player-session-only, excluded from OpenAPI, and validates Layout.
    assert (await api.post("/ui/layout/test", json={})).status_code == 401
    assert (await ui.post("/ui/layout/test", json={"body": [0, 0, 2, 1]})).status_code == 422
    monkeypatch.setattr(
        _app.state.watcher,
        "test_layout",
        lambda lay: {"speaker": "夏川晴奈", "text": "钟声响了。", "confidence": 0.98},
    )
    tested = await ui.post("/ui/layout/test", json={"name": [0.13, 0.635, 0.48, 0.79]})
    assert tested.status_code == 200
    assert tested.json() == {"speaker": "夏川晴奈", "text": "钟声响了。", "confidence": 0.98}
    assert "/ui/layout/test" not in (await ui.get("/openapi.json")).json()["paths"]


@pytest.fixture
def live(cfg):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = replace(cfg, port=port)
    app = create_app(config)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="error",
            access_log=False,
            timeout_graceful_shutdown=2,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    end = time.monotonic() + 10
    while not server.started and time.monotonic() < end and thread.is_alive():
        time.sleep(0.02)
    assert server.started
    try:
        yield config, app
    finally:
        server.should_exit = True
        thread.join(5)
        assert not thread.is_alive()


async def test_streamable_http_mcp_protocol(live):
    cfg, app = live
    app.state.ledger.observe(Observation(**LINE))
    async with (
        httpx.AsyncClient(
            headers={"Authorization": "Bearer " + cfg.token}, trust_env=False
        ) as http,
        streamable_http_client(cfg.url + "/mcp", http_client=http) as (r, w, _),
        ClientSession(r, w) as client,
    ):
        await client.initialize()
        assert len((await client.list_tools()).tools) == 5
        assert (await client.list_prompts()).prompts[0].name == "blind_play"
        resp = await client.call_tool("sync", {})
        assert not resp.isError and len(resp.content) == 1 and resp.structuredContent is None
        assert LINE["text"] in resp.content[0].text
        resp = await client.call_tool(
            "note", {"case_id": 1, "kind": "clue", "text": "查证", "refs": [1]}
        )
        assert not resp.isError
        lookup = await client.call_tool("find", {"q": "查证"})
        assert "#2" in lookup.content[0].text
        assert not (await client.call_tool("seal", GUESS)).isError
        assert (await client.call_tool("seal", GUESS)).isError
        assert (await client.call_tool("look", {})).isError


async def test_real_sse_reconnect(live):
    cfg, app = live
    db = app.state.ledger
    db.observe(Observation(**LINE))
    db.observe(Observation(**LINE))
    auth = {"Authorization": "Bearer " + cfg.token, "Last-Event-ID": "1:1"}
    async with (
        httpx.AsyncClient(base_url=cfg.url, headers=auth, trust_env=False, timeout=3) as http,
        http.stream("GET", "/v1/stream?after=0") as response,
    ):
        assert response.status_code == 200
        messages = response.aiter_lines()
        async for text in messages:
            if text.startswith("id:"):
                assert text == "id: 1:2"
                break
        db.observe(Observation(**LINE))
        async for text in messages:
            if text.startswith("id:"):
                assert text == "id: 1:3"
                break
        from manosaba_mcp.models import NewCase

        db.switch(NewCase(title="新案"))
        async for text in messages:
            if text == "event: reset":
                return
        pytest.fail("stream never sent a reset")


async def test_real_stdio_shared_database(db, tmp_path):
    db.observe(Observation(**LINE))
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "manosaba_mcp", "stdio"],
        cwd=str(tmp_path),
        env={"MANOSABA_HOME": str(tmp_path)},
    )
    async with asyncio.timeout(22):
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            assert {t.name for t in (await client.list_tools()).tools} == {
                "sync",
                "find",
                "note",
                "look",
                "seal",
            }
            result = await client.call_tool("sync", {"after": "0"})
            assert LINE["text"] in result.content[0].text
            assert "魔裁陪玩.cmd" in result.content[0].text
            await client.call_tool(
                "note", {"case_id": 1, "kind": "clue", "text": "路上无人", "refs": [1]}
            )
            assert db.sync("1:1")["events"][0]["text"] == "路上无人"


async def test_companion_is_player_only_and_only_publishes_automatic_comments(clients, cfg):
    from manosaba_mcp.subscriptions import Quota, Result

    class Offline:
        async def check_quota(self, engine):
            return Quota(90, int(time.time()) + 8000)

        async def generate(self, engine, text):
            assert "玩家的话" in text
            return Result("只给你看的回复。", [1], 35)

    app, ui, api = clients
    seat = app.state.companion
    seat.provider = Offline()
    start = {
        "case_id": 1,
        "confirm": True,
        "prefs": {
            "primary": "helium",
            "advisor": "neon",
            "helium_effort": "low",
            "neon_effort": "high",
            "position": "panel",
        },
    }
    base = "/ui/companion/"
    assert (await ui.get("/v1/comments")).status_code == 401
    for path in ("start", "check/astra", "check/helium", "stop", "message"):
        assert (await api.post(base + path, json=start)).status_code == 401
    await login(ui, cfg)
    assert (await ui.post(base + "start", json={**start, "confirm": False})).status_code == 422
    assert (
        await ui.post(
            base + "start",
            json={**start, "prefs": {**start["prefs"], "helium_effort": "max"}},
        )
    ).status_code == 422
    assert (await ui.post(base + "check/fake")).status_code == 422
    assert (await ui.post(base + "check/astra")).json()["weekly"] == 90
    assert (await ui.post(base + "check/helium")).json()["weekly"] == 90
    assert (await ui.post("/v1/observations", json=LINE)).json()["source"] == "player"
    assert (await ui.post(base + "start", json=start)).json()["active"]
    try:
        state = (await ui.get("/ui/state")).json()
        assert state["companion"]["prefs"]["primary"] == "helium"
        assert state["companion"]["prefs"]["helium_effort"] == "low"
        seat.db.append(1, "partner", "clue", "这条说法得核实。", [1], "helium", 900)
        assert (
            await ui.get("/ui/state", params={"revision": state["revision"]})
        ).status_code == 200
        msg = {"text": "不要公开我的问题。", "case_id": 1}
        assert (await ui.post(base + "message", json=msg)).json()["queued"]
        async with asyncio.timeout(3):
            while len(seat.db.chat(1)) < 3:
                await asyncio.sleep(0.025)
        public = (await api.get("/v1/comments?case_id=1")).json()
        assert len(public) == 1 and public[0]["refs"] == [1]
        assert (await api.get("/v1/comments")).json() == public
        assert (await ui.get("/v1/comments?limit=1")).json() == public
        assert public[0]["text"] == "这条说法得核实。"
        for path in ("/v1/sync", "/v1/comments", "/v1/find", "/v1/status"):
            response = (await api.get(path)).text
            assert "只给你" not in response and "不要公开" not in response
        assert (await ui.post("/ui/watch?enabled=false")).is_success and not seat.active
        assert (await ui.post(base + "start", json=start)).is_success
        assert (await ui.post("/ui/cases", json={"title": "书房"})).json()["id"] == 2
        assert not seat.active
        assert (await api.get("/v1/comments")).json() == []
        assert (await api.get("/v1/comments?case_id=1")).status_code == 409
        assert (await ui.post(base + "start", json=start)).status_code == 409
    finally:
        await seat.stop()


async def test_reveal_stops_companion(cfg, clients):
    from manosaba_mcp.subscriptions import Quota

    app, ui, api = clients
    await login(ui, cfg)
    seat = app.state.companion

    class NoGeneration:
        async def check_quota(self, engine):
            return Quota(70, int(time.time()) + 86400)

    seat.provider = NoGeneration()
    try:
        start = {"case_id": 1, "confirm": True, "prefs": {}}
        assert (await ui.post("/ui/companion/start", json=start)).is_success
        assert (await ui.post("/ui/guess", json=GUESS)).is_success
        assert (await api.post("/v1/guess", json=GUESS)).is_success
        assert (
            await ui.post("/ui/reveal", json={"confirmed": True, "truth": "迟到的信件。"})
        ).is_success
        assert not seat.active and not seat.db.usage()["main"]
        assert (await ui.post("/ui/companion/start", json=start)).status_code == 409
    finally:
        await seat.stop()


async def test_routing_preferences_api_contract_and_privacy(clients, cfg):
    from manosaba_mcp.subscriptions import Quota, Result

    class OfflineRouter:
        def __init__(self):
            self.calls = []

        async def check_quota(self, engine):
            return Quota(85, int(time.time()) + 8000, 90, int(time.time()) + 3600)

        async def generate(self, engine, text):
            self.calls.append((engine, text))
            return Result("这条证词和前面有出入。", [1], 90, 20)

    app, ui, api = clients
    seat = app.state.companion
    router = OfflineRouter()
    seat.provider = router
    await login(ui, cfg)
    base = "/ui/companion/"

    # Strict validation rejects invalid routing fields with 422.
    bad_payloads = [
        {"advisor_mode": "auto"},
        {"route_sensitivity": "high"},
        {"route_questions": "yes"},
        {"overlay_style": "glass"},
        {"typewriter": 1},
        {"reply_hotkey": "Enter"},
        {"reply_hotkey": "Alt+F4"},
        {"per_hour": 241},
        {"deep_per_hour": 81},
        {"late_to_panel": 1},
    ]
    for bad in bad_payloads:
        r = await ui.post(base + "start", json={"case_id": 1, "confirm": True, "prefs": bad})
        assert r.status_code == 422

    assert (await ui.post("/v1/observations", json=LINE)).json()["source"] == "player"
    start = {
        "case_id": 1,
        "confirm": True,
        "prefs": {
            "primary": "helium",
            "advisor": "astra",
            "advisor_mode": "route",
            "route_sensitivity": "active",
            "route_questions": True,
            "helium_effort": "low",
            "neon_effort": "high",
            "pace": "chatty",
            "per_hour": 240,
            "deep_per_hour": 80,
            "position": "panel",
            "overlay_style": "card",
            "typewriter": False,
            "reply_hotkey": "alt+r",
        },
    }
    assert (await ui.post(base + "start", json=start)).json()["active"]
    try:
        state = (await ui.get("/ui/state")).json()["companion"]
        assert state["prefs"]["advisor_mode"] == "route"
        assert state["prefs"]["route_sensitivity"] == "active"
        assert state["prefs"]["route_questions"] is True
        assert state["prefs"]["pace"] == "chatty"
        assert state["prefs"]["per_hour"] == 240
        assert state["prefs"]["deep_per_hour"] == 80
        assert state["prefs"]["overlay_style"] == "card"
        assert state["prefs"]["typewriter"] is False
        assert state["prefs"]["reply_hotkey"] == "Alt+R"
        assert state["deep_ready"] is True
        assert state["deep_state"] == "ready"
        assert state["deep_notice"] == ""
        assert state["deep_count"] == 0
        assert state["deep_avg_ms"] is None

        # Public automatic comments expose persisted `deep` boolean cleanly in /v1/comments.
        seat.db.append(1, "partner", "moment", "普通日常吐槽。", [1], "helium", 1200, deep=False)
        seat.db.append(1, "partner", "clue", "公开深度疑点。", [1], "astra", 1800, deep=True)
        # Private player question routed to deep partner stays hidden from all /v1/* endpoints.
        assert (
            await ui.post(base + "message", json={"case_id": 1, "text": "私密追问别公开"})
        ).json()["queued"]
        async with asyncio.timeout(3):
            while len(seat.db.chat(1)) < 4:
                await asyncio.sleep(0.025)
        assert router.calls[-1][0] == "astra"
        assert seat.db.chat(1)[-1]["mode"] == "answer"
        assert seat.db.chat(1)[-1]["provider"] == "astra"
        assert seat.db.chat(1)[-1]["deep"] is True
        public = (await api.get("/v1/comments?case_id=1")).json()
        assert len(public) == 2
        assert [(p["provider"], p["deep"], p["text"]) for p in public] == [
            ("helium", False, "普通日常吐槽。"),
            ("astra", True, "公开深度疑点。"),
        ]
        for path in ("/v1/sync", "/v1/comments", "/v1/find", "/v1/status"):
            body = (await api.get(path)).text
            assert "私密追问" not in body and "和前面有出入" not in body
    finally:
        await seat.stop()


async def test_layout_test_blocked_in_demo_mode(cfg):
    app = create_app(cfg, demo=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(base_url=cfg.url, transport=transport) as ui:
        assert (await ui.post("/ui/session")).status_code == 200
        resp = await ui.post("/ui/layout/test", json={})
        assert resp.status_code == 409 and "练习模式" in resp.json()["detail"]
