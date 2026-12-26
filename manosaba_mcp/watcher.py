"""Background reader shared with local stdio clients through the case ledger."""

from __future__ import annotations

import io
import json
import logging
import os
import threading
import time
from contextlib import contextmanager

from . import capture
from .models import Layout, Observation
from .ocr import Reader, Reading, Stability, preview, signature, strips
from .store import Ledger, Problem

LOG = logging.getLogger(__name__)
STATES = {
    "off": "已暂停",
    "waiting": "等待游戏窗口",
    "starting": "正在加载本地识别",
    "live": "正在同步",
    "error": "采集未就绪",
    "external": "另一个窗口正在同步",
}


def status(ledger: Ledger):
    with ledger.connect() as db:
        row = db.execute("SELECT value FROM state WHERE key='capture'").fetchone()
    item = json.loads(row[0]) if row else {}
    if not item or time.time() - item["heartbeat"] > 10:
        return {"state": "off", "enabled": False, "message": "未启动同步", "last_seq": None}
    return {k: v for k, v in item.items() if k != "heartbeat"}


@contextmanager
def single_watcher(path):
    # OS releases the lock if the process exits unexpectedly.
    with path.open("a+b") as fh:
        if fh.tell() == 0:
            fh.write(b"1")
            fh.flush()
        fh.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True


def image_bytes(ledger: Ledger, area: str) -> bytes:
    if area not in ("dialogue", "scene", "detail"):
        raise Problem("画面范围应为 dialogue、scene 或 detail。", 422)
    if status(ledger)["state"] != "live":
        raise Problem("尚未同步游戏窗口。请在玩家面板启动同步，并还原游戏窗口。")
    try:
        image = capture.snapshot()
    except Exception as e:
        raise Problem("游戏画面暂时不可用，请还原窗口后再试。", 503) from e
    if status(ledger)["state"] != "live":
        raise Problem("画面同步已暂停。")
    buf = io.BytesIO()
    preview(image, ledger.layout(), area).save(buf, "JPEG", quality=89, subsampling=0)
    return buf.getvalue()


class Collector:
    """Stream parser, independent of window access so it can also be regression tested."""

    def __init__(self, layout: Layout, reader: Reader):
        self.layout = layout
        self.stable = Stability(layout)
        self.name_stable = Stability(layout)
        self.reader = reader
        self.previous = None
        self.awaiting_name = False
        self.first_seen = None

    def accept(self, frame, now: float, acquired=None) -> Reading | None:
        parts = strips(frame, self.layout)
        body, name = signature(parts, self.layout)
        ready = self.stable.ready(body, now)
        name_ready = name is not None and self.name_stable.ready(name, now)
        if self.stable.since == now:
            self.first_seen = now if acquired is None else min(now, acquired)
        if not ready:
            # A new speaker can repeat identical words. Wait for that change
            # independently, without making a moving background block the body.
            if not (self.stable.done and name_ready and self.previous):
                return None
            self.first_seen = self.name_stable.since
        reading = self.reader.read(parts, self.layout)
        if not reading:
            self.previous = None
            self.awaiting_name = False
            return None
        recovered_name = not ready and self.awaiting_name
        self.awaiting_name = (
            ready and name is not None and not self.name_stable.done and not reading.speaker
        )
        if reading.key == self.previous or (not ready and not reading.speaker):
            return None
        if recovered_name and self.previous == Reading(reading.text).key:
            # An animated nameplate caught up with the line already recorded.
            # Remember the speaker for subsequent changes without emitting it twice.
            self.previous = reading.key
            return None
        self.previous = reading.key
        return reading


