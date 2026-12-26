"""Exercise the live event loop with a controllable, strictly offline provider."""

import asyncio
import json
import os
import time

import pytest

from manosaba_mcp.cli import prepare_demo
from manosaba_mcp.companion import Companion, is_deep_turn
from manosaba_mcp.companion_store import Chat, Preferences, Resend, Start
from manosaba_mcp.models import Correction, Guess, NewCase, Note, Observation, Reveal
from manosaba_mcp.moments import Beat
from manosaba_mcp.store import Problem
from manosaba_mcp.subscriptions import Quota, Result


class Fake:
    def __init__(self):
        self.checked = []
        self.calls = []
        self.results = {}
        self.waits = {}
        self.quota_waits = {}
        self.cancelled = []
        self.balances = {"neon": 88, "astra": 70}

    def delay(self, engine):
        self.waits[engine] = asyncio.Event()
        return self.waits[engine]

    def delay_quota(self, bucket):
        self.quota_waits[bucket] = asyncio.Event()
        return self.quota_waits[bucket]

    async def check_quota(self, engine):
        self.checked.append(engine)
        if engine in self.quota_waits:
            await self.quota_waits[engine].wait()
        if self.balances[engine] is None:
            raise Problem("请检查订阅。")
        return Quota(self.balances[engine], int(time.time()) + 86400, 80, int(time.time()) + 3600)

    async def generate(self, engine, text):
        data = json.loads(text.split("\n")[-1])
        self.calls.append((engine, data))
        try:
            if engine in self.waits:
                await self.waits[engine].wait()
            await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            self.cancelled.append(engine)
            raise
        answer = "也许还有另一扇门。" if data.get("玩家的话") else "她刚才说没进门呀。"
        result = self.results.get(engine, Result(answer, [data["当前编号"]], 230, 115))
        if isinstance(result, Exception):
            raise result
        return result


class Captions:
    def __init__(self):
        self.shown = []
        self.shown_kwargs = []
        self.hidden = 0
        self.error = ""

    def hide(self):
        self.hidden += 1

    def show(self, *args, **kwargs):
        self.shown.append(args)
        self.shown_kwargs.append(kwargs)


async def until(pred, timeout=4):
    async with asyncio.timeout(timeout):
        while not pred():
            await asyncio.sleep(0.025)


def event(db, text="证词里说她从没进过门厅。", **kwargs):
    source = kwargs.pop("source", "player")
    confidence = kwargs.pop("confidence", None)
    return db.observe(Observation(visible=True, text=text, **kwargs), source, confidence)


def choose(cid=1, **options):
    return Start(case_id=cid, prefs=Preferences(**options), confirm=True)


class NoHotkey:
    def configure(self, *, active: bool, hotkey: str):
        pass

    def signal_stop(self):
        pass

    def stop(self):
        pass


@pytest.fixture
async def c(db):
    seat = Companion(db, provider=Fake(), overlay=Captions(), quick_reply=NoHotkey())
    try:
        yield seat
    finally:
        await seat.stop()


async def test_opt_in_owner_and_persistence(c, db):
    req = choose(primary="astra", pace="lively", position="left")
    with pytest.raises(Problem):
        await c.enable(req.model_copy(update={"confirm": False}))
    with pytest.raises(Problem):
        await c.enable(choose(2))
    assert not c.active and not c.provider.checked
    await c.enable(req)
    other = Companion(db, provider=Fake())
    try:
        assert other.prefs == req.prefs and not other.active
        with pytest.raises(Problem, match="另一个"):
            await other.enable(choose())
        await c.stop()
        assert not c.active and c.owner is None
        await other.enable(req)
        assert other.active
    finally:
        await other.stop()


async def test_live_auto_then_private_reply(c, db, monkeypatch):
    monkeypatch.setattr("manosaba_mcp.companion.status", lambda ledger: {"state": "live"})
    event(db, "这句很早以前就看过。")
    event(db, "不应发出的桥接原文。", source="bridge")
    event(db, "不可靠语句。", source="ocr", confidence=0.5)
    db.note(Note(kind="question", text="未证实的说法。"))
    await c.enable(choose())
    assert c.seq == 4
    await until(lambda: c.provider.checked)
    assert not c.provider.calls
    event(db, source="ocr", confidence=0.96)
    await until(lambda: len(c.db.chat(1)) == 1)
    assert c.overlay.shown[0][1:3] == ("clue", [5])
    assert c.provider.calls[0][0] == "neon"
    data = c.provider.calls[0][1]
    assert data["当前编号"] == 5
    assert len(data["已见原文"]) == 2 and "很早以前" in data["已见原文"][0]
    assert c.db.usage()["main"] == 1
    assert c.ask(Chat(case_id=1, text="我想悄悄问，还有别的入口吗？"))["queued"]
    with pytest.raises(Problem):
        c.ask(Chat(case_id=1, text="再说一句。"))
    await until(lambda: len(c.db.chat(1)) == 3)
    assert [m["mode"] for m in c.db.chat(1)] == ["clue", "question", "answer"]
    assert len(c.db.chat(1, public=True)) == 1
    assert c.db.usage()["tokens"] == 460 and c.db.usage()["cached"] == 230
    assert c.view(1)["automatic"] == c.view(1)["on_time"] == 1
    assert db.current()["counter"] == 5
    await c._speak(Beat(5, "clue", 7, "测试"), c.generation)
    assert c.skipped == 1 and len(c.db.chat(1)) == 3
    assert "悄悄" not in str(c.provider.calls[-1][1])
    assert "另一扇门" not in str(c.provider.calls[-1][1])


@pytest.mark.parametrize(
    ("advanced", "late_to_panel", "hidden"),
    [(True, True, True), (False, True, False), (True, False, False)],
)
async def test_late_frame_callback_counts_from_capture_and_only_hides_when_advanced(
    c, db, monkeypatch, advanced, late_to_panel, hidden
):
    monkeypatch.setattr("manosaba_mcp.companion.status", lambda ledger: {"state": "live"})
    gate = c.provider.delay("neon")
    await c.enable(choose(late_to_panel=late_to_panel))
    event(db, source="ocr", confidence=0.99)
    await until(lambda: c.provider.calls)
    c.notify(1, 1, time.monotonic() - 5.25)
    if advanced:
        event(db, "她转身走开了。")
    gate.set()
    await until(lambda: not c.busy)
    assert c.db.chat(1)[-1]["elapsed_ms"] >= 5200
    assert c.view(1)["panel_only"] == int(hidden)
    assert c.view(1)["automatic"] == 1 and c.view(1)["on_time"] == 0
    assert bool(c.overlay.shown) is not hidden
    assert c.late == 0
    await c.enable(choose(primary="astra"))
    assert not c.view(1)["automatic"] and not c.view(1)["panel_only"]


async def test_fast_reader_cross_dialogue_keeps_overlay_by_default(c, db, monkeypatch):
    monkeypatch.setattr("manosaba_mcp.companion.status", lambda ledger: {"state": "live"})
    assert Preferences().late_to_panel is False
    gate = c.provider.delay("neon")
    await c.enable(choose(seconds=15))
    event(db, "哈哈，这也太离谱了吧！！", source="ocr", confidence=0.99)
    await until(lambda: c.provider.calls)
    c.notify(1, 1, time.monotonic() - 12.0)
    # Fast reader clicks through 10 more dialogue lines while the model is thinking.
    for i in range(10):
        event(db, f"后续第 {i + 1} 句对白。", source="ocr", confidence=0.99)
    gate.set()
    await until(lambda: not c.busy)
    assert c.late == 0 and c.view(1)["panel_only"] == 0
    assert len(c.overlay.shown) == 1
    assert c.overlay.shown[0][3].seconds == 15
    assert len(c.db.chat(1)) == 1


