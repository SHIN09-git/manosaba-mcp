"""The companion has its own conversation and an account-wide usage ledger.

Guesses, MCP notes and OCR are deliberately never edited by this code.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .models import Positive, Strict
from .quick_reply import normalize_hotkey
from .store import Ledger, Problem
from .subscriptions import (
    Effort,
    Engine,
    NeonEffort,
    Quota,
    default_effort,
    engine_name,
    is_api,
    quota_bucket,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS companion_chat (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES cases(id),
    role TEXT NOT NULL,
    mode TEXT NOT NULL,
    text TEXT NOT NULL,
    refs TEXT NOT NULL,
    provider TEXT,
    elapsed_ms INTEGER,
    deep INTEGER NOT NULL DEFAULT 0,
    at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_by_case ON companion_chat(case_id,id);
CREATE TABLE IF NOT EXISTS companion_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL,
    provider TEXT NOT NULL, advisor INTEGER NOT NULL,
    tokens INTEGER, cached INTEGER NOT NULL DEFAULT 0, outcome TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS companion_by_time ON companion_requests(at);
CREATE TABLE IF NOT EXISTS companion_allowance (
    provider TEXT PRIMARY KEY,
    reset INTEGER NOT NULL, initial REAL NOT NULL, lowest REAL NOT NULL
);
"""


AdvisorMode = Literal["review", "route"]
RouteSensitivity = Literal["focused", "active"]
OverlayStyle = Literal["transparent", "card"]


class Preferences(Strict):
    primary: Engine = "neon"
    advisor: Engine | None = None
    advisor_mode: AdvisorMode = "review"
    route_sensitivity: RouteSensitivity = "focused"
    route_questions: bool = Field(default=True, strict=True)
    neon_effort: NeonEffort = "high"
    helium_effort: NeonEffort = "high"
    efforts: dict[Engine, Effort] = Field(default_factory=dict, max_length=2)
    pace: Literal["quiet", "normal", "lively", "chatty"] = "normal"
    position: Literal["random", "right", "left", "panel"] = "random"
    overlay_style: OverlayStyle = "transparent"
    typewriter: bool = Field(default=True, strict=True)
    reply_hotkey: str = Field(default="B", max_length=24)
    seconds: int = Field(default=10, strict=True, ge=5, le=25)
    late_to_panel: bool = Field(default=False, strict=True)
    per_hour: int = Field(default=30, strict=True, ge=1, le=240)
    advice_per_hour: int = Field(default=3, strict=True, ge=1, le=10)
    deep_per_hour: int = Field(default=12, strict=True, ge=1, le=80)
    astra_week: int = Field(default=10, strict=True, ge=1, le=95)
    neon_week: int = Field(default=70, strict=True, ge=1, le=95)
    third_week: int = Field(default=10, strict=True, ge=1, le=95)
    api_per_hour: int = Field(default=12, strict=True, ge=1, le=240)
    bridge: bool = Field(default=False, strict=True)

    @field_validator("reply_hotkey")
    @classmethod
    def check_hotkey(cls, value: str) -> str:
        return normalize_hotkey(value)

    @property
    def routing(self) -> bool:
        return self.advisor is not None and self.advisor_mode == "route"

    @property
    def reviewing(self) -> bool:
        return self.advisor is not None and self.advisor_mode == "review"

    def effort_for(self, engine: Engine) -> Effort:
        if engine == "helium":
            return self.helium_effort
        if engine == "neon":
            return self.neon_effort
        return self.efforts.get(engine, default_effort(engine))

    @model_validator(mode="after")
    def different(self):
        if self.primary == self.advisor:
            raise ValueError("主聊与深度/协助搭档应使用不同的模型。")
        for key in self.efforts:
            if key not in (self.primary, self.advisor) or key in ("neon", "helium") or is_api(key):
                raise ValueError("请只指定当前搭档支持的思考档位。")
        return self


class Start(Strict):
    case_id: Positive
    prefs: Preferences
    confirm: bool = Field(strict=True)
    confirm_api: bool = Field(default=False, strict=True)


