"""Real protocol adapters exercised against deterministic in-memory CLI streams."""

import asyncio
import contextlib
import json
import time

import pytest

from manosaba_mcp import live
from manosaba_mcp import subscriptions as sub
from manosaba_mcp.companion import Companion
from manosaba_mcp.companion_store import Preferences, Start
from manosaba_mcp.models import Observation
from manosaba_mcp.store import Problem


class Stream:
    """Never invokes a subprocess. One test stream per generation."""

    def __init__(self, *responses):
        self.returncode = None
        self.stdout = self.stdin = self
        self.received = []
        self.closed = False
        self.feed = asyncio.Queue()
        for item in responses:
            self.feed.put_nowait(item)

    def write(self, raw):
        assert not self.closed
        self.received.append(json.loads(raw))

    async def drain(self):
        await asyncio.sleep(0)

    async def readline(self):
        item = await self.feed.get()
        return b"" if item is None else json.dumps(item, ensure_ascii=False).encode() + b"\n"

    def close(self):
        if not self.closed:
            self.closed = True
            self.returncode = 0
            self.feed.put_nowait(None)

    async def wait(self):
        return self.returncode


def neon_init(**updates):
    return {
        "event": "init",
        "init": {
            "agent": live.PROFILE_NAME,
            "model": sub.MODEL["neon"],
            "permission_mode": "strict",
            **updates,
        },
    }


def neon_answer(text="#1 #2 证词中的钟声从哪里来？"):
    return {
        "event": "result",
        "result": {
            "status": "SUCCESS",
            "response": text,
            "usage": {"total_tokens": 1630, "cache_read_tokens": 220},
        },
    }


def astra_init(**updates):
    return [
        {"id": 1, "result": {}},
        {"id": 2, "result": {"account": {"type": "chatgpt"}}},
        {
            "id": 3,
            "result": {
                "model": "gpt-6.3-astra",
                "reasoningEffort": "medium",
                "serviceTier": "default",
                "sandbox": {"type": "readOnly"},
                "thread": {"id": "one"},
                "modelProvider": "openai",
                **updates,
            },
        },
    ]


def use_cli(monkeypatch, streams):
    opened = []

    @contextlib.asynccontextmanager
    async def process(args, path):
        stream = streams[len(opened)]
        opened.append((args, path))
        try:
            yield stream
        finally:
            stream.close()

    async def quota(engine):
        return sub.Quota(80, int(time.time()) + 7000)

    monkeypatch.setattr(sub, "check_quota", quota)
    monkeypatch.setattr(sub, "executable", lambda e: "test-cli")
    monkeypatch.setattr(sub, "_process", process)
    return opened


@pytest.mark.parametrize(
    "reply",
    [
        "普通文本",
        "-",
        "0 1 2",
        "#1 #2 #3 #4 #5 过多出处",
        "#1234567890 号码太长",
    ],
)
def test_malformed_or_silent_keeps_meter(reply):
    assert live.parse_comment(reply, 810, 20) == sub.Result("", [], 810, 20)


def test_no_tools_no_overage_same_model_and_effort(tmp_path):
    args = live.invocation("neon", "agy", tmp_path)
    assert args[args.index("--model") + 1] == "gemini-4-neon-high"
    assert "--disable-slash-commands" in args and "--dangerously-skip-permissions" not in args
    assert "--json-schema" not in args
    settings = json.loads(args[args.index("--settings") + 1])
    assert not settings["useG1Credits"] and settings["toolPermission"] == "strict"
    assert {
        "read_file(*)",
        "write_file(*)",
        "read_url(*)",
        "execute_url(*)",
        "command(*)",
        "mcp(*)",
    } <= set(settings["permissions"]["deny"])
    profile = (tmp_path / ".agents/agents/tongxi-live.md").read_text(encoding="utf-8")
    assert all(
        t in profile
        for t in ("tools: []", "excludeDefaultComponents: true", "subagent: false", live.SYSTEM)
    )
    args = live.invocation("astra", "codex", tmp_path)
    assert 'model_reasoning_effort="medium"' in args and 'service_tier="default"' in args
    assert 'forced_login_method="chatgpt"' in args
    assert 'web_search="disabled"' in args and "shell_tool" in args
    th = live.isolated_thread()
    assert th["approvalPolicy"] == "never" and th["sandbox"] == "read-only"
    assert th["isolatedDynamicTools"] and th["ephemeral"] and not th["allowProviderModelFallback"]
    assert th["environments"] == th["selectedCapabilityRoots"] == []