def test_overlay_hides_on_focus_dip_resumes_and_keeps_top(monkeypatch):
    import sys
    import threading
    import types

    from manosaba_mcp import capture, overlay

    target = capture.GameWindow(hwnd=100, pid=1, title="manosaba")
    state = {"fg": 100, "z_above": False, "alive": True}
    events = []

    class FakeCard:
        def __init__(self):
            self.window = 200

        def show(self, x, y, img):
            events.append(("show", x, y))

        def hide(self):
            events.append(("hide",))

        def ensure_top(self, target_hwnd):
            events.append(("ensure_top", target_hwnd, state["z_above"]))

        def close(self):
            events.append(("close",))

    fake_gui = types.SimpleNamespace(
        IsWindow=lambda h: state["alive"] and h == 100,
        GetForegroundWindow=lambda: state["fg"],
        GetClientRect=lambda h: (0, 0, 1280, 720),
        ClientToScreen=lambda h, pt: pt,
        PumpWaitingMessages=lambda: None,
    )
    ticks = {"n": 0}
    stop = threading.Event()
    orig_wait = stop.wait

    def step_wait(_timeout):
        ticks["n"] += 1
        if ticks["n"] == 1:
            state["z_above"] = True
        elif ticks["n"] == 2:
            state["fg"] = 999  # brief focus dip
        elif ticks["n"] == 3:
            state["fg"] = 100  # focus returns
        elif ticks["n"] >= 4:
            stop.set()
        return orig_wait(0)

    stop.wait = step_wait
    monkeypatch.setitem(sys.modules, "win32gui", fake_gui)
    monkeypatch.setattr(capture, "game_window", lambda: target)
    monkeypatch.setattr(capture, "still_available", lambda _t: state["alive"])
    monkeypatch.setattr(overlay, "NativeCard", FakeCard)
    monkeypatch.setattr(
        overlay,
        "render_overlay",
        lambda w, text, kind, refs, **kw: (w, text, kw.get("style"), kw.get("visible_chars")),
    )

    ov = overlay.Overlay()
    ov.cancel = stop
    ov._run(
        stop,
        "跨对话短评",
        "moment",
        [1],
        Preferences(position="right", seconds=15, typewriter=False),
    )
    ex, ey, _ = overlay.placement((0, 0, 1280, 720), "right")
    assert ("show", ex, ey) in events
    assert ("ensure_top", 100, True) in events
    assert ("hide",) in events
    assert events.count(("show", ex, ey)) == 2
    assert events[-1] == ("close",)


async def test_pause_and_switch_do_not_reply_against_old_case(c, db):
    c.provider.delay("astra")
    event(db)
    await c.enable(choose(primary="astra"))
    c.ask(Chat(case_id=1, text="你怎么看？"))
    await until(lambda: c.provider.calls)
    await c.stop()
    assert not c.active and not c.busy and c.provider.cancelled == ["astra"]
    assert c.db.chat(1)[0]["role"] == "player"
    assert not c.db.chat(1, public=True)
    assert c.db.usage()["unknown"] == 1
    db.switch(NewCase(title="另一案"))
    await c.enable(choose(2))
    assert c.view(2)["messages"] == [] and c.view(2)["stats"]["main"] == 1
    with pytest.raises(Problem):
        c.ask(Chat(case_id=1, text="上一案"))
    with pytest.raises(Problem, match="等一句"):
        c.ask(Chat(case_id=2, text="空白"))
    event(db, "这次是手写补录。")
    c.ask(Chat(case_id=2, text="你看呢？"))
    await until(lambda: len(c.db.chat(2)) == 2)
    assert "手写补录" in str(c.provider.calls[-1]) and "怎么看" not in str(c.provider.calls[-1])


async def test_automatic_bridge_access_requires_explicit_opt_in(c, db):
    await c.enable(choose())
    event(db, source="bridge")
    c._ingest(time.monotonic())
    assert c.pace.pending is None and not c._observations()
    await c.enable(choose(bridge=True))
    assert len(c._observations()) == 1
    event(db, "我有新的证据。", source="bridge")
    c._ingest(time.monotonic())
    assert c.pace.pending.seq == 2
    await c.stop()
    await c.enable(choose())
    assert c.seq == 2 and not c._observations()
    assert not c.provider.calls


async def test_correction_while_thinking_drops_superseded_statement(c, db):
    event(db)
    gate = c.provider.delay("neon")
    await c.enable(choose())
    c.ask(Chat(case_id=1, text="这条证词怎么解释？"))
    await until(lambda: c.provider.calls)
    db.correct(Correction(target=1, text="更正成她进过门厅。"))
    gate.set()
    await until(lambda: not c.busy)
    assert len(c.db.chat(1)) == 1 and not c.overlay.shown
    assert c._observations()[0]["seq"] == 2
    assert "校对" in c.info


async def test_main_and_advisor_are_independent_and_early_main_wins(c, db):
    event(db, "我在八点去门厅。")
    event(db, "墙上的钟比标准时间慢了一个小时。")
    event(db, "我在九点去门厅。")
    gate = c.provider.delay("astra")
    c.provider.results["neon"] = Result("她两次说的时间不一样啊。", [1, 3], 230)
    c.provider.results["astra"] = Result("看看门厅那只慢了一小时的钟。", [2, 3], 120)
    await c.enable(choose(advisor="astra"))
    await c._speak(Beat(3, "clue", 9, "时间差", 1), c.generation)
    await until(lambda: len(c.provider.calls) == 2)
    assert c.view(1)["reviewing"] and not c.busy
    assert [m["provider"] for m in c.db.chat(1)] == ["neon"]
    assert "最近聊天" not in c.provider.calls[-1][1]
    gate.set()
    await until(lambda: not c.view(1)["reviewing"])
    assert [(m["mode"], m["provider"]) for m in c.db.chat(1)] == [
        ("clue", "neon"),
        ("review", "astra"),
    ]
    assert c.db.usage()["advisor"] == 1 and c.db.usage()["main"] == 1


async def test_advisor_only_adds_new_sources(c, db):
    event(db, "我九点没到过那里。")
    event(db)
    c.provider.results["astra"] = Result("再确认一下这个说法。", [2], 130)
    await c.enable(choose(advisor="astra"))
    await c._speak(Beat(2, "clue", 9, "差异", 1), c.generation)
    await until(lambda: not c.view(1)["reviewing"])
    assert [m["provider"] for m in c.db.chat(1)] == ["neon"]
    assert c.db.usage()["advisor"] == 1


async def test_advisor_limit_does_not_change_main_or_retry(c, db):
    c.provider.balances["astra"] = 1
    event(db)
    await c.enable(choose(advisor="astra"))
    await c._speak(Beat(1, "clue", 9, "复杂"), c.generation)
    await until(lambda: not c.view(1)["reviewing"])
    assert [e for e, _ in c.provider.calls] == ["neon"]
    assert c.active and "保留" in c.warning
    assert len(c.db.chat(1)) == 1


async def test_preflight_refuses_unavailable_and_rechecks_after_generation(c, db):
    event(db)
    c.provider.balances["neon"] = None
    await c.enable(choose())
    await until(lambda: not c.active)
    assert not c.provider.calls and "检查订阅" in c.info
    c.provider.balances["neon"] = 2
    await c.enable(choose())
    await until(lambda: not c.active)
    assert not c.provider.calls and "保留" in c.info
    c.provider.balances["neon"] = 70
    await c.check("neon")
    await c.enable(choose(per_hour=1))
    c.ask(Chat(case_id=1, text="可信吗？"))
    await until(lambda: len(c.db.chat(1)) == 2)
    await until(lambda: len(c.provider.checked) >= 4)
    c.ask(Chat(case_id=1, text="还有呢？"))
    await until(lambda: not c.active)
    assert "本小时" in c.info and len(c.provider.calls) == 1
    assert c.db.usage()["main"] == 1