class Chat(Strict):
    case_id: Positive
    text: str = Field(min_length=1, max_length=360)
    target: Engine | Literal["local"] | None = None


class Resend(Strict):
    case_id: Positive
    message_id: Positive
    target: Engine


class BudgetStop(Problem):
    pass


class SubscriptionStop(BudgetStop):
    """Affects both seats if their underlying subscription is the same."""


def subscription_window(prefs, provider, quota, row, now):
    """Use the same balance checks for the UI and the atomic reservation."""
    label = engine_name(provider, prefs.effort_for(provider))
    week = {"astra": prefs.astra_week, "neon": prefs.neon_week, "agy-third": prefs.third_week}[
        quota_bucket(provider)
    ]
    if quota.reset <= now or (quota.short_reset is not None and quota.short_reset <= now):
        raise SubscriptionStop(label + " 额度正在重置，请重新检查。")
    if quota.weekly <= 2 or (quota.short is not None and quota.short <= 5):
        raise SubscriptionStop(label + " 订阅余量太低，已保留最后的额度。")
    if row and row["reset"] > now:
        initial = row["initial"]
        low = min(row["lowest"], quota.weekly)
        reset = row["reset"]
    else:
        initial = low = quota.weekly
        reset = quota.reset
    if initial - low >= week - 0.0001:
        raise SubscriptionStop(f"{label} 已达到本周 {week} 个百分点的保护线。")
    return reset, initial, low