async def test_neon_wait_only_then_one_prompt_and_no_cross_turn_memory(monkeypatch):
    streams = [
        Stream(
            neon_init(),
            {
                "event": "step_update",
                "step_update": {"step_type": "agent_response", "text_delta": "#1 假设"},
            },
            neon_answer(),
        ),
        Stream(neon_init(), neon_answer("-")),
    ]
    opened = use_cli(monkeypatch, streams)
    pool = live.Standby()
    assert pool.prepare("neon") is pool.prepare("neon")
    await pool.wait_ready("neon")
    assert pool.ready("neon") and not streams[0].received
    assert await pool.generate("neon", "测试私聊") == sub.Result(
        "证词中的钟声从哪里来？", [1, 2], 1630, 220
    )
    assert not pool.ready("neon")
    assert (await pool.generate("neon", "下一轮")).text == ""
    assert "私聊" not in str(streams[1].received)
    assert streams[0].received[0]["message"]["content"] == "测试私聊"
    assert all("测试私聊" not in str(args) for args, path in opened)
    assert len(opened) == 2 and opened[0][1] != opened[1][1]
    await pool.close()
    assert all(s.closed and len(s.received) == 1 for s in streams)


async def test_astra_uses_only_completed_message_and_verified_thread(monkeypatch):
    proc = Stream(
        *astra_init(),
        {"id": 4, "result": {"turn": {"id": "turn"}}},
        {"method": "item/agentMessage/delta", "params": {"delta": "#1 中途"}},
        {
            "method": "item/completed",
            "params": {"item": {"type": "agentMessage", "text": "#2：她说的真是同一把钥匙吗？"}},
        },
        {
            "method": "item/completed",
            "params": {"threadId": "ignored", "item": {"type": "agentMessage", "text": "#1 无关"}},
        },
        {
            "method": "thread/tokenUsage/updated",
            "params": {"tokenUsage": {"last": {"totalTokens": 421, "cachedInputTokens": 2}}},
        },
        {"method": "turn/completed", "params": {"turn": {"id": "turn", "status": "completed"}}},
    )
    use_cli(monkeypatch, [proc])
    pool = live.Standby()
    await pool.wait_ready("astra")
    assert all(i["method"] != "turn/start" for i in proc.received)
    reply = await pool.generate("astra", "只交给本轮")
    assert reply == sub.Result("她说的真是同一把钥匙吗？", [2], 421, 2)
    req = proc.received[-1]["params"]
    assert req["effort"] == "medium" and req["model"] == "gpt-6.3-astra"
    assert req["serviceTierForTurn"] == "default"
    assert all("只交给本轮" not in str(r) for r in proc.received[:-1])
    await pool.close()
    assert proc.closed


@pytest.mark.parametrize(
    ("engine", "responses"),
    [
        ("astra", astra_init(reasoningEffort="low")),
        ("astra", astra_init(model="other")),
        ("astra", astra_init(serviceTier="fast")),
        ("astra", astra_init(instructionSources=["x"])),
        ("astra", [{"method": "mcpServer/startupStatus/updated"}]),
        ("neon", [neon_init(model="gemini-4-neon-low")]),
        ("neon", [neon_init(permission_mode="always-proceed")]),
        ("neon", [neon_init(agent="other")]),
    ],
)
async def test_mismatched_login_mode_or_isolation_never_generates(monkeypatch, engine, responses):
    stream = Stream(*responses)
    use_cli(monkeypatch, [stream])
    pool = live.Standby()
    with pytest.raises(Problem):
        await pool.generate(engine, "不能发出去的剧情")
    assert stream.closed and "不能发出去" not in str(stream.received) and not pool.ready(engine)
    await pool.close()