async def test_stale_or_closed_ocr_never_sent(c, db):
    event(db, source="ocr", confidence=1)
    await c.enable(choose())
    await c._speak(Beat(1, "clue", 8, "游戏已关闭"), c.generation)
    assert c.late == 1
    event(db, "好耶！")
    for i in range(8):
        event(db, f"第{i}个镜头。")
    await c._speak(Beat(2, "moment", 5, "太迟了"), c.generation)
    assert c.late == 2 and not c.provider.calls


async def test_failed_forced_refresh_discards_a_recent_sample(c, db):
    event(db)
    await c.check("neon")
    assert c.view(1)["meters"]["neon"]["weekly"] == 88
    c.provider.balances["neon"] = None
    with pytest.raises(Problem, match="检查订阅"):
        await c.check("neon")
    assert "neon" not in c.view(1)["meters"]
    await c.enable(choose())
    await until(lambda: not c.active)
    assert not c.provider.calls and len(c.provider.checked) == 3


async def test_a_manual_question_outweighs_pending_auto(c, db):
    await c.enable(choose())
    gate = c.provider.delay("neon")
    event(db)
    await until(lambda: c.provider.calls)
    c.ask(Chat(case_id=1, text="这是怎么回事？"))
    gate.set()
    await until(lambda: len(c.db.chat(1)) >= 2)
    assert c.late == 1 and not c.db.chat(1, public=True)
    assert c.db.chat(1)[-1]["mode"] == "answer"


async def test_reveal_prevents_reopening(c, db):
    for who in ("player", "partner"):
        db.seal(Guess(suspect="未知", method="回放", motive="报时", confidence=30), who)
    db.reveal(Reveal(confirmed=True, truth="剧情已经公布。"))
    with pytest.raises(Problem, match="揭晓"):
        await c.enable(choose())
    assert not c.provider.checked


async def test_demo_never_runs_models_or_counts_against_real_usage(db):
    prepare_demo(db)
    c = Companion(db, demo=True, provider=Fake(), overlay=Captions())
    try:
        with pytest.raises(Problem):
            await c.check("astra")
        await c.enable(choose(2, primary="astra", advisor="neon"))
        await until(lambda: c.db.chat(2))
        assert c.db.chat(2)[0]["refs"] == [1, 2]
        c.ask(Chat(case_id=2, text="我猜是录音。"))
        await until(lambda: len(c.db.chat(2)) == 3)
        await c.enable(choose(2))
        assert not c.provider.checked and not c.provider.calls
        assert not c.db.usage()["main"] and not c.overlay.shown
        assert len(c.db.chat(2, public=True)) == 1
    finally:
        await c.stop()


@pytest.mark.skipif(os.name != "nt", reason="Local Chinese fonts and OCR require Windows")
async def test_synthetic_frames_through_ocr_trigger_and_caption(c, db, monkeypatch):
    from bench.recognition import frame
    from manosaba_mcp import capture
    from manosaba_mcp.overlay import card, card_width, placement, random_placement
    from manosaba_mcp.watcher import Watcher

    class Screens:
        image = frame("南星", ["我在礼堂看排练。"])

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, timeout):
            time.sleep(0.05)
            return time.monotonic(), self.image

    monkeypatch.setattr(capture, "game_window", lambda: True)
    monkeypatch.setattr(capture, "GameCapture", Screens)
    c.provider.results["neon"] = Result("那串钥匙是谁放回来的？", [2], 75)
    watcher = Watcher(db)
    try:
        await c.enable(choose())
        watcher.enable()
        await until(lambda: db.current()["counter"] == 1, timeout=15)
        assert not c.provider.calls
        Screens.image = frame("南星", ["奇怪，钥匙怎么又回来了？"])
        await until(lambda: c.overlay.shown, timeout=10)
        text, kind, refs, prefs = c.overlay.shown[0]
        assert refs == [2] and kind == "clue" and prefs.position == "random"
        w = card_width((-1920, 0, 0, 1080))
        image = card(w, text, kind, refs)
        rx, ry, zone = random_placement((-1920, 0, 0, 1080), image.size)
        assert zone in {"top_left", "top_center", "top_right", "mid_left", "mid_right"}
        assert -1920 < rx and rx + image.width < 0 and 0 < ry < ry + image.height < 660
        x, y, pw = placement((-1920, 0, 0, 1080), "right")
        assert pw == w and -1920 < x and x + image.width < 0 and 0 < y < y + image.height < 600
        assert len(c.provider.calls) == 1
        assert "钥匙怎么又回来了" in str(c.provider.calls[0][1])
        assert "此行不是对白" not in str(c.provider.calls)
    finally:
        await c.stop()
        await asyncio.to_thread(watcher.disable)
    assert not c.active and c.overlay.hidden > 0


def test_is_deep_turn_decision_matrix():
    single = Preferences(primary="helium", advisor=None, advisor_mode="route")
    review = Preferences(primary="helium", advisor="neon", advisor_mode="review")
    focused = Preferences(
        primary="helium",
        advisor="neon",
        advisor_mode="route",
        route_sensitivity="focused",
        route_questions=True,
    )
    active = focused.model_copy(update={"route_sensitivity": "active", "route_questions": False})

    peer_beat = Beat(5, "clue", 9, "矛盾", peer=2)
    high_clue = Beat(5, "clue", 7, "证词")
    turn_clue = Beat(5, "clue", 6, "转折")
    low_clue = Beat(5, "clue", 4, "时间")
    choice_moment = Beat(5, "moment", 6, "选择")
    remark = Beat(5, "remark", 1, "推进")
    answer = Beat(5, "answer", 1, "追问")

    for prefs in (single, review):
        for beat in (peer_beat, high_clue, turn_clue, low_clue, choice_moment, remark):
            assert not is_deep_turn(prefs, beat)
        assert not is_deep_turn(prefs, answer, question="为什么？")

    assert is_deep_turn(focused, peer_beat)
    assert is_deep_turn(focused, high_clue)
    assert not is_deep_turn(focused, turn_clue)
    assert not is_deep_turn(focused, low_clue)
    assert not is_deep_turn(focused, choice_moment)
    assert not is_deep_turn(focused, remark)
    assert is_deep_turn(focused, answer, question="怎么解释？")

    assert is_deep_turn(active, peer_beat)
    assert is_deep_turn(active, high_clue)
    assert is_deep_turn(active, turn_clue)
    assert not is_deep_turn(active, low_clue)
    assert not is_deep_turn(active, choice_moment)
    assert not is_deep_turn(active, answer, question="怎么解释？")


