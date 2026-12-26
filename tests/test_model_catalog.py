"""End-to-end catalog, model selection, quota isolation and API tests. No real credentials."""

import asyncio
import json
import time
from dataclasses import replace

import httpx
import pytest
from pydantic import ValidationError

from manosaba_mcp import catalog, live
from manosaba_mcp import subscriptions as sub
from manosaba_mcp.catalog import ModelCatalog, parse_agy, parse_codex
from manosaba_mcp.companion import Companion
from manosaba_mcp.companion_store import BudgetStop, Chat, CompanionStore, Preferences, Start
from manosaba_mcp.models import Guess, Observation
from manosaba_mcp.moments import Beat
from manosaba_mcp.provider import Service
from manosaba_mcp.store import Problem
from manosaba_mcp.web import create_app
from tests.test_companion import Captions, Fake, NoHotkey, until
from tests.test_live import Stream, astra_init, neon_answer, neon_init, use_cli
from tests.test_web import login

API = "api:unit:mock/model"
SOL = "codex:gpt-6.2-sol"
CLAUDE = "agy:claude-sonnet-5-5"


@pytest.fixture
def services(cfg, monkeypatch):
    settings = replace(cfg, registry=cfg.home / "local-services.json")
    entry = {
        "baseUrl": "https://fixture.test/v1",
        "path": "/chat/completions",
        "model": "mock/model",
        "protocol": "openai-chat-completions",
        "keyEnv": "TEST_TONGXI_A",
        "backupKeyEnv": "TEST_TONGXI_B",
        "chatModels": ["mock/model", "extra", "../wrong", "<tag>"],
    }
    entries = {
        "unit": entry,
        "two": {**entry, "model": "other"},
        "native": {
            **entry,
            "protocol": "google-generate-content",
            "apiKeyHeader": "x-goog-api-key",
            "path": "/models/{model}:generateContent",
            "model": "native-model",
            "modelsPath": "/models",
        },
        "voice": {**entry, "protocol": "speech"},
    }
    settings.registry.write_text(json.dumps({"apis": entries}))
    monkeypatch.setenv("TEST_TONGXI_A", "temporary-main")
    monkeypatch.setenv("TEST_TONGXI_B", "temporary-alt")
    return settings


def start(primary=API, *, confirm_api=True, **kw):
    return Start(
        case_id=1,
        prefs=Preferences(primary=primary, reply_hotkey="", **kw),
        confirm=True,
        confirm_api=confirm_api,
    )


def test_parsers_group_supported_tiers_and_exclude_hidden_models():
    assert parse_agy(
        "gemini-4-carbon-medium\tGemini Carbon (Medium)\n"
        "gemini-4-carbon-high\tGemini Carbon (High)\n"
        "gemini-4-carbon-high\tDuplicate\n"
        "gemini-4-neon-high\tGemini Neon (High)\n"
        "claude-sonnet-5-5-low Claude\n"
        "gemini-pro-orchestrator-neon Orchestrator\n"
        "gemini-pro-orchestrator-high Orchestrator\n"
        "foo --tool\n--bad-high\n"
    ) == {"agy:gemini-4-carbon": ["medium", "high"], "neon": ["high"], CLAUDE: ["low"]}
    row = {
        "model": "gpt-6.2-sol",
        "supportedReasoningEfforts": [
            {"reasoningEffort": t} for t in ("high", "unknown", "high", "low", "medium", "ultra")
        ],
    }
    assert parse_codex(
        [
            row,
            {"model": "missing"},
            {**row, "model": "gpt-6.3-astra"},
            {**row, "model": "hidden", "hidden": True},
            {**row, "model": "bad\nargs"},
        ]
    ) == {SOL: ["low", "medium", "high", "ultra"], "astra": ["low", "medium", "high", "ultra"]}
    assert sub.quota_bucket(CLAUDE) == "agy-third"
    assert sub.quota_bucket("agy:gemini-4-carbon") == "neon"
    assert sub.quota_bucket(SOL) == "astra"
    assert sub.short_name(CLAUDE) == "Claude Sonnet 5.5"


@pytest.mark.parametrize(
    "engine",
    ["new", "api:unknown", "api:x:evil\narg", "agy:--bad", "codex:bad name", "https://server.test"],
)
def test_model_id_validation(engine):
    with pytest.raises(ValidationError):
        Preferences(primary=engine)


