"""Offline tests for hotkey normalization, foreground-gated HotkeyGate, and QuickReply."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from manosaba_mcp.companion import Companion
from manosaba_mcp.companion_store import Preferences, Start
from manosaba_mcp.models import Observation
from manosaba_mcp.quick_reply import (
    MOD_ALT,
    MOD_CONTROL,
    MOD_SHIFT,
    HotkeyGate,
    normalize_hotkey,
    parse_hotkey,
)
from manosaba_mcp.store import Problem
from manosaba_mcp.subscriptions import Quota, Result


@pytest.mark.parametrize(
    ("raw", "canonical", "expected"),
    [
        ("", "", None),
        ("   ", "", None),
        ("b", "B", (0, ord("B"))),
        ("t", "T", (0, ord("T"))),
        ("f8", "F8", (0, 0x77)),
        ("alt + r", "Alt+R", (MOD_ALT, ord("R"))),
        ("shift+ctrl+r", "Ctrl+Shift+R", (MOD_CONTROL | MOD_SHIFT, ord("R"))),
        ("`", "`", (0, 0xC0)),
        ("ins", "Insert", (0, 0x2D)),
    ],
)
def test_hotkey_normalize_and_parse(raw, canonical, expected):
    assert normalize_hotkey(raw) == canonical
    assert parse_hotkey(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "Enter",
        "Return",
        "Space",
        "Esc",
        "Escape",
        "Tab",
        "Backspace",
        "Delete",
        "Alt+F4",
        "Alt+Tab",
        "Ctrl+Enter",
        "Ctrl+Space",
        "Ctrl+Alt",
        "A+B",
        "Ctrl+Ctrl+B",
        "+B",
        "B+",
        "UnknownKey",
    ],
)
def test_hotkey_rejects_conflicting_or_invalid_specs(bad):
    with pytest.raises(ValueError):
        normalize_hotkey(bad)


def test_hotkey_gate_arms_only_when_game_foreground_and_dialog_closed():
    gate = HotkeyGate()
    log = []
    allow_register = {"ok": True}

    def reg(mods, vk):
        log.append(("reg", mods, vk))
        return allow_register["ok"]

    def unreg():
        log.append(("unreg",))

    spec_b = parse_hotkey("B")
    spec_f8 = parse_hotkey("F8")

    # 1. Inactive or unfocused -> never registers.
    assert not gate.reconcile(
        active=False,
        spec=spec_b,
        dialog_open=False,
        game_foreground=True,
        register=reg,
        unregister=unreg,
    )
    assert not gate.reconcile(
        active=True,
        spec=spec_b,
        dialog_open=False,
        game_foreground=False,
        register=reg,
        unregister=unreg,
    )
    assert log == []

    # 2. Active + game foreground + dialog closed -> registers once.
    assert gate.reconcile(
        active=True,
        spec=spec_b,
        dialog_open=False,
        game_foreground=True,
        register=reg,
        unregister=unreg,
    )
    assert gate.armed and log == [("reg", 0, ord("B"))]
    # Reconciling again while unchanged does not double-register.
    assert gate.reconcile(
        active=True,
        spec=spec_b,
        dialog_open=False,
        game_foreground=True,
        register=reg,
        unregister=unreg,
    )
    assert len(log) == 1

    # 3. Dialog opens -> immediately unregisters so typing 'b' in popup is unaffected.
    assert not gate.reconcile(
        active=True,
        spec=spec_b,
        dialog_open=True,
        game_foreground=True,
        register=reg,
        unregister=unreg,
    )
    assert not gate.armed and log[-1] == ("unreg",)

    # 4. Dialog closes while still in game -> re-arms.
    assert gate.reconcile(
        active=True,
        spec=spec_b,
        dialog_open=False,
        game_foreground=True,
        register=reg,
        unregister=unreg,
    )
    assert gate.armed

    # 5. Alt-tab out of game -> immediately disarms so 'b' works in Chrome/editor.
    assert not gate.reconcile(
        active=True,
        spec=spec_b,
        dialog_open=False,
        game_foreground=False,
        register=reg,
        unregister=unreg,
    )
    assert not gate.armed and log[-1] == ("unreg",)

    # 6. Changing hotkey while armed unregisters old spec and registers new spec.
    assert gate.reconcile(
        active=True,
        spec=spec_b,
        dialog_open=False,
        game_foreground=True,
        register=reg,
        unregister=unreg,
    )
    log.clear()
    assert gate.reconcile(
        active=True,
        spec=spec_f8,
        dialog_open=False,
        game_foreground=True,
        register=reg,
        unregister=unreg,
    )
    assert log == [("unreg",), ("reg", 0, 0x77)]

    # 7. Clearing hotkey or stopping companion disarms immediately.
    log.clear()
    assert not gate.reconcile(
        active=True,
        spec=None,
        dialog_open=False,
        game_foreground=True,
        register=reg,
        unregister=unreg,
    )
    assert not gate.armed and log == [("unreg",)]

    # 8. Failed RegisterHotKey leaves gate disarmed.
    log.clear()
    allow_register["ok"] = False
    assert not gate.reconcile(
        active=True,
        spec=spec_b,
        dialog_open=False,
        game_foreground=True,
        register=reg,
        unregister=unreg,
    )
    assert not gate.armed and log == [("reg", 0, ord("B"))]


class _StubQuickReply:
    def __init__(self):
        self.events = []
        self.stop_threads = []

    def configure(self, *, active: bool, hotkey: str):
        self.events.append(("configure", active, hotkey))

    def signal_stop(self):
        self.events.append(("signal_stop",))

    def stop(self):
        self.stop_threads.append(threading.get_ident())
        self.events.append(("stop",))


class _OfflineProvider:
    def __init__(self):
        self.calls = []

    async def check_quota(self, engine):
        return Quota(85, int(time.time()) + 86400, 80, int(time.time()) + 3600)

    async def generate(self, engine, text):
        self.calls.append(engine)
        return Result("顺着门锁查一下吧。", [1], 120, 40)


async def test_companion_quick_reply_threadsafe_submit_context_and_demo_guard(db):
    db.observe(Observation(visible=True, text="门厅的钟芯不见了。", speaker="老陈"), "player")
    qr = _StubQuickReply()
    provider = _OfflineProvider()
    c = Companion(db, provider=provider, quick_reply=qr)
    try:
        # Inactive companion rejects quick reply cleanly.
        with pytest.raises(Problem, match="开启陪玩"):
            c.submit_quick_reply("怎么回事？")

        await c.enable(
            Start(
                case_id=1,
                prefs=Preferences(
                    primary="helium",
                    advisor="neon",
                    advisor_mode="route",
                    route_questions=True,
                    helium_effort="low",
                    neon_effort="high",
                    position="panel",
                    reply_hotkey="Alt+R",
                ),
                confirm=True,
            )
        )
        assert ("configure", True, "Alt+R") in qr.events

        # Context reflects deep routing destination and truncates long previous reply.
        c.last_partner_text = "这是一条非常长的豆子吐槽" * 8
        ctx = c._quick_reply_context()
        assert ctx["deep"] is True
        assert "Neon · 高 深度回复" in ctx["hint"]
        assert ctx["last_reply"].startswith("豆子：") and ctx["last_reply"].endswith("…")

        # Thread-safe submission from a separate OS thread (mimicking Win32 hotkey thread).
        result_box = {}

        def worker():
            result_box["res"] = c.submit_quick_reply("钟声会不会是磁带？")

        t = threading.Thread(target=worker)
        t.start()
        while t.is_alive():
            await asyncio.sleep(0.01)
        t.join(timeout=2)
        assert result_box["res"] == {"queued": True}

        async with asyncio.timeout(3):
            while len(c.db.chat(1)) < 2:
                await asyncio.sleep(0.02)
        assert provider.calls[-1] == "neon"
        assert c.db.chat(1)[-1]["mode"] == "answer" and c.db.chat(1)[-1]["deep"] is True

        # Empty text rejected cleanly from worker thread without crashing.
        err_box = {}

        def bad_worker():
            try:
                c.submit_quick_reply("   ")
            except Exception as exc:  # noqa: BLE001
                err_box["err"] = exc

        t2 = threading.Thread(target=bad_worker)
        t2.start()
        while t2.is_alive():
            await asyncio.sleep(0.01)
        t2.join(timeout=2)
        assert isinstance(err_box["err"], Problem)
    finally:
        await c.stop()
    assert ("stop",) in qr.events and ("signal_stop",) in qr.events
    # Blocking stop() must run off the asyncio event-loop thread to avoid ABBA deadlocks.
    assert qr.stop_threads and all(tid != threading.get_ident() for tid in qr.stop_threads)

    # Demo mode must NEVER arm the global hotkey even if reply_hotkey is set.
    demo_qr = _StubQuickReply()
    demo_c = Companion(db, demo=True, provider=provider, quick_reply=demo_qr)
    try:
        await demo_c.enable(
            Start(case_id=1, prefs=Preferences(position="panel", reply_hotkey="B"), confirm=True)
        )
        assert ("configure", False, "") in demo_qr.events
        assert not any(ev[0] == "configure" and ev[1] is True for ev in demo_qr.events)
    finally:
        await demo_c.stop()


async def test_quick_reply_withdraws_timed_out_message(db, monkeypatch):
    db.observe(Observation(visible=True, text="每张票都有编号。"), "player")
    provider = _OfflineProvider()
    seat = Companion(db, provider=provider, quick_reply=_StubQuickReply())
    monkeypatch.setattr("manosaba_mcp.companion.QUICK_REPLY_TIMEOUT", 0.05)
    await seat.enable(Start(case_id=1, prefs=Preferences(position="panel"), confirm=True))
    try:
        errors = []

        def submit():
            try:
                seat.submit_quick_reply("排队超时的留言")
            except Problem as exc:
                errors.append(str(exc))

        worker = threading.Thread(target=submit)
        worker.start()
        # Reproduce the busy event loop until the native thread has timed out.
        worker.join(1)
        assert not worker.is_alive() and len(errors) == 1 and "未发送" in errors[0]
        await asyncio.sleep(0.05)
        assert not seat.db.chat(1) and not provider.calls and not seat.queue
        assert await asyncio.to_thread(seat.submit_quick_reply, "重试") == {"queued": True}
        async with asyncio.timeout(2):
            while len(seat.db.chat(1)) < 2:
                await asyncio.sleep(0.01)
        assert provider.calls == ["neon"]
    finally:
        await seat.stop()


async def test_timeout_during_local_commit_returns_one_receipt(db, monkeypatch):
    db.observe(Observation(visible=True, text="钟停了。"), "player")
    provider = _OfflineProvider()
    seat = Companion(db, provider=provider, quick_reply=_StubQuickReply())
    monkeypatch.setattr("manosaba_mcp.companion.QUICK_REPLY_TIMEOUT", 0.04)
    original = seat.db.append

    def slow(*a, **kw):
        if a[1] == "player":
            time.sleep(0.09)
        return original(*a, **kw)

    monkeypatch.setattr(seat.db, "append", slow)
    await seat.enable(Start(case_id=1, prefs=Preferences(position="panel"), confirm=True))
    try:
        assert await asyncio.to_thread(seat.submit_quick_reply, "这是哪一条？") == {"queued": True}
        async with asyncio.timeout(2):
            while len(seat.db.chat(1)) < 2:
                await asyncio.sleep(0.01)
        assert provider.calls == ["neon"]
        assert [m["role"] for m in seat.db.chat(1)] == ["player", "partner"]
    finally:
        await seat.stop()


def test_ime_focus_loss_after_conversion_closes_only_our_hidden_window(monkeypatch):
    """Only synthetic messages to this process. No real hotkey, focus or visible popup."""
    from types import SimpleNamespace

    from manosaba_mcp import quick_reply as qr

    gui = pytest.importorskip("win32gui")
    con = pytest.importorskip("win32con")
    sent = []
    quick = qr.QuickReply(sent.append, dict)
    game = SimpleNamespace(hwnd=42424242)
    foreground = [game.hwnd]
    handles = {}
    create, rect, setup = gui.CreateWindowEx, gui.GetClientRect, qr._setup_win32_sigs

    def hidden(*a):
        assert not a[3] & con.WS_VISIBLE or (a[1] == "EDIT" and a[8] == handles["dlg"])
        handle = create(*a)
        if "TongxiQuickReply" in a[1]:
            handles["dlg"] = handle
        if a[1] == "EDIT":
            handles["edit"] = handle
        return handle

    def no_input(u, g):
        setup(u, g)
        u.SetForegroundWindow = u.SetFocus = u.RegisterHotKey = u.UnregisterHotKey = lambda *a: 1
        u.GetDpiForWindow = lambda *a: 96
        u.GetWindowThreadProcessId = lambda *a: 0

    monkeypatch.setattr(qr, "_setup_win32_sigs", no_input)
    monkeypatch.setattr(qr.capture, "game_window", lambda: game)
    monkeypatch.setattr(qr.capture, "still_available", lambda t: t == game)
    monkeypatch.setattr(gui, "GetForegroundWindow", lambda: foreground[0])
    monkeypatch.setattr(
        gui, "GetClientRect", lambda h: (0, 0, 1920, 1080) if h == game.hwnd else rect(h)
    )
    monkeypatch.setattr(gui, "ClientToScreen", lambda h, p: p)
    monkeypatch.setattr(gui, "ShowWindow", lambda *a: 1)
    monkeypatch.setattr(gui, "SetWindowPos", lambda *a: 1)
    monkeypatch.setattr(gui, "CreateWindowEx", hidden)
    try:
        quick.configure(active=True, hotkey="B")
        assert quick._ready.wait(2) and quick._host_hwnd
        host = quick._host_hwnd
        gui.SendMessage(host, con.WM_HOTKEY, quick._HOTKEY_ID, 0)
        dlg, edit = handles["dlg"], handles["edit"]
        assert not gui.IsWindowVisible(dlg)
        gui.SetWindowText(edit, "未提交的中文")
        for restore in [True, False]:
            gui.SendMessage(edit, 0x010D, 0, 0)
            gui.SendMessage(edit, con.WM_KEYDOWN, con.VK_RETURN, 0)
            assert not sent and gui.IsWindow(dlg)
            gui.SendMessage(dlg, con.WM_ACTIVATE, 0, 0)
            foreground[0] = dlg if restore else 0
            gui.SendMessage(edit, 0x010E, 0, 0)
            gui.SendMessage(host, con.WM_TIMER, quick._TIMER_ID, 0)
            assert bool(gui.IsWindow(dlg)) == restore
        assert not sent
    finally:
        quick.stop()