async def test_smart_routing_splits_daily_deep_and_questions_with_overlay_titles(
    c, db, monkeypatch
):
    monkeypatch.setattr("manosaba_mcp.companion.status", lambda ledger: {"state": "live"})
    event(db, "我在八点去过门厅。", speaker="阿穗")
    event(db, "哈哈，这个点心也太可爱了吧！！", speaker="小祁")
    event(db, "奇怪，这把钥匙怎么多了一道划痕。", speaker="老陈")
    event(db, "我八点根本没去过门厅。", speaker="阿穗", kind="testimony")
    c.provider.results["helium"] = Result("我也想吃点心，气氛一下松快了。", [2], 120, 40)
    c.provider.results["neon"] = Result("前后时间对不上啊，她刚说八点去过。", [1, 4], 260, 80)

    await c.enable(
        choose(
            primary="helium",
            advisor="neon",
            advisor_mode="route",
            route_sensitivity="focused",
            route_questions=True,
            helium_effort="low",
            neon_effort="high",
        )
    )
    # 1. Daily moment -> primary (helium), daily overlay title (no deep kwarg).
    await c._speak(Beat(2, "moment", 5, "有趣片刻"), c.generation)
    assert [e for e, _ in c.provider.calls] == ["helium"]
    assert c.overlay.shown_kwargs[-1] == {}
    assert c.view(1)["deep_count"] == 0 and c.db.usage()["main"] == 1
    assert c.db.usage()["advisor"] == 0

    # 2. Contradiction (beat.peer) -> deep partner (neon) answers directly, primary does NOT repeat.
    await c._speak(Beat(4, "clue", 9, "前后矛盾", peer=1), c.generation)
    assert [e for e, _ in c.provider.calls] == ["helium", "neon"]
    assert c.overlay.shown_kwargs[-1] == {"speaker": "豆子 · Neon", "deep": True}
    assert c.view(1)["deep_count"] == 1 and c.db.usage()["advisor"] == 1
    assert c.db.usage()["main"] == 1
    public = c.db.chat(1, public=True)
    assert [(m["mode"], m["provider"]) for m in public] == [("moment", "helium"), ("clue", "neon")]

    # 3. Focused mode keeps score=6 turn clue on primary; active mode routes it to deep partner.
    c.provider.results["helium"] = Result("这把钥匙的划痕有点古怪啊。", [3], 110, 20)
    await c._speak(Beat(3, "clue", 6, "转折"), c.generation)
    assert c.provider.calls[-1][0] == "helium"

    await c.enable(
        choose(
            primary="helium",
            advisor="astra",
            advisor_mode="route",
            route_sensitivity="active",
            route_questions=True,
        )
    )
    c.provider.results["astra"] = Result("划痕和新钥匙对不上，得留个心眼。", [3], 210, 60)
    await c._speak(Beat(3, "clue", 6, "转折"), c.generation)
    assert c.provider.calls[-1][0] == "astra"
    assert c.overlay.shown_kwargs[-1] == {"speaker": "豆子 · Astra", "deep": True}

    # 4. Player question routes to deep partner when route_questions=True, kept strictly private.
    c.provider.results["astra"] = Result("先核对八点门厅谁在场，别急着下结论。", [1, 4], 240, 70)
    c.ask(Chat(case_id=1, text="你觉得阿穗是不是在隐瞒什么？"))
    await until(lambda: not c.busy and any(m["mode"] == "answer" for m in c.db.chat(1)))
    assert c.provider.calls[-1][0] == "astra"
    assert c.db.chat(1)[-1]["mode"] == "answer" and c.db.chat(1)[-1]["provider"] == "astra"
    assert all(m["mode"] != "answer" for m in c.db.chat(1, public=True))
    assert "隐瞒" not in str(c.db.chat(1, public=True))
    assert c.overlay.shown_kwargs[-1] == {"speaker": "豆子 · Astra", "deep": True}

    # 5. With route_questions=False, player question goes to primary (helium).
    await c.enable(
        choose(
            primary="helium",
            advisor="astra",
            advisor_mode="route",
            route_questions=False,
        )
    )
    c.provider.results["helium"] = Result("我直觉这事还有隐情，先多听两句。", [4], 120, 30)
    c.ask(Chat(case_id=1, text="那现在听谁的？"))
    await until(lambda: not c.busy and c.db.chat(1)[-1]["provider"] == "helium")
    assert c.provider.calls[-1][0] == "helium"
    assert c.overlay.shown_kwargs[-1] == {}


async def test_deep_fallback_on_quota_or_unavailable_and_no_double_spend(c, db, monkeypatch):
    monkeypatch.setattr("manosaba_mcp.companion.status", lambda ledger: {"state": "live"})
    event(db, "证词说钟芯昨晚已经被拆走了。", kind="testimony")
    c.provider.results["helium"] = Result("钟芯都拆了，这声音肯定有蹊跷。", [1], 130, 30)

    # 1. Pre-dispatch BudgetStop (Astra balance too low) -> gentle quota notice + fallback to Helium.
    c.provider.balances["astra"] = 1
    await c.enable(
        choose(primary="helium", advisor="astra", advisor_mode="route", helium_effort="low")
    )
    await c._speak(Beat(1, "clue", 8, "关键证词"), c.generation)
    assert c.active
    assert [e for e, _ in c.provider.calls] == ["helium"]
    assert "保留最后的额度" in c.warning and "Helium · 低 接手" in c.warning
    assert "暂不可用" not in c.warning
    assert c.overlay.shown_kwargs[-1] == {}
    assert len(c.db.chat(1)) == 1 and c.db.chat(1)[0]["provider"] == "helium"
    assert c.db.chat(1)[0]["deep"] is False

    # 2. Pre-dispatch Problem (Astra quota check 503) -> fault notice + safe fallback to Helium.
    c.provider.calls.clear()
    c.provider.balances["astra"] = None
    c.check_time["astra"] = 0
    c.provider.results["helium"] = Result("这句证词先记着，回头对照时间线。", [1], 125, 25)
    await c._speak(Beat(1, "clue", 8, "关键证词"), c.generation)
    assert c.active and [e for e, _ in c.provider.calls] == ["helium"]
    assert "深度搭档暂不可用" in c.warning

    # 3. Pre-dispatch deep_per_hour cap -> gentle quota notice (not fault) + fallback to primary.
    c.provider.calls.clear()
    c.provider.balances["astra"] = 80
    c.check_time["astra"] = 0
    c.provider.results["astra"] = Result("先盯紧钟芯被拆的时间点。", [1], 200, 50)
    await c.enable(
        choose(
            primary="helium",
            advisor="astra",
            advisor_mode="route",
            deep_per_hour=1,
            helium_effort="low",
        )
    )
    await c._speak(Beat(1, "clue", 8, "第一次深度"), c.generation)
    assert c.provider.calls[-1][0] == "astra" and c.warning == ""
    c.provider.results["helium"] = Result("这回换我接话，钟声来源太可疑了。", [1], 115, 20)
    await c._speak(Beat(1, "clue", 8, "第二次超限"), c.generation)
    assert c.active and c.provider.calls[-1][0] == "helium"
    assert "本小时深度推理次数已用完" in c.warning and "暂不可用" not in c.warning

    # 4. Post-dispatch failure on automatic beat -> skips without double-spending primary!
    c.provider.calls.clear()
    c.provider.results["astra"] = Problem("Astra · 中 没有返回完整短评，已跳过，未重复请求。", 503)
    await c.enable(
        choose(
            primary="helium",
            advisor="astra",
            advisor_mode="route",
            deep_per_hour=5,
            helium_effort="low",
        )
    )
    before_main = c.db.usage()["main"]
    await c._speak(Beat(1, "clue", 8, "自动深度失败"), c.generation)
    assert c.active and [e for e, _ in c.provider.calls] == ["astra"]
    assert c.db.usage()["main"] == before_main
    assert "避免重复消耗" in c.warning

    # 5. Failed private questions are never forwarded without a specific player action.
    c.provider.calls.clear()
    c.provider.results["helium"] = Result("先别慌，我也觉得钟声是录音放出来的。", [1], 140, 30)
    c.ask(Chat(case_id=1, text="钟声会不会是录音？"))
    await until(lambda: c.view(1)["resend"])
    retry = c.view(1)["resend"]
    assert [e for e, _ in c.provider.calls] == ["astra"]
    assert c.view(1)["deep_state"] == "paused"
    assert "未转交主聊" in c.warning
    c.resend(Resend(case_id=1, **retry))
    with pytest.raises(Problem):
        c.resend(Resend(case_id=1, **retry))
    await until(lambda: not c.busy and c.db.chat(1)[-1]["mode"] == "answer")
    assert [e for e, _ in c.provider.calls] == ["astra", "helium"]
    assert "最近聊天" not in c.provider.calls[-1][1]
    assert c.db.chat(1)[-1]["provider"] == "helium"
    assert not c.warning and c.view(1)["resend"] is None

    # 6. Pre-dispatch deep fallback where primary chooses silence must NOT falsely claim "已由 ... 接手".
    c.provider.calls.clear()
    c.provider.balances["astra"] = 1
    c.check_time["astra"] = 0
    await c.enable(choose(primary="helium", advisor="astra", advisor_mode="route"))
    c.provider.results["helium"] = Result("-", [1], 80, 10)
    await c._speak(Beat(1, "clue", 8, "主聊沉默"), c.generation)
    assert c.active and c.provider.calls[-1][0] == "helium"
    assert (
        "未能由深度搭档回应" in c.warning
        and "已由" not in c.warning
        and "暂不可用" not in c.warning
    )