async def test_catalog_cache_partial_failure_single_flight_and_validation(services, monkeypatch):
    calls = []

    async def refresh(source):
        calls.append(source)
        await asyncio.sleep(0.02)
        if source == "codex":
            return {SOL: ["medium", "high"]}
        return {CLAUDE: ["low", "high"]}

    monkeypatch.setattr(catalog, "list_cli", refresh)
    c = ModelCatalog(services)
    assert not c.snapshot()["cached"]
    a, b = await asyncio.gather(c.refresh(), c.refresh())
    assert a == b and sorted(calls) == ["agy", "codex"]
    assert ModelCatalog(services).snapshot() == a
    assert c.validate(start(SOL, efforts={SOL: "medium"}, advisor=CLAUDE)) == {}
    for choice in (start(SOL, efforts={SOL: "ultra"}), start("codex:gone"), start("neon")):
        with pytest.raises(Problem, match="模型或档位"):
            c.validate(choice)

    async def fail(source):
        if source == "codex":
            raise ValueError("private error")
        return {"neon": ["low", "high"]}

    monkeypatch.setattr(catalog, "list_cli", fail)
    partial = await c.refresh()
    assert c.cli == {"codex": {SOL: ["medium", "high"]}, "agy": {"neon": ["low", "high"]}}
    assert "沿用" in partial["notices"][0] and "private error" not in str(partial)
    c.path.write_text("not json")
    assert not ModelCatalog(services).snapshot()["cached"]


@pytest.mark.parametrize("tier", ["medium", "high", "xhigh", "ultra"])
async def test_switched_codex_model_and_tier_reach_both_handshake_and_turn(monkeypatch, tier):
    slug = "gpt-6.2-sol"
    proc = Stream(
        *astra_init(model=slug, reasoningEffort=tier),
        {"id": 4, "result": {"turn": {"id": "one"}}},
        {
            "method": "item/completed",
            "params": {"item": {"type": "agentMessage", "text": "#1 这句话有点绕。"}},
        },
        {"method": "turn/completed", "params": {"turn": {"id": "one", "status": "completed"}}},
    )
    opened = use_cli(monkeypatch, [proc])
    pool = live.Standby()
    try:
        await pool.wait_ready(SOL, effort=tier)
        assert pool.ready(SOL, effort=tier) and not pool.ready(SOL, effort="low")
        result = await pool.generate(SOL, "问一句", effort=tier, ready_only=True)
        assert result.refs == [1]
        args = opened[0][0]
        assert f'model="{slug}"' in args and f'model_reasoning_effort="{tier}"' in args
        handshake, turn = proc.received[-2]["params"], proc.received[-1]["params"]
        assert handshake["model"] == turn["model"] == slug
        assert handshake["allowProviderModelFallback"] is False and turn["effort"] == tier
        assert turn["serviceTierForTurn"] == "default"
    finally:
        await pool.close()


async def test_agy_third_party_uses_exact_model_and_separate_quota(monkeypatch):
    proc = Stream(neon_init(model="claude-sonnet-5-5-medium"), neon_answer())
    opened = use_cli(monkeypatch, [proc])
    pool = live.Standby()
    try:
        assert (await pool.generate(CLAUDE, "测试", effort="medium")).total == 1630
        assert "claude-sonnet-5-5-medium" in opened[0][0]
    finally:
        await pool.close()
    buckets = [
        {"id": name, "remaining_fraction": rem, "reset_time": 1800000000}
        for name, rem in [
            ("gemini-weekly", 0.92),
            ("gemini-5h", 0.71),
            ("3p-weekly", 0.44),
            ("3p-5h", 0.13),
        ]
    ]
    raw = {"command": {"data": {"groups": [{"buckets": buckets}]}}}
    assert sub.neon_quota(raw, "agy-third") == sub.Quota(44, 1800000000, 13, 1800000000)
    assert sub.neon_quota(raw) == sub.Quota(92, 1800000000, 71, 1800000000)
    buckets.pop()
    with pytest.raises(KeyError):
        sub.neon_quota(raw, "agy-third")