class CompanionStore:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger
        with ledger.connect() as db:
            db.executescript(SCHEMA)
            cols = {r["name"] for r in db.execute("PRAGMA table_info(companion_chat)")}
            if "deep" not in cols:
                try:
                    db.execute(
                        "ALTER TABLE companion_chat ADD COLUMN deep INTEGER NOT NULL DEFAULT 0"
                    )
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise

    def load(self):
        with self.ledger.connect() as db:
            saved = db.execute(
                "SELECT value FROM state WHERE key='companion_preferences'"
            ).fetchone()
        if not saved:
            return Preferences()
        try:
            return Preferences.model_validate_json(saved[0])
        except ValueError:
            try:
                raw = json.loads(saved[0])
                if isinstance(raw, dict):
                    known = {k: v for k, v in raw.items() if k in Preferences.model_fields}
                    return Preferences.model_validate(known)
            except (ValueError, TypeError):
                return Preferences()
            return Preferences()

    def save(self, prefs: Preferences):
        with self.ledger.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO state VALUES('companion_preferences',?)",
                (prefs.model_dump_json(),),
            )

    def chat(self, cid, limit=50, *, public=False, recipient=None):
        with self.ledger.active(cid) as (db, case):
            shared = "mode IN ('remark','clue','moment','review')"
            where = ""
            args = [case["id"]]
            if public:
                where = f" AND {shared}"
            elif recipient is not None:
                # Legacy private messages with no recorded destination stay local.
                where = f" AND ({shared} OR provider=?)"
                args.append(recipient)
            rows = db.execute(
                "SELECT * FROM companion_chat WHERE case_id=?"
                + where
                + " ORDER BY id DESC LIMIT ?",
                (*args, limit),
            )
            return [
                {**dict(r), "refs": json.loads(r["refs"]), "deep": bool(r["deep"])} for r in rows
            ][::-1]

    def append(
        self,
        cid,
        role,
        mode,
        text,
        refs=(),
        provider=None,
        elapsed_ms=None,
        *,
        deep=False,
        answered_id=None,
    ):
        now = int(time.time() * 1000)
        with self.ledger.active(cid, write=True) as (db, case):
            if case["truth"] and mode not in ("question", "answer"):
                raise Problem("本案已揭晓。")
            for seq in refs:
                if self.ledger._get(db, cid, seq)["superseded_by"]:
                    raise Problem("引用已校对，请重新查看。")
            if answered_id is not None:
                # Only completed exchanges may become context for the same partner.
                db.execute(
                    """UPDATE companion_chat SET provider=?
                       WHERE case_id=? AND id=? AND role='player' AND mode='question'
                       AND provider IS NULL""",
                    (provider, cid, answered_id),
                )
            out = db.execute(
                """INSERT INTO companion_chat
                (case_id,role,mode,text,refs,provider,elapsed_ms,deep,at) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    cid,
                    role,
                    mode,
                    text,
                    json.dumps(list(refs)),
                    provider,
                    elapsed_ms,
                    int(bool(deep)),
                    now,
                ),
            )
            return out.lastrowid

    def check_request(
        self, cid, prefs: Preferences, provider: Engine, advisor: bool, quota: Quota | None
    ):
        """Check without starting the weekly clock or consuming a request."""
        self._request(cid, prefs, provider, advisor, quota, reserve=False)

    def begin_request(
        self, cid, prefs: Preferences, provider: Engine, advisor: bool, quota: Quota | None
    ):
        """Reserve one attempt before generation. All attempts count, even silence/timeouts."""
        return self._request(cid, prefs, provider, advisor, quota, reserve=True)

    def _request(self, cid, prefs, provider, advisor, quota, *, reserve):
        now = int(time.time())
        cap = (
            (prefs.deep_per_hour if prefs.routing else prefs.advice_per_hour)
            if advisor
            else prefs.per_hour
        )
        bucket = quota_bucket(provider)
        with self.ledger.active(cid, write=reserve) as (db, case):
            if case["truth"]:
                raise BudgetStop("本案已揭晓，已暂停陪玩。")
            count = db.execute(
                "SELECT count(*) FROM companion_requests WHERE advisor=? AND at>?",
                (int(advisor), now - 3600),
            ).fetchone()[0]
            if count >= cap:
                role = ("深度推理" if prefs.routing else "协助") if advisor else "主聊"
                raise BudgetStop(f"本小时{role}请求已经用完，稍后再试。")
            if is_api(provider):
                count = db.execute(
                    "SELECT count(*) FROM companion_requests WHERE provider LIKE 'api:%' AND at>?",
                    (now - 3600,),
                ).fetchone()[0]
                if count >= prefs.api_per_hour:
                    raise BudgetStop("本小时 API 请求已达上限。")
            else:
                if quota is None:
                    raise SubscriptionStop("无法确认最新订阅余量，未发送本次请求。")
                row = db.execute(
                    "SELECT * FROM companion_allowance WHERE provider=?", (bucket,)
                ).fetchone()
                reset, initial, low = subscription_window(prefs, provider, quota, row, now)
                if reserve:
                    db.execute(
                        "INSERT OR REPLACE INTO companion_allowance VALUES(?,?,?,?)",
                        (bucket, reset, initial, low),
                    )
            if not reserve:
                return None
            return db.execute(
                """INSERT INTO companion_requests (at,provider,advisor,outcome)
                    VALUES(?,?,?,'pending')""",
                (now, provider, int(advisor)),
            ).lastrowid

    def finish(self, request_id, outcome, tokens=None, cached=0):
        with self.ledger.connect() as db:
            db.execute(
                "UPDATE companion_requests SET outcome=?,tokens=?,cached=? WHERE id=?",
                (outcome, tokens, cached, request_id),
            )

    def usage(self):
        now = int(time.time())
        with self.ledger.connect() as db:
            row = db.execute(
                """SELECT count(*)-coalesce(sum(advisor),0) AS main,
                     coalesce(sum(advisor),0) AS advisor,
                     count(CASE WHEN provider LIKE 'api:%' THEN 1 END) AS api,
                     coalesce(sum(CASE WHEN provider LIKE 'api:%' THEN tokens END),0) AS api_tokens,
                     coalesce(sum(tokens),0) AS tokens,coalesce(sum(cached),0) AS cached,
                     count(*)-count(tokens) AS unknown,
                     min(at) AS oldest FROM companion_requests WHERE at>?""",
                (now - 3600,),
            ).fetchone()
            budget = {
                r["provider"]: dict(r)
                for r in db.execute("SELECT * FROM companion_allowance WHERE reset>?", (now,))
            }
        return {**dict(row), "budget": budget}
