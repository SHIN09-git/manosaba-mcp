"""One opt-in event loop for the current case. This loop never advances the game."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import asdict, dataclass, replace

from pydantic import ValidationError

from .catalog import ModelCatalog
from .companion_store import (
    BudgetStop,
    Chat,
    CompanionStore,
    Preferences,
    Resend,
    Start,
    SubscriptionStop,
    subscription_window,
)
from .config import Settings
from .live import Standby, api_comment
from .moments import NOISE, Beat, Rhythm, clean_reply, prompt, select_scene
from .overlay import Overlay
from .quick_reply import QuickReply
from .store import Ledger, Problem, as_event
from .subscriptions import engine_name, is_api, quota_bucket, short_name
from .watcher import single_watcher, status

LOG = logging.getLogger(__name__)
TARGET_SECONDS = 5.0
QUICK_REPLY_TIMEOUT = 3.0


@dataclass(frozen=True)
class _Question:
    message_id: int
    text: str
    at: float
    focus: int
    resend: bool = False


class LateComment(Exception):
    """The moment passed before this comment could be delivered."""


class _StaleTurn(Exception):
    """Record was corrected or case changed before or during generation."""


class _DispatchedError(Exception):
    """Deep provider failed after the request had already been reserved and sent."""

    def __init__(self, problem: Problem):
        super().__init__(str(problem))
        self.problem = problem


def is_deep_turn(prefs: Preferences, beat: Beat, question: str = "") -> bool:
    """Route deep reasoning moments (and optional questions) to the deep partner."""
    if not prefs.routing:
        return False
    if question:
        return prefs.route_questions
    if beat.peer is not None:
        return True
    if beat.mode != "clue":
        return False
    threshold = 6 if prefs.route_sensitivity == "active" else 7
    return beat.score >= threshold


def _fallback_copy(exc: Exception, primary_label: str):
    """Distinguish normal quota limits (gentle notice) from service faults (unavailable)."""
    if isinstance(exc, BudgetStop):
        reason = str(exc).rstrip("。")
        if "本小时" in reason:
            reason = "本小时深度推理次数已用完"
        return (
            f"{reason}，关键疑点先由 {primary_label} 接手…",
            f"{reason}，本次关键疑点已由 {primary_label} 接手。",
            f"{reason}，本次未能由深度搭档回应。",
        )
    return (
        f"深度搭档暂不可用，正改由 {primary_label} 回应…",
        f"深度搭档暂不可用，已由 {primary_label} 回应：{exc}",
        f"深度搭档暂不可用：{exc}",
    )


class Companion:
    def __init__(
        self,
        ledger: Ledger,
        *,
        demo=False,
        provider=None,
        overlay=None,
        quick_reply=None,
        settings=None,
        api_transport=None,
    ):
        self.ledger = ledger
        self.db = CompanionStore(ledger)
        self.prefs = self.db.load()
        self.provider = provider if provider is not None else Standby()
        self.demo = demo
        self.catalog = ModelCatalog(settings or Settings(home=ledger.path.parent), demo=demo)
        self.api_targets = {}
        self.api_transport = api_transport
        self.overlay = overlay or Overlay(avoid_provider=self._avoid_rects)
        self.quick_reply = (
            quick_reply
            if quick_reply is not None
            else QuickReply(self.submit_quick_reply, self._quick_reply_context)
        )
        self.owner = None
        self.active = False
        self.busy = False
        self.info = "选好搭档后开始陪玩。"
        self.warning = ""
        self.deep_notice = ""
        self.last_partner_text = ""
        self.task = None
        self.review = None
        self.probes = {}
        self.spent = {}
        self.quota = {}
        self.check_time = {}
        self.seq = 0
        self.cid = None
        self.queue = deque()
        self.asking = False
        self.retry: _Question | None = None
        self.deep_errors = 0
        self.wake = asyncio.Event()
        self.lock = asyncio.Lock()
        self.pace = Rhythm(self.prefs.pace, self.prefs.per_hour)
        self.generation = 0
        self.next_attempt = 0.0
        self.last_advice = -1e9
        self.consecutive_errors = 0
        self.skipped = 0
        self.late = 0
        self.panel_only = 0
        self.automatic = 0
        self.on_time = 0
        self.deep_count = 0
        self.deep_elapsed_ms = 0
        self.speaking = None
        self.loop = None
        self.frame_starts = {}
        self.last_arrival = 0.0

    def _avoid_rects(self):
        layout = self.ledger.layout()
        return [box for box in (layout.body, layout.name) if box]

    def _quick_reply_context(self) -> dict[str, str]:
        deep = bool(self.prefs.routing and self.prefs.route_questions)
        target = self.prefs.advisor if deep else self.prefs.primary
        label = engine_name(target, self.prefs.effort_for(target))
        last = self.last_partner_text.strip()
        summary = f"豆子：{last[:64]}{'…' if len(last) > 64 else ''}" if last else "豆子正在陪玩中"
        hint = f"Enter 发送 → {label}{' 深度回复' if deep else ' 回复'} · Esc 取消"
        if self.retry is not None:
            summary = "上一条追问未完成，可在陪玩面板单独改发给主聊。"
        if deep and self.deep_errors >= 2:
            summary = f"{label} 已暂停，可在面板改发给主聊或应用设置恢复。"
            hint = "Enter 留在本机 · Esc 取消"
        return {"last_reply": summary, "hint": hint, "deep": deep}

    def submit_quick_reply(self, text: str):
        """Thread-safe entrypoint used by the native Win32 quick-reply popup."""
        loop, generation, cid = self.loop, self.generation, self.cid
        if not self.active or not loop or cid is None:
            raise Problem("请先开启陪玩。")
        try:
            msg = Chat(case_id=cid, text=text)
        except ValidationError as exc:
            raise Problem("留言不能为空且不能超过 360 字。", 422) from exc
        receipt = Future()

        def accept():
            # Atomic hand-off: a timeout can withdraw an unclaimed message, never a committed one.
            if not receipt.set_running_or_notify_cancel():
                return
            try:
                if generation != self.generation or self.loop is not loop:
                    raise Problem("陪玩已切换，这条留言未发送。")
                receipt.set_result(self.ask(msg))
            except Exception as exc:  # noqa: BLE001
                receipt.set_exception(exc)

        loop.call_soon_threadsafe(accept)
        try:
            return receipt.result(timeout=QUICK_REPLY_TIMEOUT)
        except TimeoutError as exc:
            if receipt.cancel():
                raise Problem("面板忙，这条留言未发送。请稍后重试。", 503) from exc
            # Already being written. Wait only for the local receipt, never for model output.
            return receipt.result()

    def notify(self, cid, seq, seen=None):
        """Notify the listener only after the insert commits. Safe from the capture thread."""
        loop = self.loop
        if not self.active or not loop or self.cid != cid:
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._arrived, self.generation, seq, seen)

    def _arrived(self, generation, seq, seen):
        if generation != self.generation or not self.active:
            return
        if seen is not None:
            self.frame_starts[seq] = seen
            while len(self.frame_starts) > 64:
                del self.frame_starts[next(iter(self.frame_starts))]
        self.wake.set()

    def _limit_reason(self, engine, advisor, stats):
        stats = stats if stats is not None else self.db.usage()
        if is_api(engine):
            if stats["api"] >= self.prefs.api_per_hour:
                return "本小时 API 请求已达上限。"
        else:
            q = self.quota.get(quota_bucket(engine))
            if q is None:
                return ""
            try:
                subscription_window(
                    self.prefs, engine, q, stats["budget"].get(quota_bucket(engine)), time.time()
                )
            except SubscriptionStop as exc:
                return str(exc)
        if advisor and stats["advisor"] >= self.prefs.deep_per_hour:
            return "本小时深度推理次数已用完。"
        if not advisor and stats["main"] >= self.prefs.per_hour:
            return "本小时主聊次数已用完。"
        return ""

    def _primary_ready(self, stats=None):
        if not self.active:
            return False
        if self.demo:
            return True
        key = self.prefs.primary
        if self._limit_reason(key, False, stats):
            return False
        if is_api(key):
            return key in self.api_targets
        if not isinstance(self.provider, Standby):
            return True
        return self.provider.ready(key, effort=self.prefs.effort_for(key)) and self._quota_current(
            key
        )

    def _deep_state(self, stats=None):
        if not self.active or not self.prefs.routing:
            return ""
        if self.deep_errors >= 2:
            return "paused"
        key = self.prefs.advisor
        if not self.demo and self._limit_reason(key, True, stats):
            return "limited"
        if self.demo or is_api(key) or not isinstance(self.provider, Standby):
            return "ready"
        effort = self.prefs.effort_for(key)
        if self.provider.ready(key, effort=effort) and self._quota_current(key):
            return "ready"
        bucket = quota_bucket(key)
        probe = self.probes.get(bucket)
        if self.provider.warming(key, effort=effort) or (probe is not None and not probe.done()):
            return "warming"
        return "standby"

    def _deep_ready(self):
        return self._deep_state() == "ready"

    def _ready(self):
        return self._primary_ready()

    def _quota_current(self, engine):
        bucket = quota_bucket(engine)
        q = self.quota.get(bucket)
        now = time.time()
        return bool(
            q
            and now - self.check_time.get(bucket, 0) < 85
            and q.reset > now
            and (q.short_reset is None or q.short_reset > now)
        )

    def view(self, cid):
        stats = self.db.usage()
        deep_state = self._deep_state(stats)
        deep_ready = deep_state == "ready"
        deep_notice = "" if deep_ready else self.deep_notice
        if deep_state == "limited":
            deep_notice = self._limit_reason(self.prefs.advisor, True, stats)
        elif deep_state == "paused":
            deep_notice = "深度搭档连续两次生成失败，已暂停。应用设置后可重新启用。"
        retry = self.retry if self.active and cid == self.cid else None
        return {
            "active": self.active and self.cid == cid,
            "busy": self.busy,
            "ready": self._primary_ready(stats),
            "main_limit": self._limit_reason(self.prefs.primary, False, stats)
            if self.active
            else "",
            "deep_ready": deep_ready,
            "deep_state": deep_state,
            "deep_notice": deep_notice,
            "speaking": self.speaking,
            "deep_count": self.deep_count,
            "deep_avg_ms": round(self.deep_elapsed_ms / self.deep_count)
            if self.deep_count
            else None,
            "panel_only": self.panel_only,
            "automatic": self.automatic,
            "on_time": self.on_time,
            "reviewing": bool(self.review and not self.review.done()),
            "info": self.info,
            "warning": self.warning or deep_notice or self.overlay.error,
            "prefs": self.prefs.model_dump(),
            "meters": {
                k: {**asdict(v), "checked_at": self.check_time.get(k, 0)}
                for k, v in self.quota.items()
            },
            "stats": stats,
            "messages": self.db.chat(cid, 40),
            "skipped": self.skipped,
            "late": self.late,
            "queued": bool(self.queue) or self.asking,
            "resend": {"message_id": retry.message_id, "target": self.prefs.primary}
            if retry
            else None,
            "native": os.name == "nt" and not self.demo,
        }

    async def _probe(self, engine, generation=None):
        bucket = quota_bucket(engine)
        try:
            while True:
                before = self.spent.get(bucket, 0)
                q = await self.provider.check_quota(bucket)
                if self.spent.get(bucket, 0) == before:
                    break
        except BaseException as exc:
            # A failed forced refresh must invalidate even a still-young cached reading.
            if generation is None or generation == self.generation:
                self.quota.pop(bucket, None)
                self.check_time.pop(bucket, None)
                if (
                    self.active
                    and self.prefs.routing
                    and bucket == quota_bucket(self.prefs.advisor)
                    and bucket != quota_bucket(self.prefs.primary)
                    and isinstance(exc, Exception)
                ):
                    primary_label = engine_name(
                        self.prefs.primary, self.prefs.effort_for(self.prefs.primary)
                    )
                    deep_label = engine_name(
                        self.prefs.advisor, self.prefs.effort_for(self.prefs.advisor)
                    )
                    reason = str(exc) if isinstance(exc, Problem) else f"{deep_label} 额度无法确认"
                    self.deep_notice = (
                        f"深度搭档额度检查未通过（{reason}），不会自动转发给 API 主聊。"
                        if is_api(self.prefs.primary)
                        else f"深度搭档额度检查未通过（{reason}），关键疑点将先由 {primary_label} 回应。"
                    )
            raise
        if generation is None or generation == self.generation:
            self.quota[bucket] = q
            self.check_time[bucket] = time.time()
            if (
                self.active
                and self.prefs.routing
                and bucket == quota_bucket(self.prefs.advisor)
                and (
                    not isinstance(self.provider, Standby)
                    or self.provider.ready(
                        self.prefs.advisor, effort=self.prefs.effort_for(self.prefs.advisor)
                    )
                )
            ):
                self.deep_notice = ""
        return q

    def _probe_task(self, engine, generation=None):
        bucket = quota_bucket(engine)
        task = self.probes.get(bucket)
        if not task or task.done():
            task = asyncio.create_task(self._probe(bucket, generation=generation))
            # Retrieve exceptions even for a speculative check. Never log account data.
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            self.probes[bucket] = task
        return task

    async def meter(self, engine, *, force=False, generation=None):
        bucket = quota_bucket(engine)
        pending = self.probes.get(bucket)
        if pending is not None and not pending.done():
            return await asyncio.shield(pending)
        if not force and self._quota_current(bucket):
            return self.quota[bucket]
        return await asyncio.shield(self._probe_task(bucket, generation=generation))

    async def _dispatch_quota(self, engine, generation):
        """Wait for any in-flight refresh and use the newest committed sample."""
        if is_api(engine):
            if engine not in self.api_targets:
                raise Problem("API 模型未确认，未发送。", 403)
            self.api_targets[engine].require_key()
            return None
        bucket = quota_bucket(engine)
        await self.meter(engine, generation=generation)
        while (pending := self.probes.get(bucket)) is not None and not pending.done():
            await asyncio.shield(pending)
        if not self._quota_current(bucket):
            raise SubscriptionStop("无法确认最新订阅余量，未发送本次请求。")
        return self.quota[bucket]

    async def check(self, engine):
        if self.demo:
            raise Problem("练习模式不访问订阅。")
        if is_api(engine):
            raise Problem("API 用量按请求统计。", 422)
        return asdict(await self.meter(engine, force=True))

    async def enable(self, data: Start):
        async with self.lock:
            if not data.confirm:
                raise Problem("请先确认使用所选搭档。", 422)
            current = self.ledger.current()
            if current["id"] != data.case_id or current["truth"]:
                raise Problem("案件已经切换或揭晓，请选择进行中的案件。")
            targets = self.catalog.validate(data)
            await self._stop("陪玩已关闭。")
            owner = single_watcher(self.ledger.path.with_name("companion.lock"))
            if not owner.__enter__():
                owner.__exit__(None, None, None)
                raise Problem("另一个同席服务正在陪玩，请先在那里关闭。")
            self.owner = owner
            try:
                self.db.save(data.prefs)
                self.prefs = data.prefs
                self.api_targets = targets
                self.seq = current["counter"]
                self.cid = current["id"]
                self.pace = Rhythm(self.prefs.pace, self.prefs.per_hour)
                self.loop = asyncio.get_running_loop()
                self.last_arrival = 0.0
                self.frame_starts.clear()
                self.active = True
                self.next_attempt = 0.0
                self.consecutive_errors = 0
                self.deep_errors = 0
                self.warning = ""
                self.deep_notice = ""
                if hasattr(self.overlay, "error"):
                    self.overlay.error = ""
                self.skipped = self.late = self.panel_only = 0
                self.automatic = self.on_time = self.deep_count = self.deep_elapsed_ms = 0
                self.speaking = None
                prior = [m for m in self.db.chat(self.cid, 10) if m["role"] == "partner"]
                self.last_partner_text = prior[-1]["text"] if prior else ""
                if not self.demo:
                    await asyncio.to_thread(
                        self.quick_reply.configure,
                        active=True,
                        hotkey=self.prefs.reply_hotkey,
                    )
                else:
                    await asyncio.to_thread(self.quick_reply.configure, active=False, hotkey="")
                self.info = "演示中，全程离线。" if self.demo else "正在连接搭档并核对额度…"
                self.task = asyncio.create_task(self._listen(self.generation))
            except BaseException:
                self._release()
                raise
        return {"active": True, "case_id": self.cid}

    def _release(self):
        self.active = False
        self.api_targets = {}
        self.loop = None
        self.busy = False
        self.speaking = None
        if self.review and not self.review.done():
            self.review.cancel()
        self.queue.clear()
        self.retry = None
        self.asking = False
        self.overlay.hide()
        if hasattr(self.quick_reply, "signal_stop"):
            self.quick_reply.signal_stop()
        else:
            self.quick_reply.stop()
        if self.owner is not None:
            self.owner.__exit__(None, None, None)
            self.owner = None

    async def _stop(self, message):
        self.generation += 1
        self.active = False
        self.queue.clear()
        self.overlay.hide()
        await asyncio.to_thread(self.quick_reply.stop)
        jobs = [
            t
            for t in [self.task, self.review, *self.probes.values()]
            if t is not None and not t.done()
        ]
        for t in jobs:
            t.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        self.task = None
        self.review = None
        self.probes.clear()
        if isinstance(self.provider, Standby):
            await self.provider.close()
        self._release()
        self.warning = ""
        self.deep_notice = ""
        self.last_partner_text = ""
        self.info = message

    async def stop(self, message="已暂停陪玩，保留聊天记录。"):
        async with self.lock:
            await self._stop(message)
            return {"active": False}

    def ask(self, msg: Chat):
        if self.cid != msg.case_id or not self._valid(self.generation):
            raise Problem("请先在当前案件中开启陪玩。")
        deep = self.prefs.routing and self.prefs.route_questions
        target = self.prefs.advisor if deep else self.prefs.primary
        if deep and self.deep_errors >= 2:
            target = "local"
        if msg.target is not None and msg.target != target:
            raise Problem("追问搭档已切换，留言未发送。请核对接收方。", 409)
        if self.queue or self.asking:
            raise Problem("先等豆子看完上一条留言。", 429)
        current = self._observations(1)
        if not current:
            raise Problem("先等一句对白，或在手记中补录已见内容。")
        mid = self.db.append(self.cid, "player", "question", msg.text)
        return self._enqueue(_Question(mid, msg.text, time.monotonic(), current[-1]["seq"]))

    def resend(self, data: Resend):
        """Only the current, explicitly chosen failed message can go to the primary."""
        if (
            self.retry is None
            or data.message_id != self.retry.message_id
            or data.case_id != self.cid
            or not self._valid(self.generation)
            or data.target != self.prefs.primary
            or self.queue
            or self.asking
        ):
            raise Problem("这条留言已处理或搭档已切换，请刷新面板。")
        return self._enqueue(replace(self.retry, resend=True, at=time.monotonic()))

    def _enqueue(self, turn):
        self.retry = None
        if self.review and not self.review.done():
            self.review.cancel()
        self.queue.append(turn)
        self.wake.set()
        return {"queued": True}

    def _observations(self, limit=0):
        with self.ledger.active(self.cid) as (db, _):
            sources = ("ocr", "player", "bridge") if self.prefs.bridge else ("ocr", "player")
            sql = (
                """SELECT * FROM events WHERE case_id=? AND superseded_by IS NULL
                AND kind IN ('line','testimony','evidence','scene','choice')
                AND source IN ("""
                + ",".join("?" for _ in sources)
                + """)
                AND (confidence IS NULL OR confidence>=0.8) ORDER BY seq DESC"""
            )
            rows = db.execute(sql, (self.cid, *sources))
            out = []
            for row in rows:
                if NOISE.fullmatch(row["text"]):
                    continue
                out.append(as_event(row))
                if limit and len(out) >= limit:
                    break
            return out[::-1]

    def _valid(self, generation):
        if generation != self.generation or not self.active:
            return False
        case = self.ledger.current()
        return case["id"] == self.cid and not case["truth"]

    def _unchanged(self, scene):
        with self.ledger.active(self.cid) as (db, _):
            return all(
                self.ledger._get(db, self.cid, e["seq"])["superseded_by"] is None for e in scene
            )

    def _ingest(self, now):
        current = self.ledger.current()
        if current["id"] != self.cid or current["truth"]:
            raise BudgetStop("案件已切换或揭晓，已暂停陪玩。")
        if current["counter"] <= self.seq:
            return
        recent = self._observations(320)
        wall = time.time()
        for n, row in enumerate(recent):
            age = max(0.0, wall - row["at"] / 1000)
            if row["seq"] > self.seq and age < 60:
                self.pace.hear(
                    row,
                    recent[:n],
                    now - age,
                    bridge=self.prefs.bridge,
                    settled=row["source"] == "ocr" or row["source"] == "player",
                )
                self.last_arrival = now
        self.seq = current["counter"]

    def _fresh(self, beat, scene, *, delivered=False):
        if beat.mode == "answer":
            return
        focus = next(e for e in scene if e["seq"] == beat.seq)
        cross_dialogue = delivered and not self.prefs.late_to_panel
        max_age = 60000 if cross_dialogue else 45000
        if self.queue or time.time() * 1000 - focus["at"] > max_age:
            raise LateComment
        if focus["source"] == "ocr" and status(self.ledger)["state"] != "live":
            raise LateComment
        # Before calling the model, stay tight so we never start work on stale lines.
        # Once a reply is already back in cross-dialogue mode, allow fast readers more headroom.
        if cross_dialogue:
            maximum = 30
        else:
            maximum = 12 if beat.mode == "clue" and beat.score >= 7 else 7
        if self.ledger.current()["counter"] - beat.seq > maximum:
            recent = self._observations(maximum + 1)
            if len(recent) > maximum and recent[0]["seq"] > beat.seq:
                raise LateComment

    async def _available(self, generation=None):
        quota = await self._dispatch_quota(self.prefs.primary, generation)
        self.db.check_request(self.cid, self.prefs, self.prefs.primary, False, quota)

    def _watch_deep_slot(self, task, generation, deep_engine):
        def done(job):
            if (
                generation != self.generation
                or not self.active
                or not self.prefs.routing
                or self.deep_errors >= 2
            ):
                return
            if job.cancelled():
                return
            exc = job.exception()
            if exc is None:
                if self._quota_current(deep_engine):
                    self.deep_notice = ""
                return
            primary_label = engine_name(
                self.prefs.primary, self.prefs.effort_for(self.prefs.primary)
            )
            deep_label = engine_name(deep_engine, self.prefs.effort_for(deep_engine))
            reason = str(exc) if isinstance(exc, Problem) else f"{deep_label} 连接未就绪"
            self.deep_notice = (
                f"深度搭档预热未就绪（{reason}），不会自动转发给 API 主聊。"
                if is_api(self.prefs.primary)
                else f"深度搭档预热未就绪（{reason}），关键疑点将先由 {primary_label} 回应。"
            )

        task.add_done_callback(done)

    def _prepare_slot(self, engine, generation, *, deep=False):
        if not isinstance(self.provider, Standby):
            return None
        task = self.provider.prepare(engine, effort=self.prefs.effort_for(engine))
        if deep:
            self._watch_deep_slot(task, generation, engine)
        return task

    def _warm_deep(self, generation):
        if not self.prefs.routing or self.demo or is_api(self.prefs.advisor):
            return
        deep_engine = self.prefs.advisor
        self._prepare_slot(deep_engine, generation, deep=True)
        if quota_bucket(deep_engine) != quota_bucket(self.prefs.primary):
            self._probe_task(deep_engine, generation=generation)

    async def _call(
        self,
        engine,
        text,
        advisor,
        scene,
        generation,
        beat,
        *,
        status_text=None,
        wrap_dispatched=False,
    ):
        if self.demo:
            raise Problem("演练不访问订阅。")
        effort = self.prefs.effort_for(engine)
        bucket = quota_bucket(engine)
        if is_api(engine):
            q = await self._dispatch_quota(engine, generation)
        elif isinstance(self.provider, Standby):
            self.provider.prepare(engine, effort=effort)
            # Overlap connection and meter I/O. A refresh may replace the sample while warming.
            await self.meter(engine, generation=generation)
            for _ in range(2):
                await self.provider.wait_ready(engine, effort=effort)
                q = await self._dispatch_quota(engine, generation)
                if self.provider.ready(engine, effort=effort):
                    break
                # A client can exit while a forced meter refresh is pending.
                # Reconnect once, then revalidate quota before counting a request.
            else:
                raise Problem("连接已断开，本次未发送。", 503)
        else:
            q = await self._dispatch_quota(engine, generation)
        if not self._valid(generation) or not self._unchanged(scene):
            raise _StaleTurn
        self._fresh(beat, scene)
        rid = self.db.begin_request(self.cid, self.prefs, engine, advisor, q)
        if status_text is not None:
            self.info = status_text
        elif not advisor:
            self.info = engine_name(engine, effort) + " 看到了，正在想…"
        result = None
        outcome = "error"
        try:
            if is_api(engine):
                result = await api_comment(
                    self.api_targets[engine], engine, text, transport=self.api_transport
                )
            elif isinstance(self.provider, Standby):
                result = await self.provider.generate(engine, text, effort=effort, ready_only=True)
            else:
                result = await self.provider.generate(engine, text)
            outcome = "spoken" if result.text else "quiet"
            if wrap_dispatched:
                self.deep_errors = 0
            return result
        except Problem as exc:
            if wrap_dispatched:
                self.deep_errors += 1
                raise _DispatchedError(exc) from exc
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            self.db.finish(
                rid, outcome, result.total if result else None, result.cached if result else 0
            )
            # Avoid charging another generation against a known-stale quota sample.
            if not is_api(engine):
                self.check_time[bucket] = 0
                self.spent[bucket] = self.spent.get(bucket, 0) + 1
            if not is_api(engine) and self.active and generation == self.generation:
                self._probe_task(bucket, generation=generation)
                if (
                    outcome in ("spoken", "quiet", "error")
                    and (not advisor or self.prefs.routing)
                    and not (wrap_dispatched and self.deep_errors >= 2)
                    and isinstance(self.provider, Standby)
                ):
                    self._prepare_slot(
                        engine, generation, deep=bool(advisor and self.prefs.routing)
                    )

    async def _review(self, beat, scene, generation, posted):
        """A second reading must never delay the main speaker or take over the caption."""
        t = time.monotonic()
        try:
            idea = await self._call(
                self.prefs.advisor,
                prompt(scene, beat, [], advisor=True),
                True,
                scene,
                generation,
                beat,
            )
            main_id = await asyncio.shield(posted)
            if not main_id or not self._valid(generation) or not self._unchanged(scene):
                return
            self._fresh(beat, scene, delivered=True)
            prior = self.db.chat(self.cid, 10, public=True)
            clean = clean_reply(idea, scene, prior)
            if not clean or not prior or prior[-1]["id"] != main_id:
                return
            text, refs = clean
            if not set(refs).difference(prior[-1]["refs"]):
                return
            self.db.append(
                self.cid,
                "partner",
                "review",
                text,
                refs,
                self.prefs.advisor,
                round((time.monotonic() - t) * 1000),
            )
        except (LateComment, _StaleTurn):
            return
        except BudgetStop as exc:
            self.warning = "仅主聊。" + str(exc)
        except Problem:
            self.warning = "这次协助未完成，主聊不受影响。"
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Second opinion unavailable (%s)", type(exc).__name__)
            self.warning = "协助暂时不可用，主聊不受影响。"

    async def _speak(self, beat, generation, question="", asked_at=None, *, turn=None):
        t = time.monotonic()
        posted = None
        fallback_delivered = ""
        fallback_unmet = ""
        self.busy = True
        try:
            resend = bool(turn and turn.resend)
            deep = not resend and is_deep_turn(self.prefs, beat, question)
            records = self._observations()
            scene = select_scene(records, beat, question, deep=deep)
            if not scene:
                if question:
                    self.info = "原文已更正，留言未发送。请核对后重新提问。"
                return
            if self.demo:
                await self._rehearse(scene, beat, question, generation, deep=deep)
                return
            focus = next(e for e in scene if e["seq"] == beat.seq)
            observed = self.frame_starts.get(beat.seq, t - max(0, time.time() - focus["at"] / 1000))
            started = (asked_at or t) if question else observed
            self._fresh(beat, scene)
            recipient = self.prefs.advisor if deep else self.prefs.primary
            # Manual hand-off sends only this question and its evidence, no chat history.
            chat = (
                []
                if resend
                else self.db.chat(
                    self.cid, 10, public=not question, recipient=recipient if question else None
                )
            )
            if self.prefs.reviewing and beat.score >= 8 and t - self.last_advice > 180:
                await self._available(generation)
                self.last_advice = t
                self._fresh(beat, scene)
                self.warning = ""
                posted = asyncio.get_running_loop().create_future()
                self.review = asyncio.create_task(self._review(beat, scene, generation, posted))
            if not self._valid(generation):
                return
            used_deep = False
            result = None
            primary_label = engine_name(
                self.prefs.primary, self.prefs.effort_for(self.prefs.primary)
            )
            if deep:
                deep_engine = self.prefs.advisor
                deep_label = engine_name(deep_engine, self.prefs.effort_for(deep_engine))
                self.speaking = {"engine": deep_engine, "deep": True}
                try:
                    if self.deep_errors >= 2:
                        raise BudgetStop("深度搭档连续两次生成失败，已暂停")
                    result = await self._call(
                        deep_engine,
                        prompt(scene, beat, chat, question=question, deep=True),
                        True,
                        scene,
                        generation,
                        beat,
                        status_text=f"深度搭档 {deep_label} 正在推理…",
                        wrap_dispatched=True,
                    )
                    used_deep = True
                    self.warning = ""
                    self.deep_notice = ""
                except (BudgetStop, Problem) as exc:
                    if not self._valid(generation):
                        raise
                    if isinstance(exc, SubscriptionStop) and (
                        quota_bucket(deep_engine) == quota_bucket(self.prefs.primary)
                    ):
                        self.warning = ""
                        raise
                    if question:
                        self.retry = turn
                        self.warning = f"追问未发送，未转交主聊。{exc}"
                        self.info = "留言已保存在本机。"
                        return
                    if is_api(self.prefs.primary):
                        self.warning = f"深度搭档暂不可用，未自动改发给 API 主聊。{exc}"
                        self.info = "正在看新对白"
                        return
                    interim, fallback_delivered, fallback_unmet = _fallback_copy(exc, primary_label)
                    self.warning = interim
                    scene = select_scene(records, beat, deep=False) or scene
                except _DispatchedError as err:
                    if not self._valid(generation) or not self._unchanged(scene):
                        return
                    paused = "连续两次生成失败，已暂停深度搭档。" if self.deep_errors >= 2 else ""
                    if question:
                        self.retry = turn
                        self.warning = (
                            f"{deep_label} 回应中断，可能已计入用量。未转交主聊。{paused}"
                        )
                        self.info = "留言已保存在本机。"
                    else:
                        self.warning = (
                            f"深度搭档本次生成未完成，已跳过以避免重复消耗。{paused or err.problem}"
                        )
                        self.info = "正在看新对白"
                    return
            if not used_deep:
                if not self._valid(generation):
                    return
                self.speaking = {"engine": self.prefs.primary, "deep": False}
                try:
                    result = await self._call(
                        self.prefs.primary,
                        prompt(scene, beat, chat, question=question),
                        False,
                        scene,
                        generation,
                        beat,
                    )
                except BudgetStop:
                    if fallback_unmet:
                        self.warning = ""
                    raise
                except Problem:
                    if fallback_unmet:
                        self.warning = fallback_unmet
                    raise
            if not self._valid(generation):
                return
            if not used_deep:
                self.consecutive_errors = 0
                if question:
                    self.warning = ""
            speaker_engine = self.prefs.advisor if used_deep else self.prefs.primary
            clean = clean_reply(result, scene, chat, question=bool(question), deep=used_deep)
            if not clean:
                self.skipped += 1
                if fallback_unmet:
                    self.warning = fallback_unmet
                self.info = (
                    "没有足够依据，先看看下一句。"
                    if not question
                    else "回答缺少可核对的依据，请换个问法。"
                )
                return
            text, refs = clean
            if not self._unchanged(scene):
                if fallback_unmet:
                    self.warning = ""
                self.info = "原文已经校对，已撤下旧短评。"
                return
            self._fresh(beat, scene, delivered=True)
            # A polling tick can observe the commit before the capture thread's
            # callback runs. Include the frame even if it arrived during generation.
            if not question:
                started = min(started, self.frame_starts.get(beat.seq, started))
            elapsed = time.monotonic() - started
            elapsed_ms = round(elapsed * 1000)
            kind = "answer" if question else beat.mode
            main_id = self.db.append(
                self.cid,
                "partner",
                kind,
                text,
                refs,
                speaker_engine,
                elapsed_ms,
                deep=used_deep,
                answered_id=turn.message_id if turn else None,
            )
            self.last_partner_text = text
            if fallback_delivered:
                self.warning = fallback_delivered
            if posted:
                posted.set_result(main_id)
            if used_deep:
                self.deep_count += 1
                self.deep_elapsed_ms += elapsed_ms
            elif not question:
                self.automatic += 1
                self.on_time += int(elapsed <= TARGET_SECONDS)
            self.info = "正在看新对白"
            moved = (
                not question
                and self.prefs.late_to_panel
                and elapsed > TARGET_SECONDS
                and any(e["seq"] > beat.seq for e in self._observations(1))
            )
            if moved:
                self.panel_only += 1
                self.info = "已经翻到下一句，上一条短评留在聊天里。"
            elif status(self.ledger)["state"] == "live":
                if used_deep:
                    self.overlay.show(
                        text,
                        kind,
                        refs,
                        self.prefs,
                        speaker=f"豆子 · {short_name(speaker_engine)}",
                        deep=True,
                    )
                else:
                    self.overlay.show(text, kind, refs, self.prefs)
        except _StaleTurn:
            if fallback_unmet:
                self.warning = ""
            self.info = "记录已更正或案件已改变，取消本次发言。"
        except LateComment:
            if fallback_unmet:
                self.warning = fallback_unmet
            self.late += 1
            self.info = "剧情已变化或有新留言，跳过上一条评论。"
        finally:
            if posted and not posted.done():
                posted.set_result(None)
                self.review.cancel()
            self.speaking = None
            self.busy = False

    async def _rehearse(self, scene, beat, question, generation, *, deep=False):
        await asyncio.sleep(0.65)
        if not self._valid(generation):
            return
        rows = {e["seq"]: e for e in scene}
        if 1 in rows and 2 in rows and "钟芯" in rows[2]["text"]:
            text = (
                "我也想查那段录音。先别认定阿穗说谎，她听见的未必是那口钟。"
                if question
                else "等下，钟芯都被拆走了，她听到的九声钟响是从哪儿来的？"
            )
            refs = [1, 2]
        else:
            text = "这句先记下吧。等有第二条说法，再对照着看。"
            refs = [beat.seq]
        self.db.append(
            self.cid,
            "partner",
            "answer" if question else "clue",
            text,
            refs,
            "demo",
            650,
            deep=deep,
        )
        self.last_partner_text = text
        if deep and self.prefs.advisor:
            self.deep_count += 1
            self.deep_elapsed_ms += 650
            deep_label = engine_name(self.prefs.advisor, self.prefs.effort_for(self.prefs.advisor))
            self.info = f"演示深度回应已送达（模拟 {deep_label}）。试着回复豆子。"
        else:
            self.info = "演示短评已送达。试着回复豆子。"

    async def _listen(self, generation):
        try:
            if not self.demo:
                effort = self.prefs.effort_for(self.prefs.primary)
                if not is_api(self.prefs.primary) and isinstance(self.provider, Standby):
                    self.provider.prepare(self.prefs.primary, effort=effort)
                if self.prefs.routing:
                    self._warm_deep(generation)
                await self._available(generation)
                if not is_api(self.prefs.primary) and isinstance(self.provider, Standby):
                    await self.provider.wait_ready(self.prefs.primary, effort=effort)
                self.info = "正在看新对白"
            elif self.seq and not self.db.chat(self.cid, 1):
                await asyncio.sleep(1)
                records = self._observations()
                if records:
                    await self._speak(Beat(records[-1]["seq"], "clue", 7, "练习"), generation)
            elif self.demo:
                self.info = "演练中，可以继续回复豆子。"
            while self.active and generation == self.generation:
                self.wake.clear()
                now = time.monotonic()
                self._ingest(now)
                buckets = {quota_bucket(self.prefs.primary)}
                if self.prefs.routing and self.deep_errors < 2:
                    buckets.add(quota_bucket(self.prefs.advisor))
                for bucket in buckets - {"api"}:
                    checked = self.check_time.get(bucket, 0)
                    if (
                        not self.demo
                        and isinstance(self.provider, Standby)
                        and checked
                        and time.time() - checked > 60
                        and (now - self.last_arrival < 65 or status(self.ledger)["state"] == "live")
                    ):
                        self._probe_task(bucket, generation=generation)
                auto = self.pace.take(now) if now >= self.next_attempt and not self.queue else None
                if auto or self.queue:
                    turn = self.queue.popleft() if self.queue else None
                    self.asking = turn is not None
                    if turn:
                        self.pace.discard(now)
                        auto = Beat(turn.focus, "answer", 1, "玩家的留言")
                    try:
                        if turn:
                            await self._speak(auto, generation, turn.text, turn.at, turn=turn)
                        else:
                            await self._speak(auto, generation)
                    except BudgetStop:
                        raise
                    except Problem as exc:
                        self.consecutive_errors += 1
                        self.next_attempt = time.monotonic() + 60
                        self.info = str(exc)
                        if self.consecutive_errors >= 2:
                            raise BudgetStop("连续两次未完成，已暂停。" + str(exc)) from exc
                    finally:
                        self.asking = False
                if self.queue:
                    continue
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), 0.45)
        except Problem as exc:
            self.info = str(exc)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Companion stopped (%s)", type(exc).__name__)
            self.info = "陪玩意外停止，请检查订阅或重新开启。"
        finally:
            if generation == self.generation:
                self.active = False
                await asyncio.to_thread(self.quick_reply.stop)
                jobs = [
                    t
                    for t in [self.review, *self.probes.values()]
                    if t is not None and not t.done()
                ]
                for t in jobs:
                    t.cancel()
                if jobs:
                    await asyncio.gather(*jobs, return_exceptions=True)
                self.review = None
                self.probes.clear()
                self._release()
                if isinstance(self.provider, Standby):
                    await self.provider.close()