async def test_cancel_during_warmup_no_prompts(monkeypatch):
    proc = Stream()
    use_cli(monkeypatch, [proc])
    pool = live.Standby()
    task = pool.prepare("neon")
    await asyncio.sleep(0.02)
    await pool.close()
    assert task.cancelled() and proc.closed and not proc.received


async def test_not_retrying_unexpected_tool_or_broken_generation(monkeypatch):
    proc = Stream(
        neon_init(), {"event": "step_update", "step_update": {"step_type": "tool"}}, neon_answer()
    )
    opened = use_cli(monkeypatch, [proc])
    pool = live.Standby()
    with pytest.raises(Problem):
        await pool.generate("neon", "内容")
    await pool.close()
    assert len(opened) == 1 and len(proc.received) == 1 and proc.closed


@pytest.mark.parametrize("engine", ["astra", "neon"])
async def test_no_partial_text_or_client_errors_leak_after_failure(monkeypatch, engine):
    if engine == "astra":
        proc = Stream(
            *astra_init(),
            {"id": 4, "result": {"turn": {"id": "t"}}},
            {
                "method": "item/completed",
                "params": {"item": {"type": "agentMessage", "text": "#1 私聊"}},
            },
            {"method": "turn/completed", "params": {"turn": {"id": "t", "status": "failed"}}},
        )
    else:
        proc = Stream(
            neon_init(), {"event": "result", "result": {"status": "ERROR", "response": "#1 私聊"}}
        )
    opened = use_cli(monkeypatch, [proc])
    pool = live.Standby()
    with pytest.raises(Problem) as error:
        await pool.generate(engine, "私聊")
    await pool.close()
    assert len(opened) == 1 and proc.closed
    assert "私聊" not in str(error.value) and "私聊" not in str(opened[0][0])


async def test_early_pause_drops_warm_process_no_quota_consumption(db, monkeypatch):
    proc = Stream(neon_init())
    use_cli(monkeypatch, [proc])
    c = Companion(db)
    await c.enable(Start(case_id=1, prefs=Preferences(), confirm=True))
    async with asyncio.timeout(2):
        while not c._ready():
            await asyncio.sleep(0.01)
    assert c.active and not proc.received
    await c.stop()
    assert proc.closed and not c.provider.slots
    assert c.db.usage()["main"] == 0


@pytest.mark.parametrize(
    ("engine", "effort", "model"),
    [
        ("neon", "low", "gemini-4-neon-low"),
        ("neon", "medium", "gemini-4-neon-medium"),
        ("neon", "high", "gemini-4-neon-high"),
        ("neon", "xhigh", "gemini-4-neon-xhigh"),
        ("helium", "low", "gemini-helium-low"),
        ("helium", "medium", "gemini-helium-medium"),
        ("helium", "high", "gemini-helium-high"),
        ("helium", "xhigh", "gemini-helium-xhigh"),
    ],
)
def test_agy_effort_maps_to_exact_model_slug(tmp_path, engine, effort, model):
    args = live.invocation(engine, "agy", tmp_path / f"{engine}-{effort}", effort=effort)
    assert args[args.index("--model") + 1] == model
    assert sub.model_id(engine, effort) == model


async def test_helium_primary_and_neon_advisor_use_distinct_efforts(db, monkeypatch):
    streams = [
        Stream(neon_init(model="gemini-helium-low"), neon_answer()),
        Stream(neon_init(model="gemini-helium-low")),
    ]
    opened = use_cli(monkeypatch, streams)
    c = Companion(db)
    await c.enable(
        Start(
            case_id=1,
            prefs=Preferences(
                primary="helium",
                advisor="neon",
                helium_effort="low",
                neon_effort="xhigh",
            ),
            confirm=True,
        )
    )
    async with asyncio.timeout(2):
        while not c._ready():
            await asyncio.sleep(0.01)
    assert opened[0][0][opened[0][0].index("--model") + 1] == "gemini-helium-low"
    await c.stop()
    assert streams[0].closed and not c.provider.slots


