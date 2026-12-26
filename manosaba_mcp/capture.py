"""Window-only Windows Graphics Capture. Never fall back to a monitor."""

from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

APP_ID = "3101040"
STEAM_URI = "steam://rungameid/" + APP_ID


@dataclass(frozen=True)
class GameWindow:
    hwnd: int
    pid: int
    title: str


def launch_game() -> None:
    if sys.platform != "win32":
        raise RuntimeError("此功能需要 Windows 上的 Steam。")
    os.startfile(STEAM_URI)


def game_window() -> GameWindow | None:
    if sys.platform != "win32":
        return None
    import psutil
    import pywintypes
    import win32gui
    import win32process

    found: list[tuple[int, GameWindow]] = []

    def visit(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
                return True
            if win32gui.GetClassName(hwnd) != "UnityWndClass":
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            exe = Path(psutil.Process(pid).exe())
            if exe.name.lower() != "manosaba.exe" or exe.parent.name.lower() != "manosaba_game":
                return True
            _, _, w, h = win32gui.GetClientRect(hwnd)
            if w >= 480 and h >= 270:
                found.append((w * h, GameWindow(hwnd, pid, win32gui.GetWindowText(hwnd))))
        except (psutil.Error, OSError, pywintypes.error):
            pass
        return True

    win32gui.EnumWindows(visit, None)
    return max(found, key=lambda item: item[0])[1] if found else None


def still_available(target: GameWindow) -> bool:
    import pywintypes
    import win32gui
    import win32process

    try:
        return (
            win32gui.IsWindow(target.hwnd)
            and win32gui.IsWindowVisible(target.hwnd)
            and not win32gui.IsIconic(target.hwnd)
            and win32process.GetWindowThreadProcessId(target.hwnd)[1] == target.pid
        )
    except (OSError, pywintypes.error):
        return False


def to_image(bgra: np.ndarray) -> Image.Image:
    h, w = bgra.shape[:2]
    return Image.frombytes("RGB", (w, h), bgra.tobytes(), "raw", "BGRX")


class GameCapture:
    """Keep only the latest frame, copying the mapped buffer before it expires."""

    def __init__(self):
        self.window = game_window()
        if self.window is None:
            raise RuntimeError("没有找到可见的魔裁游戏窗口。请打开游戏并还原窗口。")
        from windows_capture import WindowsCapture

        self.changed = threading.Event()
        self.ended = threading.Event()
        self.latest: tuple[float, np.ndarray] | None = None
        self.capture = WindowsCapture(
            window_hwnd=self.window.hwnd,
            cursor_capture=False,
            minimum_update_interval=100,
        )

        @self.capture.event
        def on_frame_arrived(frame, capture_control):
            if self.ended.is_set():
                capture_control.stop()
                return
            if frame.width >= 480 and frame.height >= 270:
                self.latest = (time.monotonic(), frame.frame_buffer.copy())
                self.changed.set()

        @self.capture.event
        def on_closed():
            self.ended.set()
            self.changed.set()

        if not still_available(self.window):
            raise RuntimeError("游戏窗口已切换。")
        self.control = self.capture.start_free_threaded()

    def get(self, timeout: float = 3.0) -> tuple[float, np.ndarray]:
        self.changed.wait(timeout)
        self.changed.clear()
        if self.ended.is_set() or not still_available(self.window):
            raise RuntimeError("游戏窗口已关闭或最小化。")
        if self.latest is None:
            raise RuntimeError("没有收到画面。请使用窗口化或无边框模式。")
        return self.latest

    def close(self):
        self.ended.set()
        if not self.control.is_finished():
            self.control.stop()
        self.latest = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def snapshot() -> Image.Image:
    with GameCapture() as stream:
        _, frame = stream.get()
        return to_image(frame)