class Watcher:
    def __init__(self, ledger: Ledger, *, on_record=None):
        self.ledger = ledger
        self.on_record = on_record
        self.stop_event = threading.Event()
        self.guard = threading.Lock()
        self._ocr_lock = threading.Lock()
        self.thread = None
        self.last_seq = None
        self._status = {}
        self._updated = 0.0
        self._reader = None

    def report(self, state, detail=""):
        value = {
            "state": state,
            "enabled": state != "off",
            "message": detail or STATES[state],
            "last_seq": self.last_seq,
        }
        now = time.time()
        if self._status == value and now - self._updated < 2.5:
            return
        self._status = value
        self._updated = now
        with self.ledger.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO state VALUES ('capture',?)",
                (json.dumps({**value, "heartbeat": now}),),
            )

    def test_layout(self, layout: Layout) -> dict:
        import numpy as np

        if status(self.ledger)["state"] != "live":
            raise Problem("尚未同步游戏窗口。请在玩家面板启动同步，并还原游戏窗口。")
        try:
            image = capture.snapshot()
        except Exception as e:
            raise Problem("游戏画面暂时不可用，请还原窗口后再试。", 503) from e
        if status(self.ledger)["state"] != "live":
            raise Problem("画面同步已暂停。")
        frame = np.asarray(image)[:, :, ::-1].copy()
        with self._ocr_lock:
            if self._reader is None:
                self._reader = Reader()
            reading = self._reader.read(strips(frame, layout), layout)
        if not reading:
            return {"speaker": "", "text": "", "confidence": None}
        return {
            "speaker": reading.speaker,
            "text": reading.text,
            "confidence": reading.confidence,
        }

    def enable(self):
        with self.guard:
            if self.thread and self.thread.is_alive():
                if self.stop_event.is_set():
                    raise Problem("同步正在停止，请稍后再试。")
                return
            self.stop_event.clear()
            self.thread = threading.Thread(target=self._run, daemon=True, name="manosaba-ocr")
            self.thread.start()

    def disable(self):
        with self.guard:
            self.stop_event.set()
            if self.thread:
                self.thread.join(timeout=5)
                if self.thread.is_alive():
                    raise Problem("采集正在停止，暂时不能切换案件。")

    def _run(self):
        with single_watcher(self.ledger.path.with_name("capture.lock")) as owner:
            if not owner:
                return
            try:
                self.report("waiting")
                while not self.stop_event.is_set():
                    try:
                        if os.name != "nt":
                            self.report(
                                "error", "自动采集需要 Windows。仍可手动记录或通过 API 同步。"
                            )
                            self.stop_event.wait(2)
                            continue
                        if capture.game_window() is None:
                            self.report("waiting")
                            self.stop_event.wait(1.4)
                            continue
                        with self._ocr_lock:
                            if self._reader is None:
                                self.report("starting")
                                self._reader = Reader()
                        self._attach()
                    # A WinRT or ONNX backend failure must not kill the capture thread.
                    except Exception as error:  # noqa: BLE001
                        LOG.warning("Capture stopped (%s)", type(error).__name__)
                        self.report("error", "请检查游戏是否已最小化，或切换至无边框窗口模式。")
                        self.stop_event.wait(1.8)
            finally:
                self.report("off")

    def _attach(self):
        with capture.GameCapture() as stream:
            cid = self.ledger.current()["id"]
            config = self.ledger.layout()
            collector = Collector(config, self._reader)
            last = self.ledger.find(kind="observations", limit=1, case_id=cid)["events"]
            if last and last[0]["source"] == "ocr":
                collector.previous = Reading(last[0]["text"], last[0]["speaker"]).key
            recheck = 0.0
            while not self.stop_event.is_set():
                stamp, frame = stream.get(3.0 if not recheck else 0.10)
                now = time.monotonic()
                if now >= recheck:
                    if cid != self.ledger.current()["id"] or config != self.ledger.layout():
                        return
                    recheck = now + 1
                self.report("live")
                with self._ocr_lock:
                    reading = collector.accept(frame, now, stamp)
                if reading and not self.stop_event.is_set():
                    data = Observation(
                        visible=True, case_id=cid, speaker=reading.speaker, text=reading.text
                    )
                    ev = self.ledger.observe(data, "ocr", reading.confidence)
                    self.last_seq = ev["seq"]
                    self.report("live")
                    if self.on_record:
                        self.on_record(cid, self.last_seq, collector.first_seen)