async def test_deep_flag_persists_across_preference_switches_and_speed_stats_are_separate(
    c, db, monkeypatch
):
    monkeypatch.setattr("manosaba_mcp.companion.status", lambda ledger: {"state": "live"})
    event(db, "八点时我在门厅。", speaker="阿穗")
    event(db, "哈哈，这个点心真香！", speaker="小祁")
    event(db, "我八点没在门厅。", speaker="阿穗", kind="testimony")

    # 1. Start in single-model Neon mode -> Neon posts a non-deep daily clue (deep=False).
    c.provider.results["neon"] = Result("先记下八点门厅这条说法。", [1], 120, 30)
    await c.enable(choose(primary="neon", advisor=None))
    await c._speak(Beat(1, "clue", 7, "单模型普通记录"), c.generation)
    assert c.db.chat(1)[-1]["provider"] == "neon" and c.db.chat(1)[-1]["deep"] is False

    # 2. Switch to Helium + Neon routing -> daily turn (fast) + deep turn (slow >6s).
    c.provider.results["helium"] = Result("点心听着就让人嘴馋！", [2], 100, 20)
    c.provider.results["neon"] = Result("她刚说八点在门厅，现在又否认了。", [1, 3], 240, 60)
    await c.enable(
        choose(
            primary="helium",
            advisor="neon",
            advisor_mode="route",
            helium_effort="low",
            neon_effort="high",
        )
    )
    await c._speak(Beat(2, "moment", 5, "日常吐槽"), c.generation)
    c.frame_starts[3] = time.monotonic() - 6.8
    await c._speak(Beat(3, "clue", 9, "前后矛盾", peer=1), c.generation)

    # Daily speed stats only count daily turns; slow deep turn does NOT degrade 5s daily rate.
    v = c.view(1)
    assert v["automatic"] == 1 and v["on_time"] == 1
    assert v["deep_count"] == 1 and v["deep_avg_ms"] >= 6800
    assert [(m["provider"], m["deep"]) for m in c.db.chat(1)] == [
        ("neon", False),
        ("helium", False),
        ("neon", True),
    ]

    # 3. Switch back to single-model Helium -> historical Neon deep flag remains True, old Neon stays False.
    await c.enable(choose(primary="helium", advisor=None))
    assert [(m["provider"], m["deep"]) for m in c.db.chat(1)] == [
        ("neon", False),
        ("helium", False),
        ("neon", True),
    ]


async def test_shared_bucket_exhaustion_stops_cleanly_without_loop(c, db):
    event(db, "证词说门锁从里面反锁了。", kind="testimony")
    await c.enable(choose(primary="helium", advisor="neon", advisor_mode="route", neon_week=10))
    await until(lambda: "neon" in c.quota)
    # Trigger weekly guard on shared Gemini bucket ("neon").
    c.db.begin_request(1, c.prefs, "neon", True, Quota(80, int(time.time()) + 86400, 80))
    c.provider.balances["neon"] = 69
    c.check_time["neon"] = 0
    c.ask(Chat(case_id=1, text="门锁是怎么反锁的？"))
    await until(lambda: not c.active)
    assert not c.provider.calls and "保护线" in c.info
    # When shared bucket stops both deep and primary, stale fallback warning must be cleared.
    assert c.warning == ""


async def test_shared_quota_probe_shielded_from_review_cancel(c, db):
    event(db, "九点门厅响了钟。")
    event(db, "十点门厅又响了钟。")
    await c.enable(choose(primary="helium", advisor="neon", advisor_mode="review"))
    await until(lambda: "neon" in c.quota)
    # Invalidate cached quota and block the next shared probe.
    c.check_time["neon"] = 0
    gate = c.provider.delay_quota("neon")
    t1 = asyncio.create_task(c.meter("neon"))
    t2 = asyncio.create_task(c.meter("helium"))
    await asyncio.sleep(0.02)
    # Cancelling one waiter must NOT cancel the shared underlying probe.
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1
    gate.set()
    quota = await t2
    assert quota.weekly == 88


async def test_failed_private_question_and_prior_chat_do_not_follow_a_new_partner(c, db):
    event(db)
    prefs = {"primary": "helium", "advisor": "astra", "advisor_mode": "route"}
    await c.enable(choose(**prefs))
    c.ask(Chat(case_id=1, text="只给深度看的第一条"))
    await until(lambda: len(c.db.chat(1)) == 2)
    c.provider.results["astra"] = Problem("测试断线", 503)
    c.ask(Chat(case_id=1, text="只给深度看的第二条"))
    await until(lambda: c.retry is not None)
    assert "只给深度看的第一条" in str(c.provider.calls[1])
    assert [k for k, _ in c.provider.calls] == ["astra", "astra"]
    retry = c.view(1)["resend"]
    assert retry["target"] == "helium"
    with pytest.raises(Problem):
        c.resend(Resend(case_id=1, message_id=retry["message_id"], target="neon"))
    await c.enable(choose(**prefs, route_questions=False))
    with pytest.raises(Problem):
        c.resend(Resend(case_id=1, **retry))
    with pytest.raises(Problem, match="搭档已切换"):
        c.ask(Chat(case_id=1, text="旧面板的留言", target="astra"))
    assert all(m["text"] != "旧面板的留言" for m in c.db.chat(1))
    c.ask(Chat(case_id=1, text="另一个话题"))
    await until(lambda: len(c.provider.calls) == 3)
    assert c.provider.calls[-1][0] == "helium"
    assert "只给深度" not in str(c.provider.calls[-1])
    assert not c.db.chat(1, public=True)


async def test_failed_deep_role_is_paused_independently(c, db):
    event(db, kind="testimony")
    await c.enable(choose(primary="helium", advisor="astra", advisor_mode="route"))
    c.provider.results["astra"] = Problem("模拟生成失败", 503)
    deep = Beat(1, "clue", 8, "证词")
    await c._speak(deep, c.generation)
    await c._speak(Beat(1, "moment", 5, "日常"), c.generation)
    assert c.deep_errors == 1
    await c._speak(deep, c.generation)
    assert c.view(1)["deep_state"] == "paused" and not c._deep_ready()
    await c._speak(deep, c.generation)
    assert [k for k, _ in c.provider.calls] == ["astra", "helium", "astra", "helium"]
    assert c.db.usage()["advisor"] == 2
    assert "留在本机" in c._quick_reply_context()["hint"]
    c.ask(Chat(case_id=1, text="暂停期间的私聊", target="local"))
    await until(lambda: c.retry is not None)
    assert len(c.provider.calls) == 4
    await c.enable(choose(primary="helium", advisor="astra", advisor_mode="route"))
    assert c.deep_errors == 0
    with pytest.raises(Problem, match="未发送"):
        c.ask(Chat(case_id=1, text="只想留在本机", target="local"))
    del c.provider.results["astra"]
    await c._speak(deep, c.generation)
    assert c.provider.calls[-1][0] == "astra"