async def test_player_only_catalog_and_remote_listing(services, monkeypatch):
    app = create_app(services)
    catalog_obj = app.state.companion.catalog
    root = "/ui/companion/models"
    auth = {"Authorization": "Bearer " + services.token}
    async with httpx.AsyncClient(
        base_url=services.url, transport=httpx.ASGITransport(app=app)
    ) as ui:
        assert (await ui.get(root, headers=auth)).status_code == 401
        for suffix in ("/refresh", "/api/unit"):
            assert (await ui.post(root + suffix, headers=auth)).status_code == 401
        await login(ui, services)
        resp = await ui.get(root)
        assert resp.status_code == 200
        for word in (
            "TEST_TONGXI",
            "temporary-main",
            "fixture.test",
            "chat/completions",
            "voice",
            "../wrong",
            "<tag>",
        ):
            assert word not in resp.text
        assert (await ui.post(root + "/api/missing")).status_code == 422

        async def cli(source):
            return catalog.BUILTINS[source]

        monkeypatch.setattr(catalog, "list_cli", cli)

        async def block(*args, **kwargs):
            pytest.fail("Plain refresh contacted paid provider")

        monkeypatch.setattr(Service, "request", block)
        assert (await ui.post(root + "/refresh")).json()["notices"] == []
        assert (
            await ui.post("/ui/companion/start", json=start(confirm_api=False).model_dump())
        ).status_code == 422
        assert (
            await ui.post("/ui/companion/start", json=start("api:unit:random").model_dump())
        ).status_code == 422
        assert (
            await ui.post("/v1/ask", json={"question": "外部接口应该关闭吗？"})
        ).status_code == 403
        assert not app.state.companion.active
    await catalog_obj.close()


async def test_lookup_no_prompts_remote_models_pinned_and_no_redirect(services):
    c = ModelCatalog(services)
    calls = []

    def remote(request):
        assert request.method == "GET" and str(request.url) == "https://fixture.test/v1/models"
        assert not request.content
        calls.append(request.headers["Authorization"])
        if len(calls) == 1:
            return httpx.Response(401)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": m}
                    for m in (
                        "extra",
                        "new-chat",
                        "text-embedding-3",
                        "foo/../bar",
                        "never?t",
                        "<tag>",
                        "new-chat",
                    )
                ]
            },
        )

    snap = await c.refresh("unit", transport=httpx.MockTransport(remote))
    assert calls == ["Bearer temporary-main", "Bearer temporary-alt"]
    assert [m["label"] for s in snap["sources"] if s["id"] == "api:unit" for m in s["models"]] == [
        "mock/model",
        "extra",
        "new-chat",
    ]
    assert "new-chat" in c.path.read_text()
    assert not any(
        k in c.path.read_text()
        for k in ("temporary-", "fixture.test", "TEST_TONGXI", "chat/completions")
    )
    assert ModelCatalog(services).validate(start("api:unit:new-chat"))
    with pytest.raises(Problem, match="已变化"):
        c.validate(start("api:two:new-chat"))

    def redirect(request):
        assert request.url.host == "fixture.test"
        return httpx.Response(307, headers={"location": "https://other.test/"})

    with pytest.raises(Problem, match="307"):
        await c.refresh("unit", transport=httpx.MockTransport(redirect))
    assert c.snapshot() == snap
    info = json.loads(services.registry.read_text())
    info["apis"]["unit"]["baseUrl"] = "https://changed.test"
    services.registry.write_text(json.dumps(info))
    with pytest.raises(Problem, match="已变化"):
        c.validate(start("api:unit:new-chat"))


async def test_google_list_and_comment_metadata(services):
    c = ModelCatalog(services)
    seen = []

    def remote(request):
        assert request.headers["x-goog-api-key"] == "temporary-main"
        assert "authorization" not in request.headers
        seen.append(request.method)
        if request.method == "GET":
            assert not request.content
            if len(seen) == 1:
                return httpx.Response(
                    200,
                    json={
                        "models": [
                            {
                                "name": "models/audio-only",
                                "supportedGenerationMethods": ["embedContent"],
                            }
                        ],
                        "nextPageToken": "another",
                    },
                )
            assert request.url.params["pageToken"] == "another"
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "models/new", "supportedGenerationMethods": ["generateContent"]}
                    ]
                },
            )
        assert request.url.path == "/v1/models/new:generateContent"
        body = json.loads(request.content)
        assert body["contents"][0]["parts"][0]["text"] == "引文"
        assert body["systemInstruction"]["parts"][0]["text"] == live.SYSTEM
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "internal"},
                                {"text": "#2 这里还有第二盏灯。"},
                            ]
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 90,
                    "candidatesTokenCount": 15,
                    "thoughtsTokenCount": 70,
                    "cachedContentTokenCount": 40,
                },
            },
        )

    tr = httpx.MockTransport(remote)
    result = await c.refresh("native", transport=tr)
    assert "audio-only" not in str(result)
    engine = "api:native:new"
    target = c.validate(start(engine))[engine]
    assert await live.api_comment(target, engine, "引文", transport=tr) == sub.Result(
        "这里还有第二盏灯。", [2], 175, 40
    )
    assert seen == ["GET", "GET", "POST"]


