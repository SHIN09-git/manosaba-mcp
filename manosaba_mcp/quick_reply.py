"""Foreground-gated native Win32 quick-reply popup for in-game chatting.

Registers the configured hotkey ONLY while the game window is in the foreground,
the companion is active, and the reply popup is closed. Unregisters immediately
whenever focus leaves the game or the popup opens so single keys like 'B' never
interfere with typing in the popup or in any other application.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import threading
import uuid
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

from . import capture

LOG = logging.getLogger(__name__)

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_MOD_ALIASES = {
    "CTRL": ("Ctrl", MOD_CONTROL),
    "CONTROL": ("Ctrl", MOD_CONTROL),
    "ALT": ("Alt", MOD_ALT),
    "SHIFT": ("Shift", MOD_SHIFT),
    "WIN": ("Win", MOD_WIN),
    "META": ("Win", MOD_WIN),
}
_MOD_ORDER = ("Ctrl", "Alt", "Shift", "Win")

_SPECIAL_KEYS: dict[str, tuple[str, int]] = {
    **{f"F{i}": (f"F{i}", 0x6F + i) for i in range(1, 13)},
    "`": ("`", 0xC0),
    "~": ("`", 0xC0),
    "-": ("-", 0xBD),
    "=": ("=", 0xBB),
    "[": ("[", 0xDB),
    "]": ("]", 0xDD),
    ";": (";", 0xBA),
    "'": ("'", 0xDE),
    ",": (",", 0xBC),
    ".": (".", 0xBE),
    "/": ("/", 0xBF),
    "\\": ("\\", 0xDC),
    "INSERT": ("Insert", 0x2D),
    "INS": ("Insert", 0x2D),
    "HOME": ("Home", 0x24),
    "END": ("End", 0x23),
    "PAGEUP": ("PageUp", 0x21),
    "PGUP": ("PageUp", 0x21),
    "PAGEDOWN": ("PageDown", 0x22),
    "PGDN": ("PageDown", 0x22),
}

_BLOCKED_BARE = frozenset(
    {
        "ENTER",
        "RETURN",
        "SPACE",
        "ESC",
        "ESCAPE",
        "TAB",
        "BACKSPACE",
        "BACK",
        "DELETE",
        "DEL",
        "UP",
        "DOWN",
        "LEFT",
        "RIGHT",
        "CAPSLOCK",
        "NUMLOCK",
        "PRINTSCREEN",
    }
)
_BLOCKED_COMBOS = frozenset({(MOD_ALT, 0x73), (MOD_ALT, 0x09)})  # Alt+F4, Alt+Tab


def _parse_parts(spec: str) -> tuple[str, int, int] | None:
    if not isinstance(spec, str):
        raise TypeError("快捷回复键必须是文字。")
    cleaned = spec.strip()
    if not cleaned:
        return None
    parts = [p.strip() for p in cleaned.split("+")]
    if not parts or any(not p for p in parts):
        raise ValueError("快捷键格式无效，例如 B、F8 或 Alt+R。")
    mods_mask = 0
    seen_mods: set[str] = set()
    key_token: str | None = None
    for part in parts:
        upper = part.upper()
        if upper in _MOD_ALIASES:
            canon, bit = _MOD_ALIASES[upper]
            if canon in seen_mods:
                raise ValueError("快捷键包含重复的修饰键。")
            seen_mods.add(canon)
            mods_mask |= bit
        else:
            if key_token is not None:
                raise ValueError("快捷键只能包含一个主键。")
            key_token = part
    if key_token is None:
        raise ValueError("请指定一个主键，例如 B、F8 或 Alt+R。")
    upper_key = key_token.upper()
    if upper_key in _BLOCKED_BARE:
        if mods_mask == 0:
            raise ValueError(f"单键 {key_token} 容易与游戏或输入冲突，请更换按键或加 Alt/Ctrl。")
        # Allow combo with blocked bare keys only for safe non-system ones? Better reject Enter/Space/Esc/Tab/Backspace cleanly.
        raise ValueError(f"不支持将 {key_token} 作为快捷回复主键，请换用字母或功能键。")
    if len(upper_key) == 1 and ("A" <= upper_key <= "Z" or "0" <= upper_key <= "9"):
        canon_key, vk = upper_key, ord(upper_key)
    elif upper_key in _SPECIAL_KEYS:
        canon_key, vk = _SPECIAL_KEYS[upper_key]
    else:
        raise ValueError(f"不支持的快捷键：{key_token}。可用字母、数字或 F1–F12。")
    if (mods_mask, vk) in _BLOCKED_COMBOS:
        raise ValueError("该组合键为系统快捷键，请更换其他按键。")
    ordered = [m for m in _MOD_ORDER if m in seen_mods]
    normalized = "+".join([*ordered, canon_key])
    return normalized, mods_mask, vk


def normalize_hotkey(spec: str) -> str:
    """Validate and canonicalize a hotkey string. Empty string disables it."""
    parsed = _parse_parts(spec)
    return "" if parsed is None else parsed[0]


def parse_hotkey(spec: str) -> tuple[int, int] | None:
    """Return (modifiers_mask, virtual_key) or None when disabled."""
    parsed = _parse_parts(spec)
    return None if parsed is None else (parsed[1], parsed[2])


class HotkeyGate:
    """Pure state machine controlling foreground-gated hotkey registration."""

    def __init__(self):
        self.armed = False
        self.armed_spec: tuple[int, int] | None = None

    @staticmethod
    def desired(
        *,
        active: bool,
        spec: tuple[int, int] | None,
        dialog_open: bool,
        game_foreground: bool,
    ) -> bool:
        return bool(active and spec is not None and not dialog_open and game_foreground)

    def disarm(self, unregister: Callable[[], None]) -> None:
        if self.armed:
            unregister()
            self.armed = False
            self.armed_spec = None

    def reconcile(
        self,
        *,
        active: bool,
        spec: tuple[int, int] | None,
        dialog_open: bool,
        game_foreground: bool,
        register: Callable[[int, int], bool],
        unregister: Callable[[], None],
    ) -> bool:
        want = self.desired(
            active=active,
            spec=spec,
            dialog_open=dialog_open,
            game_foreground=game_foreground,
        )
        if not want:
            self.disarm(unregister)
            return False
        if self.armed and self.armed_spec != spec:
            self.disarm(unregister)
        if not self.armed and spec is not None and register(spec[0], spec[1]):
            self.armed = True
            self.armed_spec = spec
        return self.armed


def _rgb(r: int, g: int, b: int) -> int:
    return r | (g << 8) | (b << 16)


def _ui_font_faces() -> tuple[str, str]:
    """Prefer Noto Sans SC when installed locally; fall back cleanly to Microsoft YaHei UI."""
    dirs = [Path(os.environ.get("SystemRoot", "C:/Windows")) / "Fonts"]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
    has_medium = any(
        (d / name).is_file()
        for d in dirs
        for name in ("Noto Sans SC Medium (TrueType).otf", "NotoSansSC-Medium.otf")
    )
    has_bold = any(
        (d / name).is_file()
        for d in dirs
        for name in ("Noto Sans SC Bold (TrueType).otf", "NotoSansSC-Bold.otf")
    )
    body_face = "Noto Sans SC Medium" if has_medium else "Microsoft YaHei UI"
    title_face = "Noto Sans SC" if has_bold else body_face
    return title_face, body_face


class QuickReply:
    """Win32 foreground-gated hotkey listener + minimalist dark native reply dialog."""

    _HOTKEY_ID = 0x5458  # 'TX'
    _TIMER_ID = 1
    _WM_APP_SYNC = 0x8001
    _WM_APP_STOP = 0x8002
    _IDC_EDIT = 101

    def __init__(
        self,
        on_submit: Callable[[str], None],
        get_context: Callable[[], dict[str, str]],
    ):
        self._on_submit = on_submit
        self._get_context = get_context
        self._lifecycle_lock = threading.Lock()
        self._lock = threading.Lock()
        self._active = False
        self._spec: tuple[int, int] | None = None
        self._thread: threading.Thread | None = None
        self._host_hwnd = 0
        self._ready = threading.Event()
        self._stop_flag = threading.Event()
        self.gate = HotkeyGate()

    def signal_stop(self) -> None:
        """Non-blocking stop signal safe to call on an asyncio event loop thread."""
        with self._lock:
            self._active = False
            self._spec = None
            self._stop_flag.set()
            host = self._host_hwnd
        if host:
            self._post_stop(host)

    def configure(self, *, active: bool, hotkey: str) -> None:
        """Enable, update, or disable the hotkey listener. Serialized and thread-safe."""
        spec = parse_hotkey(hotkey) if active and hotkey else None
        want_thread = os.name == "nt" and active and spec is not None
        with self._lifecycle_lock:
            with self._lock:
                self._active = active and spec is not None
                self._spec = spec
                thread = self._thread
                host = self._host_hwnd
            if not want_thread:
                with self._lock:
                    self._stop_flag.set()
                    host = self._host_hwnd
                    self._thread = None
                    self._host_hwnd = 0
                if host:
                    self._post_stop(host)
                if thread is not None and thread.is_alive():
                    thread.join(timeout=2.0)
                return
            if thread is None or not thread.is_alive():
                with self._lock:
                    self._stop_flag.clear()
                    self._ready.clear()
                    t = threading.Thread(
                        target=self._run,
                        daemon=True,
                        name="tongxi-hotkey",
                    )
                    self._thread = t
                    t.start()
            elif host:
                self._post_sync(host)

    def stop(self) -> None:
        self.configure(active=False, hotkey="")

    def _post_sync(self, hwnd: int) -> None:
        with contextlib.suppress(Exception):
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            u32.PostMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            u32.PostMessageW.restype = wintypes.BOOL
            u32.PostMessageW(wintypes.HWND(hwnd), self._WM_APP_SYNC, 0, 0)

    def _post_stop(self, hwnd: int) -> None:
        with contextlib.suppress(Exception):
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            u32.PostMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            u32.PostMessageW.restype = wintypes.BOOL
            u32.PostMessageW(wintypes.HWND(hwnd), self._WM_APP_STOP, 0, 0)

    def _run(self) -> None:
        import win32api
        import win32con as c
        import win32gui as gui

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        _setup_win32_sigs(user32, gdi32)

        with contextlib.suppress(AttributeError, OSError):
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))

        instance = win32api.GetModuleHandle(None)
        host_cls_name = "TongxiHotkeyHost" + uuid.uuid4().hex
        dlg_cls_name = "TongxiQuickReply" + uuid.uuid4().hex
        host_registered = False
        dlg_registered = False
        host_hwnd = 0
        dlg_hwnd = 0
        edit_hwnd = 0
        prev_hwnd = 0
        orig_edit_proc = 0
        edit_proc_ref = None
        dlg_last_reply = ""
        dlg_hint = ""
        dlg_error = ""
        dlg_is_deep = False
        dlg_dpi = 96
        ime_composing = False
        pending_deactivate = False
        cached_game = None
        last_non_game_fg = 0
        this_tid = win32api.GetCurrentThreadId()

        bg_brush = gdi32.CreateSolidBrush(_rgb(32, 34, 38))
        edit_brush = gdi32.CreateSolidBrush(_rgb(45, 48, 55))
        fonts: dict[str, int] = {}

        def make_fonts(dpi: int):
            scale = max(0.85, min(2.5, dpi / 96.0))
            title_face, body_face = _ui_font_faces()
            for h in fonts.values():
                if h:
                    with contextlib.suppress(Exception):
                        gdi32.DeleteObject(h)
            fonts.clear()
            fonts["title"] = gdi32.CreateFontW(
                -round(14 * scale), 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 5, 0, title_face
            )
            fonts["edit"] = gdi32.CreateFontW(
                -round(17 * scale), 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, body_face
            )
            fonts["hint"] = gdi32.CreateFontW(
                -round(12 * scale), 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, body_face
            )

        def register_hk(mods: int, vk: int) -> bool:
            if not host_hwnd:
                return False
            return bool(user32.RegisterHotKey(host_hwnd, self._HOTKEY_ID, mods | MOD_NOREPEAT, vk))

        def unregister_hk() -> None:
            if host_hwnd:
                with contextlib.suppress(Exception):
                    user32.UnregisterHotKey(host_hwnd, self._HOTKEY_ID)

        def is_game_foreground() -> bool:
            nonlocal cached_game, last_non_game_fg
            try:
                fg = gui.GetForegroundWindow()
                if not fg:
                    return False
                if cached_game is not None and fg == cached_game.hwnd:
                    if capture.still_available(cached_game):
                        return True
                    cached_game = None
                if fg == last_non_game_fg:
                    return False
                target = capture.game_window()
                if target and hasattr(target, "hwnd") and capture.still_available(target):
                    cached_game = target
                    if fg == target.hwnd:
                        return True
                last_non_game_fg = fg
                return False
            except Exception:  # noqa: BLE001
                return False

        def reconcile():
            nonlocal pending_deactivate
            if pending_deactivate and dlg_hwnd and not ime_composing:
                # A candidate window may briefly take focus during conversion. Recheck
                # on the host tick after composition so the EDIT callback can unwind.
                fg = gui.GetForegroundWindow()
                tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
                pending_deactivate = False
                if fg not in (dlg_hwnd, edit_hwnd) and tid != this_tid:
                    close_dialog(restore_focus=False, reconcile_after=False)
            with self._lock:
                active = self._active
                spec = self._spec
            self.gate.reconcile(
                active=active,
                spec=spec,
                dialog_open=bool(dlg_hwnd),
                game_foreground=is_game_foreground(),
                register=register_hk,
                unregister=unregister_hk,
            )

        def close_dialog(restore_focus: bool, *, reconcile_after: bool = True):
            nonlocal dlg_hwnd, edit_hwnd, orig_edit_proc, edit_proc_ref, prev_hwnd, ime_composing
            nonlocal pending_deactivate
            pending_deactivate = False
            hwnd_to_close = dlg_hwnd
            target = prev_hwnd
            dlg_hwnd = 0
            prev_hwnd = 0
            ime_composing = False
            if edit_hwnd and orig_edit_proc:
                with contextlib.suppress(Exception):
                    user32.SetWindowLongPtrW(edit_hwnd, c.GWL_WNDPROC, orig_edit_proc)
                orig_edit_proc = 0
                edit_proc_ref = None
            edit_hwnd = 0
            # Restore foreground focus BEFORE destroying our active popup so Windows
            # hands the foreground lock directly back to the game window.
            if restore_focus and target and gui.IsWindow(target):
                with contextlib.suppress(Exception):
                    user32.SetForegroundWindow(target)
            if hwnd_to_close:
                with contextlib.suppress(Exception):
                    gui.DestroyWindow(hwnd_to_close)
            if reconcile_after:
                reconcile()

        def submit_text():
            nonlocal dlg_error
            if not edit_hwnd:
                return
            length = user32.GetWindowTextLengthW(edit_hwnd)
            buf = ctypes.create_unicode_buffer(length + 2)
            user32.GetWindowTextW(edit_hwnd, buf, length + 1)
            text = buf.value.strip()
            if not text:
                close_dialog(restore_focus=True)
                return
            try:
                self._on_submit(text)
            except Exception as exc:  # noqa: BLE001
                dlg_error = str(exc)
                if dlg_hwnd:
                    with contextlib.suppress(Exception):
                        gui.InvalidateRect(dlg_hwnd, None, True)
                        user32.SetFocus(edit_hwnd)
                return
            close_dialog(restore_focus=True)

        WNDPROC = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t,
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )

        def edit_subclass(hwnd, msg, wparam, lparam):
            nonlocal ime_composing
            if msg == 0x010D:  # WM_IME_STARTCOMPOSITION
                ime_composing = True
            elif msg == 0x010E:  # WM_IME_ENDCOMPOSITION
                ime_composing = False
            elif msg == c.WM_KEYDOWN and not ime_composing:
                if wparam == c.VK_RETURN:
                    submit_text()
                    return 0
                if wparam == c.VK_ESCAPE:
                    close_dialog(restore_focus=True)
                    return 0
            elif msg == c.WM_CHAR and not ime_composing and wparam in (0x0D, 0x1B):
                return 0
            return user32.CallWindowProcW(orig_edit_proc, hwnd, msg, wparam, lparam)

        def open_dialog():
            nonlocal dlg_hwnd, edit_hwnd, prev_hwnd, orig_edit_proc, edit_proc_ref, cached_game
            nonlocal dlg_last_reply, dlg_hint, dlg_error, dlg_is_deep, dlg_dpi, ime_composing
            if dlg_hwnd:
                return
            ime_composing = False
            # Immediately disarm hotkey BEFORE opening dialog so typing 'b' works natively.
            self.gate.disarm(unregister_hk)
            target = cached_game if (cached_game and capture.still_available(cached_game)) else None
            if target is None:
                target = capture.game_window()
                cached_game = target if (target and hasattr(target, "hwnd")) else None
            if not target or not hasattr(target, "hwnd") or not capture.still_available(target):
                reconcile()
                return
            prev_hwnd = gui.GetForegroundWindow()
            if prev_hwnd != target.hwnd:
                reconcile()
                return
            ctx = {}
            with contextlib.suppress(Exception):
                ctx = self._get_context() or {}
            dlg_last_reply = (ctx.get("last_reply") or "豆子正在看新对白，想聊点什么？").strip()
            dlg_hint = ctx.get("hint") or "Enter 发送 · Esc 取消"
            dlg_is_deep = bool(ctx.get("deep"))
            dlg_error = ""

            try:
                a, b, r, d = gui.GetClientRect(target.hwnd)
                left, top = gui.ClientToScreen(target.hwnd, (a, b))
                right, bottom = gui.ClientToScreen(target.hwnd, (r, d))
                gw, gh = max(480, right - left), max(270, bottom - top)
                dpi = 96
                with contextlib.suppress(Exception):
                    dpi = user32.GetDpiForWindow(target.hwnd) or 96
                dlg_dpi = dpi
                make_fonts(dpi)
                scale = max(0.85, min(2.5, dpi / 96.0))
                w = min(round(560 * scale), max(round(360 * scale), round(gw * 0.44)))
                h = round(118 * scale)
                x = left + (gw - w) // 2
                y = top + max(
                    round(20 * scale), min(round(gh * 0.62) - h, gh - h - round(24 * scale))
                )

                ex_style = c.WS_EX_TOPMOST | c.WS_EX_TOOLWINDOW
                dlg_hwnd = gui.CreateWindowEx(
                    ex_style,
                    dlg_cls_name,
                    "同席 · 快捷回复",
                    c.WS_POPUP | c.WS_BORDER,
                    x,
                    y,
                    w,
                    h,
                    0,
                    0,
                    instance,
                    None,
                )
                pad_x = round(16 * scale)
                edit_y = round(42 * scale)
                edit_h = round(34 * scale)
                edit_hwnd = gui.CreateWindowEx(
                    0,
                    "EDIT",
                    "",
                    c.WS_CHILD | c.WS_VISIBLE | c.ES_AUTOHSCROLL,
                    pad_x,
                    edit_y,
                    w - pad_x * 2,
                    edit_h,
                    dlg_hwnd,
                    self._IDC_EDIT,
                    instance,
                    None,
                )
                user32.SendMessageW(edit_hwnd, c.WM_SETFONT, fonts["edit"], 1)
                user32.SendMessageW(edit_hwnd, 0x00C5, 360, 0)  # EM_SETLIMITTEXT
                edit_proc_ref = WNDPROC(edit_subclass)
                orig_edit_proc = user32.SetWindowLongPtrW(
                    edit_hwnd,
                    c.GWL_WNDPROC,
                    ctypes.cast(edit_proc_ref, ctypes.c_void_p).value,
                )
                gui.ShowWindow(dlg_hwnd, c.SW_SHOW)
                gui.SetWindowPos(dlg_hwnd, c.HWND_TOPMOST, x, y, w, h, c.SWP_SHOWWINDOW)
                with contextlib.suppress(Exception):
                    user32.SetForegroundWindow(dlg_hwnd)
                with contextlib.suppress(Exception):
                    user32.SetFocus(edit_hwnd)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("QuickReply dialog open failed (%s)", type(exc).__name__)
                close_dialog(restore_focus=False)

        def dlg_wndproc(hwnd, msg, wparam, lparam):
            nonlocal pending_deactivate
            if msg == c.WM_CTLCOLOREDIT:
                gdi32.SetTextColor(wparam, _rgb(255, 248, 233))
                gdi32.SetBkColor(wparam, _rgb(45, 48, 55))
                return edit_brush
            if msg == c.WM_ERASEBKGND:
                rc = gui.GetClientRect(hwnd)
                user32.FillRect(wparam, ctypes.byref(wintypes.RECT(*rc)), bg_brush)
                return 1
            if msg == c.WM_PAINT:
                dc, ps = gui.BeginPaint(hwnd)
                try:
                    rc = gui.GetClientRect(hwnd)
                    w, h = rc[2] - rc[0], rc[3] - rc[1]
                    scale = max(0.85, min(2.5, dlg_dpi / 96.0))
                    pad_x = round(16 * scale)
                    gdi32.SetBkMode(dc, 1)  # TRANSPARENT
                    # Top accent bar
                    accent_brush = gdi32.CreateSolidBrush(
                        _rgb(75, 135, 118) if dlg_is_deep else _rgb(165, 83, 73)
                    )
                    try:
                        user32.FillRect(
                            dc,
                            ctypes.byref(wintypes.RECT(0, 0, w, max(3, round(3 * scale)))),
                            accent_brush,
                        )
                    finally:
                        gdi32.DeleteObject(accent_brush)
                    # Header: Bean's last reply summary
                    old_f = gdi32.SelectObject(dc, fonts["title"])
                    try:
                        gdi32.SetTextColor(
                            dc, _rgb(169, 223, 208) if dlg_is_deep else _rgb(228, 195, 136)
                        )
                        top_rc = wintypes.RECT(
                            pad_x, round(12 * scale), w - pad_x, round(36 * scale)
                        )
                        user32.DrawTextW(dc, dlg_last_reply, -1, ctypes.byref(top_rc), 0x8824)
                    finally:
                        gdi32.SelectObject(dc, old_f)
                    # Bottom: hint or inline error
                    old_f2 = gdi32.SelectObject(dc, fonts["hint"])
                    try:
                        bottom_text = dlg_error or dlg_hint
                        gdi32.SetTextColor(
                            dc, _rgb(240, 138, 125) if dlg_error else _rgb(184, 178, 166)
                        )
                        bot_rc = wintypes.RECT(
                            pad_x, round(84 * scale), w - pad_x, h - round(8 * scale)
                        )
                        user32.DrawTextW(dc, bottom_text, -1, ctypes.byref(bot_rc), 0x8824)
                    finally:
                        gdi32.SelectObject(dc, old_f2)
                finally:
                    gui.EndPaint(hwnd, ps)
                return 0
            if msg == c.WM_ACTIVATE:
                if wparam & 0xFFFF:
                    pending_deactivate = False
                    return gui.DefWindowProc(hwnd, msg, wparam, lparam)
                if ime_composing:
                    pending_deactivate = True
                elif dlg_hwnd:
                    other_tid = 0
                    if lparam:
                        with contextlib.suppress(Exception):
                            other_tid = user32.GetWindowThreadProcessId(lparam, None)
                    if other_tid != this_tid:
                        close_dialog(restore_focus=False)
                return 0
            if msg == c.WM_CLOSE:
                close_dialog(restore_focus=True)
                return 0
            return gui.DefWindowProc(hwnd, msg, wparam, lparam)

        def host_wndproc(hwnd, msg, wparam, lparam):
            if msg == c.WM_HOTKEY and wparam == self._HOTKEY_ID:
                open_dialog()
                return 0
            if msg == c.WM_TIMER and wparam == self._TIMER_ID:
                if self._stop_flag.is_set():
                    user32.PostQuitMessage(0)
                    return 0
                reconcile()
                return 0
            if msg == self._WM_APP_SYNC:
                reconcile()
                return 0
            if msg == self._WM_APP_STOP or msg == c.WM_CLOSE:
                close_dialog(restore_focus=False, reconcile_after=False)
                self.gate.disarm(unregister_hk)
                user32.PostQuitMessage(0)
                return 0
            return gui.DefWindowProc(hwnd, msg, wparam, lparam)

        try:
            host_cls = gui.WNDCLASS()
            host_cls.lpszClassName = host_cls_name
            host_cls.hInstance = instance
            host_cls.lpfnWndProc = host_wndproc
            gui.RegisterClass(host_cls)
            host_registered = True

            dlg_cls = gui.WNDCLASS()
            dlg_cls.lpszClassName = dlg_cls_name
            dlg_cls.hInstance = instance
            dlg_cls.lpfnWndProc = dlg_wndproc
            gui.RegisterClass(dlg_cls)
            dlg_registered = True

            host_hwnd = gui.CreateWindowEx(
                0, host_cls_name, "TongxiHotkey", 0, 0, 0, 0, 0, 0, 0, instance, None
            )
            with self._lock:
                self._host_hwnd = host_hwnd
                stopping = self._stop_flag.is_set()
            self._ready.set()
            if stopping:
                return
            user32.SetTimer(host_hwnd, self._TIMER_ID, 60, None)
            reconcile()

            msg_struct = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg_struct), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg_struct))
                user32.DispatchMessageW(ctypes.byref(msg_struct))
        except Exception as exc:  # noqa: BLE001
            LOG.warning("QuickReply stopped (%s)", type(exc).__name__)
        finally:
            self._ready.set()
            close_dialog(restore_focus=False, reconcile_after=False)
            self.gate.disarm(unregister_hk)
            if host_hwnd:
                with contextlib.suppress(Exception):
                    user32.KillTimer(host_hwnd, self._TIMER_ID)
                with contextlib.suppress(Exception):
                    gui.DestroyWindow(host_hwnd)
            with self._lock:
                if self._host_hwnd == host_hwnd:
                    self._host_hwnd = 0
            if dlg_registered:
                with contextlib.suppress(Exception):
                    gui.UnregisterClass(dlg_cls_name, instance)
            if host_registered:
                with contextlib.suppress(Exception):
                    gui.UnregisterClass(host_cls_name, instance)
            for h in list(fonts.values()):
                if h:
                    with contextlib.suppress(Exception):
                        gdi32.DeleteObject(h)
            fonts.clear()
            for brush in (bg_brush, edit_brush):
                if brush:
                    with contextlib.suppress(Exception):
                        gdi32.DeleteObject(brush)


def _setup_win32_sigs(user32, gdi32) -> None:
    ptr = ctypes.c_void_p
    hwnd = wintypes.HWND
    uint = wintypes.UINT
    wparam = wintypes.WPARAM
    lparam = wintypes.LPARAM
    lresult = ctypes.c_ssize_t

    user32.SetThreadDpiAwarenessContext.argtypes = [ptr]
    user32.SetThreadDpiAwarenessContext.restype = ptr
    user32.RegisterHotKey.argtypes = [hwnd, ctypes.c_int, uint, uint]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [hwnd, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL
    user32.SetTimer.argtypes = [hwnd, ctypes.c_size_t, uint, ptr]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [hwnd, ctypes.c_size_t]
    user32.KillTimer.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), hwnd, uint, uint]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = lresult
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.SetForegroundWindow.argtypes = [hwnd]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.SetFocus.argtypes = [hwnd]
    user32.SetFocus.restype = hwnd
    user32.SendMessageW.argtypes = [hwnd, uint, wparam, lparam]
    user32.SendMessageW.restype = lresult
    user32.GetWindowTextLengthW.argtypes = [hwnd]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [hwnd, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [hwnd, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.SetWindowLongPtrW.argtypes = [hwnd, ctypes.c_int, lresult]
    user32.SetWindowLongPtrW.restype = lresult
    user32.CallWindowProcW.argtypes = [lresult, hwnd, uint, wparam, lparam]
    user32.CallWindowProcW.restype = lresult
    user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
    user32.FillRect.restype = ctypes.c_int
    user32.DrawTextW.argtypes = [
        wintypes.HDC,
        wintypes.LPCWSTR,
        ctypes.c_int,
        ctypes.POINTER(wintypes.RECT),
        uint,
    ]
    user32.DrawTextW.restype = ctypes.c_int
    with contextlib.suppress(AttributeError):
        user32.GetDpiForWindow.argtypes = [hwnd]
        user32.GetDpiForWindow.restype = uint

    gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
    gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    gdi32.CreateFontW.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPCWSTR,
    ]
    gdi32.CreateFontW.restype = wintypes.HFONT
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
    gdi32.SetTextColor.restype = wintypes.COLORREF
    gdi32.SetBkColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
    gdi32.SetBkColor.restype = wintypes.COLORREF
    gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.SetBkMode.restype = ctypes.c_int