@pytest.mark.parametrize("remaining", [0, 2, None])
async def test_latest_balance_wins_while_waiting_for_slot(c, db, remaining, monkeypatch):
    from manosaba_mcp.live import Standby

    event(db)
    fake = c.provider
    slot = Standby()
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait_ready(engine, **kwargs):
        if engine == "astra":
            entered.set()
            await release.wait()

    async def generate(engine, text, **kwargs):
        return await fake.generate(engine, text)

    monkeypatch.setattr(slot, "check_quota", fake.check_quota)
    monkeypatch.setattr(slot, "prepare", lambda *a, **kw: asyncio.create_task(asyncio.sleep(0)))
    monkeypatch.setattr(slot, "ready", lambda *a, **kw: True)
    monkeypatch.setattr(slot, "wait_ready", wait_ready)
    monkeypatch.setattr(slot, "generate", generate)
    c.provider = slot
    await c.enable(choose(primary="helium", advisor="astra", advisor_mode="route"))
    c.ask(Chat(case_id=1, text="只问深度搭档"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    assert c.quota["astra"].weekly == 70
    fake.balances["astra"] = remaining
    if remaining is None:
        with pytest.raises(Problem):
            await c.check("astra")
    else:
        await c.check("astra")
    release.set()
    await until(lambda: c.retry is not None)
    assert not fake.calls and not c._deep_ready()
    assert c.db.usage()["advisor"] == c.db.usage()["main"] == 0


async def test_probe_started_before_spend_is_not_reused_after_spend(c, db, monkeypatch):
    event(db)
    await c.enable(choose(primary="helium"))
    gate = c.provider.delay("helium")
    c.ask(Chat(case_id=1, text="第一个问题"))
    await until(lambda: len(c.provider.calls) == 1)
    checks = []
    refresh = asyncio.Event()

    async def probe(bucket):
        checks.append(bucket)
        value = 80 if len(checks) == 1 else 0
        await refresh.wait()
        return Quota(value, int(time.time()) + 86400)

    monkeypatch.setattr(c.provider, "check_quota", probe)
    checking = asyncio.create_task(c.check("neon"))
    await until(lambda: checks)
    gate.set()
    await until(lambda: not c.asking)
    refresh.set()
    assert (await checking)["weekly"] == 0
    assert checks == ["neon", "neon"]
    c.ask(Chat(case_id=1, text="不能再发了"))
    await until(lambda: not c.active)
    assert len(c.provider.calls) == 1
    assert c.db.usage()["main"] == 1


async def test_demo_mode_routing_never_calls_models_and_tracks_deep_count(db):
    prepare_demo(db)
    c = Companion(db, demo=True, provider=Fake(), overlay=Captions())
    try:
        await c.enable(
            choose(
                2,
                primary="helium",
                advisor="neon",
                advisor_mode="route",
                helium_effort="low",
                neon_effort="high",
            )
        )
        await until(lambda: len(c.db.chat(2)) == 1)
        assert c.view(2)["deep_count"] == 1 and c.view(2)["deep_avg_ms"] == 650
        assert c.db.chat(2)[0]["provider"] == "demo" and c.db.chat(2)[0]["deep"] is True
        assert "模拟 Neon · 高" in c.info
        c.ask(Chat(case_id=2, text="钟声会不会是磁带？"))
        await until(lambda: len(c.db.chat(2)) == 3)
        assert c.db.chat(2)[-1]["provider"] == "demo" and c.db.chat(2)[-1]["deep"] is True
        assert c.view(2)["deep_count"] == 2 and c.view(2)["deep_avg_ms"] == 650
        assert not c.provider.checked and not c.provider.calls and not c.overlay.shown
    finally:
        await c.stop()


def test_overlay_card_daily_vs_deep_and_narrow_widths():
    from manosaba_mcp.overlay import card

    long_text = (
        "等等，钟芯昨天就被拆走了，可她坚持说九点在门厅听见九声钟响，"
        "再加上放映清单里九点正好有一场没有签名的音响测试，这两条线索叠在一起简直太蹊跷了，得把磁带钥匙查清楚。"
    )
    for width in (240, 320, 490, 800):
        daily = card(width, long_text, "clue", [12345, 67890])
        deep = card(width, long_text, "clue", [12345, 67890], speaker="豆子 · Neon", deep=True)
        assert daily.width == deep.width == width
        assert daily.height == deep.height > 80
        # Left accent bar distinguishes daily crimson (#a55349) from deep teal (#4b8776).
        bar_x = max(1, round(6 * min(2, max(0.75, width / 490))))
        mid_y = daily.height // 2
        dr, dg, db_ch = daily.getpixel((bar_x, mid_y))
        tr, tg, tb_ch = deep.getpixel((bar_x, mid_y))
        assert dr > db_ch and tg > tr and (dr, dg, db_ch) != (tr, tg, tb_ch)
        # Also test long custom speaker label truncation without throwing.
        trimmed = card(width, "短评。", "answer", [1], speaker="豆子 · 极长搭档名称测试", deep=True)
        assert trimmed.width == width


def test_overlay_polls_missing_window_handles_close_and_narrow_hide(monkeypatch):
    import sys
    import threading
    import types

    from manosaba_mcp import capture, overlay

    target = capture.GameWindow(hwnd=100, pid=1, title="manosaba")
    state = {"found": False, "alive": True, "fg": 100, "rect": (0, 0, 1280, 720), "boom": False}
    events = []

    class FakeCard:
        def __init__(self):
            self.window = 200

        def show(self, x, y, img):
            events.append(("show", x, y, img))

        def hide(self):
            events.append(("hide",))

        def ensure_top(self, target_hwnd):
            events.append(("ensure_top", target_hwnd))

        def close(self):
            events.append(("close",))

    def client_to_screen(_h, pt):
        if state["boom"]:
            state["alive"] = False
            raise RuntimeError("window vanished")
        return pt

    fake_gui = types.SimpleNamespace(
        IsWindow=lambda h: state["alive"] and h == 100,
        GetForegroundWindow=lambda: state["fg"],
        GetClientRect=lambda _h: state["rect"],
        ClientToScreen=client_to_screen,
        PumpWaitingMessages=lambda: None,
    )
    ticks = {"n": 0}
    stop = threading.Event()
    orig_wait = stop.wait

    def step_wait(_timeout):
        ticks["n"] += 1
        if ticks["n"] == 1:
            state["found"] = True  # game window appears after initial None
        elif ticks["n"] == 2:
            state["rect"] = (0, 0, 200, 150)  # window shrinks below 240px -> must hide
        elif ticks["n"] == 3:
            state["rect"] = (0, 0, 1280, 720)  # restored -> shows again
        elif ticks["n"] == 4:
            state["boom"] = True  # window vanishes mid-ClientToScreen -> must not set self.error
        elif ticks["n"] >= 5:
            stop.set()
        return orig_wait(0)

    stop.wait = step_wait
    monkeypatch.setitem(sys.modules, "win32gui", fake_gui)
    monkeypatch.setattr(capture, "game_window", lambda: target if state["found"] else None)
    monkeypatch.setattr(capture, "still_available", lambda _t: state["alive"])
    monkeypatch.setattr(overlay, "NativeCard", FakeCard)
    monkeypatch.setattr(
        overlay,
        "render_overlay",
        lambda w, text, kind, refs, speaker=None, deep=False, **_kw: (w, speaker, deep),
    )

    ov = overlay.Overlay()
    ov.cancel = stop
    ov._run(
        stop,
        "深度分析",
        "clue",
        [1, 2],
        Preferences(position="right", seconds=10, typewriter=False),
        speaker="豆子 · Astra",
        deep=True,
    )
    assert ov.error == ""
    shown = [ev for ev in events if ev[0] == "show"]
    assert len(shown) == 2 and shown[0][3][1:] == ("豆子 · Astra", True)
    assert events.count(("hide",)) >= 2
    assert events[-1] == ("close",)


def test_native_card_gdi_cleanup_rollback_and_deep_z_order(monkeypatch):
    import ctypes
    import sys
    import types

    from PIL import Image

    from manosaba_mcp import overlay

    calls = []
    ex_style = {"val": 0x8}  # WS_EX_TOPMOST
    chain = [1000 + i for i in range(60)] + [777]  # target is 61 windows above (>32 old limit)

    def get_window(hwnd, _cmd):
        if hwnd == 999:
            return chain[0]
        idx = chain.index(hwnd)
        return chain[idx + 1] if idx + 1 < len(chain) else 0

    fake_con = types.SimpleNamespace(
        WS_EX_TOPMOST=0x8,
        WS_EX_TOOLWINDOW=0x80,
        WS_EX_TRANSPARENT=0x20,
        WS_EX_LAYERED=0x80000,
        WS_POPUP=0x80000000,
        SWP_NOACTIVATE=0x10,
        SWP_SHOWWINDOW=0x40,
        SWP_NOMOVE=0x2,
        SWP_NOSIZE=0x1,
        HWND_TOPMOST=-1,
        GWL_EXSTYLE=-20,
        GW_HWNDPREV=3,
    )
    state = {"fail_create": True, "ulw_ok": 1}

    class _Fn:
        def __init__(self, impl):
            self.impl = impl
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.impl(*args)

    def fake_create_dib(_dc, _bmi, _usage, ppv_bits, _sec, _off):
        # Write a non-null fake pointer address into ppv_bits.
        ppv_bits._obj.value = 0x12345678
        calls.append(("create_dib", 301))
        return 301

    def fake_ulw(hwnd, _hdc_dst, _ppt_dst, _psize, _hdc_src, _ppt_src, _cr, pblend, flags):
        blend = pblend._obj
        calls.append(("ulw", hwnd, blend.SourceConstantAlpha, blend.AlphaFormat, flags))
        return state["ulw_ok"]

    fake_user32 = types.SimpleNamespace(
        GetDC=_Fn(lambda _h: (calls.append(("get_dc", 101)), 101)[1]),
        ReleaseDC=_Fn(lambda _h, dc: (calls.append(("release_dc", dc)), 1)[1]),
        UpdateLayeredWindow=_Fn(fake_ulw),
    )
    fake_gdi32 = types.SimpleNamespace(
        CreateCompatibleDC=_Fn(lambda _dc: (calls.append(("create_dc", 201)), 201)[1]),
        DeleteDC=_Fn(lambda dc: (calls.append(("delete_dc", dc)), 1)[1]),
        CreateDIBSection=_Fn(fake_create_dib),
        SelectObject=_Fn(lambda dc, obj: (calls.append(("select_obj", dc, obj)), 401)[1]),
        DeleteObject=_Fn(lambda obj: (calls.append(("delete_obj", obj)), 1)[1]),
    )
    fake_gui = types.SimpleNamespace(
        WNDCLASS=lambda: types.SimpleNamespace(),
        RegisterClass=lambda cls: calls.append(("register", cls.lpszClassName)),
        UnregisterClass=lambda name, _inst: calls.append(("unregister", name)),
        CreateWindowEx=lambda *args: (
            (_ for _ in ()).throw(RuntimeError("create failed")) if state["fail_create"] else 999
        ),
        SetWindowPos=lambda hwnd, insert_after, *_args: calls.append(("pos", hwnd, insert_after)),
        PumpWaitingMessages=lambda: None,
        IsWindowVisible=lambda _w: True,
        GetWindowLong=lambda _w, _idx: ex_style["val"],
        GetWindow=get_window,
        DestroyWindow=lambda w: calls.append(("destroy", w)),
    )
    fake_api = types.SimpleNamespace(GetModuleHandle=lambda _x: 1)
    monkeypatch.setitem(sys.modules, "win32con", fake_con)
    monkeypatch.setitem(sys.modules, "win32gui", fake_gui)
    monkeypatch.setitem(sys.modules, "win32api", fake_api)
    monkeypatch.setattr(
        ctypes, "WinDLL", lambda name, **_kw: fake_user32 if name == "user32" else fake_gdi32
    )
    monkeypatch.setattr(ctypes, "memmove", lambda dst, src, n: calls.append(("memmove", dst, n)))

    # 1. Init failure rolls back RegisterClass.
    with pytest.raises(RuntimeError, match="create failed"):
        overlay.NativeCard()
    assert any(c[0] == "unregister" for c in calls)

    # 2. Successful UpdateLayeredWindow uses AC_SRC_ALPHA=1, ULW_ALPHA=2, custom alpha, and frees all 4 GDI objects.
    calls.clear()
    state["fail_create"] = False
    nc = overlay.NativeCard()
    img = Image.new("RGBA", (300, 120), (36, 38, 43, 200))
    nc.show(10, 20, img, alpha=128)
    assert ("ulw", 999, 128, 1, 2) in calls
    assert ("select_obj", 201, 401) in calls
    assert ("delete_obj", 301) in calls
    assert ("delete_dc", 201) in calls
    assert ("release_dc", 101) in calls

    # 3. Failing UpdateLayeredWindow MUST still release all 4 GDI resources (zero GDI leak!).
    calls.clear()
    state["ulw_ok"] = 0
    with pytest.raises(OSError, match="UpdateLayeredWindow"):
        nc.show(10, 20, img, alpha=255)
    assert ("select_obj", 201, 401) in calls
    assert ("delete_obj", 301) in calls
    assert ("delete_dc", 201) in calls
    assert ("release_dc", 101) in calls

    # 4. ensure_top walks >32 windows and checks WS_EX_TOPMOST.
    calls.clear()
    nc.ensure_top(777)
    assert ("pos", 999, -1) in calls

    calls.clear()
    ex_style["val"] = 0
    nc.ensure_top(888)
    assert ("pos", 999, -1) in calls

    nc.close()
    assert ("destroy", 999) in calls and nc.window is None and nc._last_bgra is None


def test_random_placement_avoids_dialogue_and_face_and_no_immediate_repeat():
    import random

    from manosaba_mcp.ocr import viewport
    from manosaba_mcp.overlay import card_width, random_placement

    rng = random.Random(2026)
    test_bounds = [
        (0, 0, 1920, 1080),
        (0, 0, 2560, 1440),
        (0, 0, 2560, 1080),  # ultrawide letterboxed
        (-1920, 0, 0, 1080),  # negative multi-monitor coordinates
    ]
    for bounds in test_bounds:
        left, top, right, bottom = bounds
        vx, vy, vr, vb = viewport(right - left, bottom - top)
        gx, gy, gw, gh = left + vx, top + vy, vr - vx, vb - vy
        w = card_width(bounds)
        h = round(gh * 0.14)
        last_zone = None
        seen_zones = set()
        for _ in range(30):
            x, y, zone = random_placement(
                bounds,
                (w, h),
                avoid=[(0.13, 0.635, 0.48, 0.79), (0.205, 0.793, 0.83, 0.972)],
                last_zone=last_zone,
                rng=rng,
            )
            assert zone != last_zone
            last_zone = zone
            seen_zones.add(zone)
            # Strictly inside 16:9 viewport bounds (including negative monitor coords).
            assert gx <= x and x + w <= gx + gw
            assert gy <= y and y + h <= gy + gh
            # Clears bottom dialogue/name area (y_limit <= 0.61).
            assert y + h <= gy + round(gh * 0.61)
            # Clears center face box (x in [0.34, 0.66], y in [0.20, 0.65]).
            face_x0, face_x1 = gx + round(gw * 0.34), gx + round(gw * 0.66)
            face_y0, face_y1 = gy + round(gh * 0.20), gy + round(gh * 0.65)
            overlaps_face = not (
                x + w <= face_x0 or x >= face_x1 or y + h <= face_y0 or y >= face_y1
            )
            assert not overlaps_face
        assert len(seen_zones) >= 3


def test_transparent_and_card_rgba_typewriter_size_invariant_and_premultiply():
    from PIL import Image

    from manosaba_mcp.overlay import (
        CHAR_DELAY,
        PUNCT_DELAY,
        char_delay,
        premultiply_bgra,
        render_overlay,
    )

    text = "等等，钟芯昨天就被拆走了！九点的钟声从哪来？"
    for style in ("transparent", "card"):
        full = render_overlay(
            490, text, "clue", [1, 2], speaker="豆子 · Neon", deep=True, style=style
        )
        assert full.mode == "RGBA"
        # Corners are truly transparent (alpha=0) for both transparent typography and anti-aliased rounded card.
        assert full.getpixel((0, 0))[3] == 0
        if style == "transparent":
            # Empty interior margin below header/beside short text stays transparent (no opaque box!).
            short = render_overlay(490, "嗨。", "moment", [1], style="transparent")
            assert short.getpixel((460, short.height - 8))[3] == 0
        # Typewriter frames keep exact final canvas size (zero window jitter!) and reveal progressively.
        f1 = render_overlay(
            490,
            text,
            "clue",
            [1, 2],
            speaker="豆子 · Neon",
            deep=True,
            style=style,
            visible_chars=1,
        )
        f8 = render_overlay(
            490,
            text,
            "clue",
            [1, 2],
            speaker="豆子 · Neon",
            deep=True,
            style=style,
            visible_chars=8,
        )
        assert f1.size == f8.size == full.size
        assert f1.tobytes() != f8.tobytes() != full.tobytes()

    assert char_delay("，") == PUNCT_DELAY > CHAR_DELAY == char_delay("钟")
    # Premultiply BGRA verifies exact channel order and alpha premultiplication.
    sample = Image.new("RGBA", (1, 1), (200, 100, 50, 128))
    b, g, r, a = premultiply_bgra(sample)
    assert (b, g, r, a) == (25, 50, 100, 128)


def test_overlay_2x_ssaa_font_stack_clarity_and_render_budget():
    from manosaba_mcp.overlay import _SSAA, _font_path, _prepare_layout, render_overlay

    assert _SSAA == 2
    if os.name == "nt":
        assert _font_path(False) is not None and _font_path(True) is not None

    text = "等等，钟芯昨天就被拆走了，那九点那九声钟响肯定另有来源，得查音响测试记录。"
    for width in (240, 320, 490, 800):
        lay = _prepare_layout(width, text, "clue", [12, 34], "豆子 · Neon", True)
        expected_size = (lay["w"], lay["h"])
        for style in ("transparent", "card"):
            for vis in (1, 6, 15, None):
                img = render_overlay(
                    width,
                    text,
                    "clue",
                    [12, 34],
                    speaker="豆子 · Neon",
                    deep=True,
                    style=style,
                    visible_chars=vis,
                )
                assert img.mode == "RGBA" and img.size == expected_size
                assert img.getpixel((0, 0))[3] == 0

    # Transparent header is compact left-aligned (top-right corner remains clear alpha=0).
    compact = render_overlay(490, "短评。", "moment", [12], style="transparent")
    assert compact.getpixel((compact.width - 10, 22))[3] == 0
    # Extreme narrow width + long speaker name renders cleanly without error.
    narrow_long = render_overlay(
        240,
        "短评。",
        "clue",
        [123, 456],
        speaker="豆子 · 超长搭档名称测试",
        deep=True,
        style="transparent",
    )
    assert narrow_long.width == 240

    # Single-frame 2x SSAA render stays well within real-time typewriter budget.
    render_overlay(480, text, "clue", [1, 2], speaker="豆子 · Neon", deep=True, style="transparent")
    t0 = time.perf_counter()
    for _ in range(8):
        render_overlay(
            480, text, "clue", [1, 2], speaker="豆子 · Neon", deep=True, style="transparent"
        )
    avg_trans_ms = (time.perf_counter() - t0) * 1000 / 8
    t1 = time.perf_counter()
    for _ in range(8):
        render_overlay(480, text, "clue", [1, 2], speaker="豆子 · Neon", deep=True, style="card")
    avg_card_ms = (time.perf_counter() - t1) * 1000 / 8
    assert avg_trans_ms < 120 and avg_card_ms < 80


def test_overlay_run_typewriter_and_fadeout_sequence(monkeypatch):
    import sys
    import threading
    import types

    from manosaba_mcp import capture, overlay

    target = capture.GameWindow(hwnd=100, pid=1, title="manosaba")
    clock = {"now": 100.0}
    frames = []

    class FakeCard:
        def __init__(self):
            self.window = 200

        def show(self, x, y, img, alpha=255):
            frames.append((x, y, img, alpha))

        def hide(self):
            pass

        def ensure_top(self, _target_hwnd):
            pass

        def close(self):
            frames.append(("close",))

    fake_gui = types.SimpleNamespace(
        IsWindow=lambda h: h == 100,
        GetForegroundWindow=lambda: 100,
        GetClientRect=lambda _h: (0, 0, 1920, 1080),
        ClientToScreen=lambda _h, pt: pt,
        PumpWaitingMessages=lambda: None,
    )
    stop = threading.Event()
    orig_wait = stop.wait

    def step_wait(dt):
        # Advance clock realistically by each requested sleep step through typing, stay, and 0.35s fade-out.
        clock["now"] += dt
        if clock["now"] > 120.0:
            stop.set()
        return orig_wait(0)

    stop.wait = step_wait
    monkeypatch.setitem(sys.modules, "win32gui", fake_gui)
    monkeypatch.setattr(capture, "game_window", lambda: target)
    monkeypatch.setattr(capture, "still_available", lambda _t: True)
    monkeypatch.setattr(overlay, "NativeCard", FakeCard)
    monkeypatch.setattr(overlay.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        overlay,
        "render_overlay",
        lambda w, text, kind, refs, **kw: (w, kw.get("style"), kw.get("visible_chars")),
    )

    ov = overlay.Overlay()
    ov.cancel = stop
    ov._run(
        stop,
        "咦，钟声响了！",
        "moment",
        [1],
        Preferences(position="random", overlay_style="transparent", typewriter=True, seconds=5),
    )
    assert ov.error == ""
    assert frames[-1] == ("close",)
    draws = [f for f in frames if len(f) == 4]
    # Position stays locked across all typewriter + fade frames (zero jitter!).
    positions = {(x, y) for x, y, _, _ in draws}
    assert len(positions) == 1
    # First frame starts at 1 visible char, progresses to full (visible_chars=None), then fades out (alpha < 255).
    vis_seq = [img[2] for _, _, img, _ in draws]
    assert vis_seq[0] == 1 and None in vis_seq
    fade_alphas = [alpha for _, _, img, alpha in draws if img[2] is None and alpha < 255]
    assert fade_alphas and all(0 <= a < 255 for a in fade_alphas)
    assert fade_alphas == sorted(fade_alphas, reverse=True)


def test_even_long_typewriter_replies_have_a_bounded_schedule():
    from manosaba_mcp.overlay import MAX_TYPING_SECONDS, _typing_scale, char_delay

    for text in ["怎么回事？", "天哪，怎么会这样？" * 14, "！？" * 70]:
        scale = _typing_scale(text)
        assert 0 < scale <= 1
        assert sum(char_delay(x) for x in text[:-1]) * scale <= MAX_TYPING_SECONDS + 1e-6
    assert _typing_scale("哦。") == 1