async def test_neon_effort_switch_retires_stale_slot_and_verifies_init(monkeypatch):
    streams = [
        Stream(neon_init(model="gemini-4-neon-high")),
        Stream(neon_init(model="gemini-4-neon-low"), neon_answer()),
        Stream(neon_init(model="gemini-4-neon-medium")),
    ]
    opened = use_cli(monkeypatch, streams)
    pool = live.Standby()
    await pool.wait_ready("neon", effort="high")
    assert pool.ready("neon", effort="high")
    assert not pool.ready("neon", effort="low")
    reply = await pool.generate("neon", "快一点看这句", effort="low")
    assert reply == sub.Result("证词中的钟声从哪里来？", [1, 2], 1630, 220)
    assert streams[0].closed and not streams[0].received
    assert opened[0][0][opened[0][0].index("--model") + 1] == "gemini-4-neon-high"
    assert opened[1][0][opened[1][0].index("--model") + 1] == "gemini-4-neon-low"
    with pytest.raises(Problem, match="Neon · 极高"):
        await pool.generate("neon", "深度核对", effort="xhigh")
    assert streams[2].closed and not streams[2].received
    await pool.close()


async def test_companion_forwards_selected_neon_effort(db, monkeypatch):
    streams = [
        Stream(neon_init(model="gemini-4-neon-medium"), neon_answer()),
        Stream(neon_init(model="gemini-4-neon-medium")),
    ]
    opened = use_cli(monkeypatch, streams)
    c = Companion(db)
    await c.enable(
        Start(case_id=1, prefs=Preferences(primary="neon", neon_effort="medium"), confirm=True)
    )
    async with asyncio.timeout(2):
        while not c._ready():
            await asyncio.sleep(0.01)
    assert opened[0][0][opened[0][0].index("--model") + 1] == "gemini-4-neon-medium"
    await c.stop()
    assert streams[0].closed and not c.provider.slots


async def test_cancel_inflight_no_recycle_or_caption(db, monkeypatch):
    proc = Stream(neon_init())
    use_cli(monkeypatch, [proc])
    c = Companion(db)
    await c.enable(Start(case_id=1, prefs=Preferences(), confirm=True))
    async with asyncio.timeout(2):
        while not c._ready():
            await asyncio.sleep(0.01)
        item = db.observe(Observation(visible=True, text="桌上有一份证词。"), "player")
        c.notify(1, item["seq"])
        while not proc.received:
            await asyncio.sleep(0.01)
    await c.stop()
    assert proc.closed and not c.provider.slots and not c.provider.retired
    assert len(c.db.chat(1)) == 0 and c.db.usage()["main"] == 1


async def test_dual_slot_warmup_effort_switch_and_clean_teardown(monkeypatch):
    streams = [
        Stream(neon_init(model="gemini-helium-low")),
        Stream(neon_init(model="gemini-4-neon-high")),
        Stream(neon_init(model="gemini-4-neon-xhigh"), neon_answer()),
    ]
    opened = use_cli(monkeypatch, streams)
    pool = live.Standby()
    await asyncio.gather(
        pool.wait_ready("helium", effort="low"),
        pool.wait_ready("neon", effort="high"),
    )
    assert pool.ready("helium", effort="low") and pool.ready("neon", effort="high")
    assert not streams[0].received and not streams[1].received
    # Switching neon effort retires only the neon slot and keeps helium open.
    reply = await pool.generate("neon", "交叉核对证词", effort="xhigh")
    assert reply.text == "证词中的钟声从哪里来？"
    assert streams[1].closed and not streams[1].received
    assert pool.ready("helium", effort="low") and not streams[0].closed
    assert opened[0][0][opened[0][0].index("--model") + 1] == "gemini-helium-low"
    assert opened[2][0][opened[2][0].index("--model") + 1] == "gemini-4-neon-xhigh"
    await pool.close()
    assert all(s.closed for s in streams)
    assert not pool.slots and not pool.active and not pool.retired