@pytest.mark.parametrize(
    "base",
    [
        "https://secret@x.test",
        "http://outside.test",
        "https://host.test/?token=xxx",
        "file:///source",
    ],
)
def test_reject_invalid_destination(services, base):
    row = json.loads(services.registry.read_text())["apis"]["unit"]
    with pytest.raises(Problem):
        Service.parse("unit", {**row, "baseUrl": base})


async def test_demo_reads_no_api_and_never_starts_a_refresh(services, monkeypatch):
    monkeypatch.setattr(catalog, "registry", lambda *a: pytest.fail("read user API registry"))
    c = ModelCatalog(services, demo=True)
    assert all(s["kind"] == "subscription" for s in c.snapshot()["sources"])
    with pytest.raises(Problem):
        c.validate(start())
    for arg in (None, "unit"):
        with pytest.raises(Problem, match="练习模式"):
            await c.refresh(arg)


def test_api_cap_is_shared_and_separate_from_weekly_quotas(db):
    log = CompanionStore(db)
    prefs = Preferences(primary=API, advisor="api:two:other", api_per_hour=2)
    log.check_request(1, prefs, API, False, None)
    assert log.usage()["api"] == 0
    rid = log.begin_request(1, prefs, API, False, None)
    log.finish(rid, "spoken", 213, 75)
    log.finish(log.begin_request(1, prefs, prefs.advisor, True, None), "error")
    assert log.usage()["api"] == 2 and log.usage()["api_tokens"] == 213
    assert log.usage()["budget"] == {}
    with pytest.raises(BudgetStop, match="API"):
        CompanionStore(db).begin_request(1, prefs, "api:unit:extra", False, None)
    with pytest.raises(BudgetStop):
        log.begin_request(1, prefs, SOL, False, None)
    quota = sub.Quota(70, int(time.time()) + 3600)
    log.begin_request(1, prefs, SOL, False, quota)
    log.begin_request(1, prefs, CLAUDE, True, quota)
    assert set(log.usage()["budget"]) == {"astra", "agy-third"}
    assert log.usage()["main"] == 2 and log.usage()["advisor"] == 2


def observe(db):
    db.observe(Observation(visible=True, text="挂钟在九点敲响了。"), "player")
    db.observe(Observation(visible=True, text="等等，钟芯早就被拆走了！"), "player")


def reply(text="#1 #2 那九点的钟声是怎么来的？"):
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 25,
                "total_tokens": 125,
                "prompt_tokens_details": {"cached_tokens": 16},
            },
        },
    )


async def test_api_auto_prompt_question_private_context_and_public_contract(
    db, services, monkeypatch
):
    observe(db)
    db.seal(
        Guess(suspect="秘密人名", method="秘密手法", motive="秘密动机", confidence=60), "player"
    )
    calls = []

    def handle(req):
        assert req.method == "POST" and req.headers["Authorization"] == "Bearer temporary-main"
        data = json.loads(req.content)
        assert data["model"] == "mock/model" and not data["stream"] and "tools" not in data
        assert data["messages"][0]["content"] == live.SYSTEM
        text = data["messages"][1]["content"]
        assert "钟芯" in text and "秘密" not in text and "旧私聊" not in text
        calls.append(text)
        return reply() if len(calls) == 1 else reply("#2 拆掉之后应该不能报时吧。")

    monkeypatch.setattr(sub, "executable", lambda *a: pytest.fail("API must never launch a CLI"))
    seat = Companion(
        db,
        settings=services,
        overlay=Captions(),
        quick_reply=NoHotkey(),
        api_transport=httpx.MockTransport(handle),
    )
    seat.db.append(1, "player", "question", "旧私聊", provider="api:two:other")
    seat.db.append(1, "player", "question", "另一条旧私聊", provider="astra")
    seat.db.append(1, "partner", "answer", "旧私聊回复", [1], "api:unit:extra")
    try:
        await seat.enable(start())
        await until(seat._ready)
        assert not calls and not seat.probes
        await seat._speak(Beat(2, "clue", 7, "疑点"), seat.generation)
        assert len(calls) == 1 and seat.automatic == 1
        assert seat.db.chat(1)[-1]["provider"] == API
        seat.ask(Chat(case_id=1, text="能再报时吗？", target=API))
        await until(lambda: len(calls) == 2 and not seat.busy)
        assert "能再报时" in calls[-1] and "能再报时" not in calls[0]
        state = seat.view(1)
        assert state["stats"]["api_tokens"] == 250 and state["stats"]["cached"] == 32
        assert state["meters"] == {} and not seat.probes
        assert "temporary-main" not in str(state)
        app = create_app(services)
        async with httpx.AsyncClient(
            base_url=services.url, transport=httpx.ASGITransport(app=app)
        ) as ui:
            res = await ui.get(
                "/v1/comments", headers={"Authorization": "Bearer " + services.token}
            )
            assert res.status_code == 200 and [e["provider"] for e in res.json()] == [API]
            assert "旧私聊" not in res.text and "能再报时" not in res.text
    finally:
        await seat.stop()
    assert not seat.api_targets


