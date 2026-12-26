"""Case-scoped event ledger. All writes and the active case check are one transaction."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from cryptography.fernet import Fernet, InvalidToken

from .config import get_secret
from .models import (
    NOTES,
    OBSERVATIONS,
    Correction,
    Guess,
    Layout,
    NewCase,
    Note,
    Observation,
    Reveal,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  counter INTEGER NOT NULL DEFAULT 0,
  truth TEXT
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  case_id INTEGER NOT NULL REFERENCES cases(id),
  seq INTEGER NOT NULL,
  kind TEXT NOT NULL,
  text TEXT NOT NULL,
  speaker TEXT NOT NULL,
  source TEXT NOT NULL,
  refs TEXT NOT NULL,
  replaces INTEGER,
  superseded_by INTEGER,
  confidence REAL,
  event_key TEXT,
  at INTEGER NOT NULL,
  PRIMARY KEY (case_id, seq),
  UNIQUE (case_id, source, event_key)
);
CREATE INDEX IF NOT EXISTS events_by_kind ON events(case_id,kind,seq);
CREATE INDEX IF NOT EXISTS events_by_speaker ON events(case_id,speaker,seq);
CREATE TABLE IF NOT EXISTS guesses (
  case_id INTEGER NOT NULL REFERENCES cases(id),
  role TEXT NOT NULL CHECK (role in ('player','partner')),
  ciphertext BLOB NOT NULL,
  receipt TEXT NOT NULL UNIQUE,
  at INTEGER NOT NULL,
  PRIMARY KEY (case_id, role)
);
INSERT OR IGNORE INTO cases(id,title,created_at) VALUES(1,'初见',unixepoch());
INSERT OR IGNORE INTO state VALUES('active','1');
"""