async def test_failed_warmup_slot_is_discarded_and_recreated(monkeypatch):
    bad_login = [
        {"id": 1, "result": {}},
        {"id": 2, "result": {"account": {"type": "apiKey"}}},
    ]
    streams = [
        Stream(*bad_login),
        Stream(neon_init(model="gemini-4-neon-low")),  # wrong model for default high
        Stream(*astra_init()),
        Stream(neon_init(model="gemini-4-neon-high"), neon_answer()),
    ]
    use_cli(monkeypatch, streams)
    pool = live.Standby()
    # First attempt fails with Problem (login mismatch) and must not wedge the slot.
    with pytest.raises(Problem, match="ChatGPT"):
        await pool.wait_ready("astra")
    assert not pool.ready("astra") and "astra" not in pool.slots and streams[0].closed
    # Background failed warmup on neon must also be dropped and rebuilt on next prepare/wait_ready.
    bad_task = pool.prepare("neon", effort="high")
    with pytest.raises(ValueError):
        await bad_task
    assert streams[1].closed
    await pool.wait_ready("astra")
    assert pool.ready("astra")
    reply = await pool.generate("neon", "重建后的请求", effort="high")
    assert reply.refs == [1, 2]
    await pool.close()
    assert all(s.closed for s in streams) and not pool.slots and not pool.retired


async def test_concurrent_generate_claims_distinct_slots_and_close_kills_active(monkeypatch):
    streams = [
        Stream(neon_init(model="gemini-helium-low"), neon_answer("#1 第一句")),
        Stream(neon_init(model="gemini-helium-low"), neon_answer("#2 第二句")),
        Stream(neon_init(model="gemini-4-neon-high")),  # hangs mid-generate
    ]
    use_cli(monkeypatch, streams)
    pool = live.Standby()
    await pool.wait_ready("helium", effort="low")
    r1, r2 = await asyncio.gather(
        pool.generate("helium", "任务一", effort="low"),
        pool.generate("helium", "任务二", effort="low"),
    )
    assert {r1.text, r2.text} == {"第一句", "第二句"}
    assert len(streams[0].received) == 1 and len(streams[1].received) == 1

    # Active in-flight slot must be tracked and closed cleanly by pool.close().
    inflight = asyncio.create_task(pool.generate("neon", "耗时推理", effort="high"))
    async with asyncio.timeout(2):
        while not streams[2].received:
            await asyncio.sleep(0.01)
    assert len(pool.active) == 1
    await pool.close()
    with pytest.raises((Problem, asyncio.CancelledError)):
        await inflight
    await asyncio.sleep(0)
    assert streams[2].closed and not pool.slots and not pool.active and not pool.retired


async def test_routing_companion_dual_warmup_nonblocking_and_clean_stop(db, monkeypatch):
    # Deep slot (astra) fails handshake; primary (helium) still becomes ready, deep_state
    # transitions to "standby" with an explanatory deep_notice, and NO retry loop occurs.
    streams = [
        Stream(neon_init(model="gemini-helium-low")),
        Stream({"id": 1, "result": {}}, {"id": 2, "result": {"account": {"type": "apiKey"}}}),
    ]
    opened = use_cli(monkeypatch, streams)
    c = Companion(db)
    await c.enable(
        Start(
            case_id=1,
            prefs=Preferences(
                primary="helium",
                advisor="astra",
                advisor_mode="route",
                helium_effort="low",
            ),
            confirm=True,
        )
    )
    async with asyncio.timeout(2):
        while not (c._ready() and c.view(1)["deep_state"] == "standby" and c.deep_notice):
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert c.active and c._primary_ready() and not c._deep_ready()
    view = c.view(1)
    assert view["deep_state"] == "standby"
    assert "深度搭档预热未就绪" in view["deep_notice"] and "ChatGPT" in view["deep_notice"]
    assert view["deep_notice"] in view["warning"]
    # Strictly 2 processes opened (1 primary + 1 failed deep), no retry loop!
    assert len(opened) == 2
    await c.stop()
    assert all(s.closed for s in streams)
    assert not c.provider.slots and not c.provider.active and not c.provider.retired
    assert c.db.usage()["main"] == 0 and c.db.usage()["advisor"] == 0