async def test_activation_failure_preserves_current_session_and_missing_key_names(
    db, services, monkeypatch
):
    seat = Companion(db, provider=Fake(), settings=services, quick_reply=NoHotkey())
    try:
        await seat.enable(start("neon"))
        await until(lambda: seat.info == "正在看新对白")
        generation = seat.generation
        with pytest.raises(Problem, match="确认"):
            await seat.enable(start(confirm_api=False))
        with pytest.raises(Problem, match="已变化"):
            await seat.enable(start("api:unit:gone"))
        monkeypatch.delenv("TEST_TONGXI_A")
        monkeypatch.delenv("TEST_TONGXI_B")
        with pytest.raises(Problem, match="TEST_TONGXI_A 或 TEST_TONGXI_B"):
            await seat.enable(start())
        assert seat._valid(generation) and seat.prefs.primary == "neon" and not seat.api_targets
        assert seat.db.load().primary == "neon" and seat.db.usage()["api"] == 0
    finally:
        await seat.stop()


async def test_subscription_deep_failure_never_routes_automatically_to_paid_primary(db, services):
    observe(db)
    fake = Fake()
    fake.balances["astra"] = 1

    def no_api(request):
        pytest.fail("Subscription failure automatically sent to API")

    seat = Companion(
        db,
        provider=fake,
        settings=services,
        quick_reply=NoHotkey(),
        api_transport=httpx.MockTransport(no_api),
    )
    try:
        await seat.enable(start(advisor="astra", advisor_mode="route"))
        await until(lambda: seat.info == "正在看新对白")
        await seat._speak(Beat(2, "clue", 7, "疑点"), seat.generation)
        assert "未自动改发" in seat.warning and seat.db.usage()["api"] == 0
        seat.ask(Chat(case_id=1, text="疑点在哪？", target="astra"))
        await until(lambda: seat.retry is not None)
        assert seat.view(1)["resend"]["target"] == API and not fake.calls
        assert seat.db.usage()["main"] == 0
    finally:
        await seat.stop()


async def test_api_failure_not_resent_and_bad_citations_filtered(db, services):
    observe(db)
    calls = []

    def failure(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(429, json={"detail": "sensitive"})
        return reply("#999 无效编号。")

    fake = Fake()
    seat = Companion(
        db,
        provider=fake,
        settings=services,
        quick_reply=NoHotkey(),
        api_transport=httpx.MockTransport(failure),
    )
    try:
        await seat.enable(start("neon", advisor=API, advisor_mode="route"))
        await until(lambda: seat.info == "正在看新对白")
        for _ in range(2):
            await seat._speak(Beat(2, "clue", 7, "疑点"), seat.generation)
        assert not fake.calls and len(calls) == 2
        assert seat.db.usage()["api"] == 2 and seat.db.usage()["api_tokens"] == 125
        assert not seat.db.chat(1) and "sensitive" not in str(seat.view(1))
    finally:
        await seat.stop()


async def test_failed_credential_retry_and_cancel_count_once(db, services):
    observe(db)
    entered = asyncio.Event()
    calls = []

    async def handle(req):
        calls.append(req.headers["Authorization"])
        if len(calls) == 1:
            return httpx.Response(401)
        entered.set()
        await asyncio.Event().wait()

    seat = Companion(
        db, settings=services, quick_reply=NoHotkey(), api_transport=httpx.MockTransport(handle)
    )
    try:
        await seat.enable(start())
        await until(lambda: seat.info == "正在看新对白")
        seat.ask(Chat(case_id=1, text="谁拆走了它？"))
        await until(entered.is_set)
    finally:
        await seat.stop()
    assert calls == ["Bearer temporary-main", "Bearer temporary-alt"]
    assert seat.db.usage()["api"] == 1 and seat.db.usage()["unknown"] == 1
    assert len(seat.db.chat(1)) == 1 and not seat.api_targets