class Problem(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def as_event(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["refs"] = json.loads(item["refs"])
    item.pop("event_key", None)
    return item


def parse_cursor(cursor: str, case_id: int, end: int) -> int:
    if cursor == "0":
        return 0
    try:
        case, position = (int(part) for part in cursor.split(":"))
    except (ValueError, AttributeError):
        raise Problem("游标格式应为 案号:记录号，或用 0 从头读取。", 422) from None
    if case != case_id:
        raise Problem("玩家已经切换案件。请清空上案上下文，再不带游标同步。")
    if not 0 <= position <= end:
        raise Problem("游标超出了本案的记录范围。", 422)
    return position


class Ledger:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        self._box = Fernet(get_secret(path.with_name("sealed.key"), encryption=True).encode())

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=8, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            yield db
        finally:
            db.close()

    @contextmanager
    def active(self, expected=None, *, write=False):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            case = db.execute(
                "SELECT * FROM cases WHERE id=(SELECT value FROM state WHERE key='active')"
            ).fetchone()
            if expected is not None and expected != case["id"]:
                raise Problem("案件已切换。请先同步，再操作当前案件。")
            yield db, case
            db.commit()

    def current(self) -> dict:
        with self.active() as (_, case):
            return dict(case)

    def cases(self) -> list[dict]:
        with self.connect() as db:
            return [
                dict(c)
                for c in db.execute(
                    "SELECT id,title,counter,created_at FROM cases ORDER BY id DESC"
                )
            ]

    def switch(self, to: int | NewCase):
        with self.active(write=True) as (db, _):
            if isinstance(to, NewCase):
                num = db.execute(
                    "INSERT INTO cases(title,created_at) VALUES (?,unixepoch())", (to.title,)
                ).lastrowid
            else:
                num = to
            case = db.execute("SELECT * FROM cases WHERE id=?", (num,)).fetchone()
            if not case:
                raise Problem("没有找到这个案件。", 404)
            db.execute("UPDATE state SET value=? WHERE key='active'", (str(num),))
            return dict(case)

    def layout(self) -> Layout:
        with self.connect() as db:
            row = db.execute("SELECT value FROM state WHERE key='layout'").fetchone()
            return Layout.model_validate_json(row[0]) if row else Layout()

    def set_layout(self, layout: Layout):
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO state VALUES ('layout',?)", (layout.model_dump_json(),)
            )

    @staticmethod
    def _get(db, case_id, seq):
        row = db.execute(
            "SELECT * FROM events WHERE case_id=? AND seq=?", (case_id, seq)
        ).fetchone()
        if row is None:
            raise Problem(f"本案没有 #{seq} 这条记录。", 422)
        return row

    def _append(
        self,
        db,
        case,
        *,
        kind,
        text,
        source,
        speaker="",
        refs=(),
        replaces=None,
        confidence=None,
        event_key=None,
    ):
        cid = case["id"]
        if event_key:
            old = db.execute(
                "SELECT * FROM events WHERE case_id=? AND source=? AND event_key=?",
                (cid, source, event_key),
            ).fetchone()
            if old is not None:
                if (kind, text, speaker) != (old["kind"], old["text"], old["speaker"]):
                    raise Problem("这个 event_key 已用于另一条内容。")
                return as_event(old)
        for seq in refs:
            self._get(db, cid, seq)
        new = case["counter"] + 1
        if replaces is not None:
            old = self._get(db, cid, replaces)
            if old["superseded_by"]:
                raise Problem(f"#{replaces} 已被 #{old['superseded_by']} 更新。")
            db.execute(
                "UPDATE events SET superseded_by=? WHERE case_id=? AND seq=?", (new, cid, replaces)
            )
        db.execute(
            """INSERT INTO events(case_id,seq,kind,text,speaker,source,refs,replaces,confidence,
                                  event_key,at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid,
                new,
                kind,
                text,
                speaker,
                source,
                json.dumps(refs),
                replaces,
                confidence,
                event_key,
                int(time.time() * 1000),
            ),
        )
        db.execute("UPDATE cases SET counter=? WHERE id=?", (new, cid))
        return as_event(self._get(db, cid, new))

    def observe(
        self,
        data: Observation,
        source: Literal["player", "ocr", "bridge"] = "bridge",
        confidence: float | None = None,
    ):
        with self.active(data.case_id, write=True) as (db, case):
            return self._append(
                db,
                case,
                kind=data.kind,
                text=data.text,
                speaker=data.speaker,
                source=source,
                event_key=data.event_key,
                confidence=confidence,
            )

    def correct(self, data: Correction):
        with self.active(data.case_id, write=True) as (db, case):
            old = self._get(db, case["id"], data.target)
            if old["kind"] not in OBSERVATIONS:
                raise Problem("只可校对对白、场景、选项、物证和证词。", 422)
            return self._append(
                db,
                case,
                kind=old["kind"],
                source="player",
                text=data.text,
                speaker=data.speaker,
                replaces=data.target,
            )

    def note(self, data: Note, source: Literal["player", "partner"] = "partner"):
        with self.active(data.case_id, write=True) as (db, case):
            if data.replaces:
                old = self._get(db, case["id"], data.replaces)
                if old["kind"] not in NOTES or old["source"] != source:
                    raise Problem("只能更新自己写的笔记。", 403)
            return self._append(
                db,
                case,
                kind=data.kind,
                text=data.text,
                source=source,
                refs=data.refs,
                replaces=data.replaces,
            )

    def seal(self, data: Guess, role: Literal["player", "partner"]):
        with self.active(data.case_id, write=True) as (db, case):
            if case["truth"]:
                raise Problem("本案已揭晓。")
            receipt = secrets.token_hex(8)
            payload = data.model_dump_json(exclude={"case_id"}).encode("utf-8")
            try:
                db.execute(
                    "INSERT INTO guesses VALUES (?,?,?,?,unixepoch())",
                    (case["id"], role, self._box.encrypt(payload), receipt),
                )
            except sqlite3.IntegrityError:
                raise Problem("你已封存本案推理，不能重交或修改。") from None
            return {"case_id": case["id"], "role": role, "receipt": receipt}

    def _seals(self, db, case):
        results = {"player": False, "partner": False, "revealed": bool(case["truth"])}
        for row in db.execute("SELECT * FROM guesses WHERE case_id=?", (case["id"],)):
            results[row["role"]] = True
            if case["truth"]:
                try:
                    guess = json.loads(self._box.decrypt(row["ciphertext"]))
                except InvalidToken:
                    raise Problem("密封文件无法打开，请还原本机原有 sealed.key。", 500) from None
                results.setdefault("answers", {})[row["role"]] = {
                    **guess,
                    "receipt": row["receipt"],
                    "at": row["at"],
                }
        if case["truth"]:
            results["truth"] = case["truth"]
        return results

    def seals(self):
        with self.active() as (db, case):
            return self._seals(db, case)

    def reveal(self, data: Reveal):
        with self.active(data.case_id, write=True) as (db, case):
            if case["truth"]:
                raise Problem("本案已经揭晓。")
            if (
                db.execute(
                    "SELECT count(*) FROM guesses WHERE case_id=?", (case["id"],)
                ).fetchone()[0]
                != 2
            ):
                raise Problem("玩家和豆子都封存后才能揭晓。")
            db.execute("UPDATE cases SET truth=? WHERE id=?", (data.truth, case["id"]))
            opened = self._seals(db, {**case, "truth": data.truth})
            text = [f"玩家确认的真相：{data.truth}"]
            for role, name in [("player", "玩家"), ("partner", "豆子")]:
                g = opened["answers"][role]
                text.append(
                    f"{name}猜 {g['suspect']}（{g['confidence']}%），手法 {g['method']}，动机 {g['motive']}"
                )
            self._append(db, case, kind="reveal", text=" / ".join(text), source="system")
            return opened

    def sync(self, after: str | None = None, limit: int = 12) -> dict:
        if not 1 <= limit <= 100:
            raise Problem("一次可以读取 1 到 100 条。", 422)
        with self.active() as (db, case):
            cid, end = case["id"], case["counter"]
            start = max(0, end - limit) if after is None else parse_cursor(after, cid, end)
            rows = db.execute(
                "SELECT * FROM events WHERE case_id=? AND seq>? ORDER BY seq LIMIT ?",
                (cid, start, limit),
            ).fetchall()
            cursor = rows[-1]["seq"] if rows else start
            highlights = []
            if after is None and start:
                highlights = [
                    as_event(row)
                    for row in db.execute(
                        """SELECT * FROM events WHERE case_id=? AND seq<=? AND superseded_by IS NULL
                    AND kind IN ('clue','conflict','hypothesis','alibi','relation','question',
                    'testimony','evidence','reveal') ORDER BY seq DESC LIMIT 5""",
                        (cid, start),
                    )
                ][::-1]
            seals = self._seals(db, case)
            return {
                "case_id": cid,
                "title": case["title"],
                "cursor": f"{cid}:{cursor}",
                "has_more": cursor < end,
                "earlier": start if after is None else 0,
                "events": [as_event(row) for row in rows],
                "highlights": highlights,
                "sealed": {k: seals[k] for k in ("player", "partner", "revealed")},
            }

    def find(
        self,
        query: str = "",
        speaker: str = "",
        kind: str = "",
        at: int | None = None,
        before: int | None = None,
        limit: int = 15,
        *,
        case_id: int | None = None,
    ) -> dict:
        if not 1 <= limit <= 100 or len(query) > 200 or len(speaker) > 48:
            raise Problem("请缩短搜索条件或减少返回条数。", 422)
        with self.active(case_id) as (db, case):
            filters = ["case_id=?"]
            params = [case["id"]]
            if at is not None:
                self._get(db, case["id"], at)
                filters.append("seq BETWEEN ? AND ?")
                lo = max(1, at - limit // 2)
                params.extend([lo, lo + limit - 1])
            else:
                filters.append("superseded_by IS NULL")
            if before is not None:
                filters.append("seq<?")
                params.append(before)
            if kind:
                if kind in ("notes", "observations"):
                    types = NOTES if kind == "notes" else OBSERVATIONS
                    filters.append("kind IN (" + ",".join("?" for _ in types) + ")")
                    params.extend(types)
                else:
                    filters.append("kind=?")
                    params.append(kind)
            if speaker:
                filters.append("speaker=? COLLATE NOCASE")
                params.append(speaker)
            for term in query.split()[:10]:
                filters.append("instr(lower(speaker || ' ' || text),lower(?))>0")
                params.append(term)
            rows = db.execute(
                "SELECT * FROM events WHERE "
                + " AND ".join(filters)
                + " ORDER BY seq DESC LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
            results = [as_event(row) for row in rows[:limit]][::-1]
            return {
                "case_id": case["id"],
                "events": results,
                "before": results[0]["seq"] if len(rows) > limit else None,
            }