@pytest.mark.parametrize("balance", [0, 80])
async def test_lost_warm_client_rechecks_balance_before_charging(db, monkeypatch, balance):
    from manosaba_mcp.companion_store import Chat

    streams = [Stream(neon_init()), Stream(), Stream(neon_init())]
    opened = use_cli(monkeypatch, streams)
    db.observe(Observation(visible=True, text="我没碰过那个钟。"), "player")
    c = Companion(db)
    try:
        prefs = Preferences(position="panel", reply_hotkey="", neon_effort="high")
        await c.enable(Start(case_id=1, prefs=prefs, confirm=True))
        async with asyncio.timeout(3):
            while not c._ready():
                await asyncio.sleep(0.01)
            wait_ready = c.provider.wait_ready

            async def disconnect(engine, **kwargs):
                slot = await wait_ready(engine, **kwargs)
                if slot.process is streams[0]:
                    streams[0].close()
                return slot

            async def refreshed(engine):
                return sub.Quota(balance, int(time.time()) + 7000)

            monkeypatch.setattr(c.provider, "wait_ready", disconnect)
            c.ask(Chat(case_id=1, text="她说的可信吗？"))
            while len(opened) < 2:
                await asyncio.sleep(0.01)
            assert c.db.usage()["main"] == 0
            monkeypatch.setattr(sub, "check_quota", refreshed)
            await c.check("neon")
            streams[1].feed.put_nowait(neon_init())
            streams[1].feed.put_nowait(neon_answer("#1 还不能确认。"))
            while c.active and c.busy:
                await asyncio.sleep(0.01)
            assert not streams[0].received
            assert len(streams[1].received) == c.db.usage()["main"] == int(balance > 0)
            assert all(
                args[args.index("--model") + 1] == "gemini-4-neon-high" for args, _ in opened
            )
    finally:
        await c.stop()


async def test_generation_error_rewarms_both_primary_and_deep_slots_and_clears_notice(
    db, monkeypatch
):
    from manosaba_mcp.moments import Beat

    # 1. Helium primary warms -> fails generation -> auto re-warms to ready.
    # 2. Neon deep warms -> fails generation -> auto re-warms to ready.
    streams = [
        Stream(
            neon_init(model="gemini-helium-low"),
            {"event": "result", "result": {"status": "ERROR", "response": ""}},
        ),
        Stream(
            neon_init(model="gemini-4-neon-high"),
            {"event": "result", "result": {"status": "ERROR", "response": ""}},
        ),
        Stream(neon_init(model="gemini-4-neon-high")),  # deep re-warm after error
        Stream(neon_init(model="gemini-helium-low")),  # primary re-warm after error
    ]
    use_cli(monkeypatch, streams)
    db.observe(
        Observation(visible=True, text="证词说门厅的钟芯拆走了。", kind="testimony"), "player"
    )
    c = Companion(db)
    try:
        await c.enable(
            Start(
                case_id=1,
                prefs=Preferences(
                    primary="helium",
                    advisor="neon",
                    advisor_mode="route",
                    helium_effort="low",
                    neon_effort="high",
                ),
                confirm=True,
            )
        )
        async with asyncio.timeout(2):
            while not (c._primary_ready() and c._deep_ready()):
                await asyncio.sleep(0.01)

        # Deep generation fails (outcome="error") -> skips auto turn & re-warms deep slot once.
        await c._speak(Beat(1, "clue", 8, "关键证词"), c.generation)
        async with asyncio.timeout(2):
            while not c._deep_ready():
                await asyncio.sleep(0.01)
        assert c.view(1)["deep_state"] == "ready" and c.view(1)["deep_notice"] == ""

        # Primary generation fails (outcome="error") -> raises Problem & re-warms primary slot once.
        with pytest.raises(Problem):
            await c._speak(Beat(1, "moment", 5, "日常"), c.generation)
        async with asyncio.timeout(2):
            while not c._primary_ready():
                await asyncio.sleep(0.01)
        assert c.provider.ready("helium", effort="low")
    finally:
        await c.stop()
    assert all(s.closed for s in streams)


