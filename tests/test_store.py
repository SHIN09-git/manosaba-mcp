import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from manosaba_mcp.context import packet, render_sync, sync_wait
from manosaba_mcp.models import Correction, Guess, Layout, NewCase, Note, Observation, Reveal
from manosaba_mcp.store import Ledger, Problem


def record(text="没有人出门", **kw):
    return Observation(text=text, visible=True, **kw)


def private_guess(who="未公开的人物", cid=1):
    return Guess(case_id=cid, suspect=who, method="私下的手法", motive="私下的动机", confidence=82)


def test_reopen_and_change_case(db):
    db.observe(record(speaker="小许"))
    db.set_layout(Layout(threshold=185, name=None))
    other = Ledger(db.path)
    assert other.find(speaker="小许")["events"][0]["text"] == "没有人出门"
    assert other.layout().threshold == 185
    other.switch(NewCase(title="重开"))
    assert db.sync()["cursor"] == "2:0" and not db.find()["events"]
    with pytest.raises(Problem, match="切换"):
        db.sync("1:1")
    with pytest.raises(Problem):
        db.observe(record(case_id=1))
    with pytest.raises(Problem):
        db.seal(private_guess(), "partner")
    other.switch(1)
    assert db.sync()["cursor"] == "1:1"


@pytest.mark.parametrize("bad", [False, 1, "true", None, 0])
def test_explicit_visible_flag(bad):
    with pytest.raises(ValidationError):
        Observation(text="未解锁", visible=bad)


@pytest.mark.parametrize("text", [" ", "\0", "a" * 1201, "\u202e隐藏"])
def test_bad_text(text):
    with pytest.raises(ValidationError):
        record(text)


def test_idempotency_and_natural_repetition(db):
    v = record("18:30 和 18:03 不是同一时刻", event_key="visible:1")
    assert db.observe(v) == db.observe(v)
    with pytest.raises(Problem):
        db.observe(record("改过", event_key="visible:1"))
    db.observe(record(v.text))
    db.observe(record(v.text))
    assert db.current()["counter"] == 3


def test_concurrent_producers_and_duplicate_retry(db):
    with ThreadPoolExecutor(max_workers=6) as pool:
        rows = list(
            pool.map(lambda i: db.observe(record(str(i), event_key=str(i))), list(range(48)) * 2)
        )
    assert len({e["seq"] for e in rows}) == 48
    cursor = "0"
    got = []
    while True:
        page = db.sync(cursor, 5)
        got.extend(x["seq"] for x in page["events"])
        if not page["has_more"]:
            break
        cursor = page["cursor"]
    assert got == list(range(1, 49))


def test_search_no_wildcard_and_pagination(db):
    for i in range(22):
        db.observe(record(f"21:{i:02d} 到了 100% 的地点", speaker="春日" if i % 2 else "冬月"))
    assert len(db.find("冬月 100%")["events"]) == 11
    assert db.find("1=1' OR%")["events"] == []
    assert len(db.find("_")["events"]) == 0
    first = db.find(limit=9)
    second = db.find(limit=9, before=first["before"])
    assert first["events"][0]["seq"] == 14
    assert second["events"][-1]["seq"] == 13
    assert [e["seq"] for e in db.find(at=7, limit=5)["events"]] == [5, 6, 7, 8, 9]
    assert not db.sync("1:22")["events"]
    with pytest.raises(Problem):
        db.find(at=50)


@pytest.mark.parametrize("cursor", ["", "abc", "1:-3", "1:1", "1:2:3", "2:0", "1:a"])
def test_bad_cursor(db, cursor):
    with pytest.raises(Problem):
        db.sync(cursor)


def test_correction_does_not_destroy_original(db):
    db.observe(record("他在 18:10 到过站台"), "ocr", 0.62)
    assert "#1?" in render_sync(db.sync())
    db.correct(Correction(target=1, text="他在 18:10 没到过站台"))
    assert len(db.find()["events"]) == 1
    assert db.find(at=1, limit=1)["events"][0]["superseded_by"] == 2
    assert "改#1" in render_sync(db.sync("1:1"))
    assert "没到过" in packet(db, "站台情况")["text"]
    with pytest.raises(Problem):
        db.correct(Correction(target=1, text="无效的旧修订"))


def test_note_references_and_ownership(db):
    db.observe(record("大门锁着"))
    db.observe(record("正门开着"))
    with pytest.raises(ValidationError):
        Note(text="疑点", kind="conflict", refs=[1, 1])
    with pytest.raises(Problem):
        db.note(Note(text="无效记录", refs=[42]))
    e = db.note(Note(kind="conflict", text="两个相反的描述", refs=[1, 2]))
    with pytest.raises(Problem):
        db.note(Note(text="修改别人的笔记", replaces=e["seq"]), "player")
    db.note(Note(kind="hypothesis", text="可能说的不是一扇门", replaces=e["seq"], refs=[1, 2]))
    assert [n["seq"] for n in db.find(kind="notes")["events"]] == [4]
    for i in range(20):
        db.observe(record(f"远处脚步声 {i}"))
    assert db.sync()["highlights"][0]["seq"] == 4
    assert db.sync()["earlier"] == 12


def test_seal_stays_private_until_both_and_player_confirmation(db):
    db.observe(record("信放在桌面。"))
    reveal = Reveal(confirmed=True, truth="答案已经公布")
    db.seal(private_guess(), "player")
    assert db.seals() == {"player": True, "partner": False, "revealed": False}
    with pytest.raises(Problem):
        db.reveal(reveal)
    with pytest.raises(Problem):
        db.seal(private_guess("另一个人"), "player")
    other = Ledger(db.path)
    other.seal(private_guess("搭档的猜测"), "partner")
    for view in (db.find(), db.sync(), db.seals(), packet(db, "信在哪里")):
        assert "私下" not in json.dumps(view, ensure_ascii=False)
    with db.connect() as conn:
        raw = conn.execute("SELECT ciphertext FROM guesses").fetchone()[0]
        assert "未公开".encode() not in raw
    opened = db.reveal(reveal)
    assert opened["answers"]["player"]["suspect"] == "未公开的人物"
    assert opened["answers"]["partner"]["suspect"] == "搭档的猜测"
    assert "私下" in other.sync()["events"][-1]["text"]
    with pytest.raises(Problem):
        db.reveal(reveal)


def test_seal_race(db):
    def submit(n):
        try:
            return db.seal(private_guess(str(n)), "player")["receipt"]
        except Problem:
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        winners = list(filter(None, pool.map(submit, range(8))))
    assert len(winners) == 1


async def test_wait_returns_when_data_arrives(db):
    task = asyncio.create_task(sync_wait(db, "1:0", wait=4))
    await asyncio.sleep(0.08)
    db.observe(record())
    assert (await asyncio.wait_for(task, 1.7))["cursor"] == "1:1"


def test_packet_preserves_related_originals_and_falls_back(db):
    db.observe(record("矿车没有开动，晚 19:08。"))
    for i in range(56):
        db.observe(record("窗边有一串脚印，延伸到树荫中，时间不明。" + str(i)))
    db.note(Note(text="矿车证物需要复查。", kind="hypothesis", refs=[1]))
    ctx = packet(db, "查矿车 #58", budget=210)
    assert 1 in ctx["ids"] and 58 in ctx["ids"] and "没有开动" in ctx["text"]
    assert ctx["kept"] < ctx["total"]
    assert packet(db, "复盘全案", budget=100)["kept"] == 58
    assert packet(db, "完全无交集的汉字", budget=100)["kept"] == 58