async def test_deep_quota_probe_failure_sets_notice_and_clears_on_recovery(db, monkeypatch):
    streams = [
        Stream(neon_init(model="gemini-helium-low")),
        Stream(*astra_init()),
    ]
    use_cli(monkeypatch, streams)
    astra_ok = {"ok": False}

    async def quota(engine):
        if engine == "astra" and not astra_ok["ok"]:
            raise Problem("未能确认额度，已停止本次请求。请检查 Codex 订阅登录及网络。", 503)
        return sub.Quota(80, int(time.time()) + 7000)

    monkeypatch.setattr(sub, "check_quota", quota)
    c = Companion(db)
    try:
        await c.enable(
            Start(
                case_id=1,
                prefs=Preferences(
                    primary="helium",
                    advisor="astra",
                    advisor_mode="route",
                    helium_effort="low",
                ),
                confirm=True,
            )
        )
        async with asyncio.timeout(2):
            while not (c._primary_ready() and c.deep_notice):
                await asyncio.sleep(0.01)
        view = c.view(1)
        assert "深度搭档额度检查未通过" in view["deep_notice"]
        assert view["deep_notice"] in view["warning"]

        # Once Astra quota check recovers and slot is ready, deep_notice clears automatically.
        astra_ok["ok"] = True
        await c.check("astra")
        async with asyncio.timeout(2):
            while not c._deep_ready():
                await asyncio.sleep(0.01)
        assert c.deep_notice == "" and c.view(1)["deep_notice"] == ""
    finally:
        await c.stop()


async def test_standby_close_shields_retired_cleanup_and_reports_warming(monkeypatch):
    gate = asyncio.Event()
    started = asyncio.Event()
    closed = asyncio.Event()

    class SlowCloseStream(Stream):
        async def wait(self):
            started.set()
            await gate.wait()
            closed.set()
            return 0

    stream = SlowCloseStream(neon_init(model="gemini-helium-low"))
    slow_warmup = Stream()  # never sends init -> stays warming
    use_cli(monkeypatch, [stream, slow_warmup])
    pool = live.Standby()
    await pool.wait_ready("helium", effort="low")
    pool.prepare("neon", effort="high")
    assert pool.warming("neon", effort="high") and not pool.ready("neon", effort="high")

    # Simulate an outer close() being cancelled while retired slot cleanup is mid-flight.
    first_close = asyncio.create_task(pool.close())
    await asyncio.wait_for(started.wait(), 2)
    first_close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_close
    # Retired cleanup must still be tracked and finish cleanly on a subsequent close().
    assert pool.retired
    gate.set()
    await pool.close()
    assert closed.is_set() and stream.closed and slow_warmup.closed
    assert not pool.slots and not pool.active and not pool.retired


async def test_routing_companion_both_slots_warm_and_release(db, monkeypatch):
    streams = [
        Stream(neon_init(model="gemini-helium-low")),
        Stream(*astra_init()),
    ]
    use_cli(monkeypatch, streams)
    c = Companion(db)
    await c.enable(
        Start(
            case_id=1,
            prefs=Preferences(
                primary="helium",
                advisor="astra",
                advisor_mode="route",
                helium_effort="low",
            ),
            confirm=True,
        )
    )
    async with asyncio.timeout(2):
        while not (c._primary_ready() and c._deep_ready()):
            await asyncio.sleep(0.01)
    assert c.view(1)["ready"] and c.view(1)["deep_ready"]
    assert c.view(1)["deep_state"] == "ready"
    assert not streams[0].received and all(
        m.get("method") != "turn/start" for m in streams[1].received
    )
    await c.stop()
    assert all(s.closed for s in streams)
    assert not c.provider.slots and not c.provider.active and not c.provider.retired


def test_parse_comment_with_silence_marker_filtered_by_clean_reply():
    from manosaba_mcp.moments import clean_reply

    parsed = live.parse_comment("#1 -", 200, 10)
    assert parsed == sub.Result("-", [1], 200, 10)
    assert clean_reply(parsed, [{"seq": 1, "text": "门厅的钟响了。"}], []) is None
