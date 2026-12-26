"""Cheap event selection. A hit means 'worth considering', never 'a proven contradiction'."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .context import _select, line
from .models import OBSERVATIONS

TURN = re.compile(
    r"可是|然而|居然|竟然|明明|奇怪|等等|不对|怎么会|原来|没想到|难道|不可能|说谎|撒谎|前后|矛盾|漏洞|反驳|也就是说|真相"
)
TENSION = re.compile(
    r"证据|证词|物证|不在场|目击|嫌疑|凶手|死因|遇害|尸体|审判|推理|作案|密室|凶器|遗书|指纹|血迹|现场|监控|谎言"
)
MOMENT = re.compile(
    r"哈哈|笑死|噗[嗤哧]|好笑|可恶|吓死|呜呜|喜欢你|傻瓜|开玩笑|搞错了|笨蛋|才不是|冤枉|对不起|谢谢你|别怕|别哭|救命|可爱|讨厌|约定|好耶|荒唐|[！？!?]{2,}"
)
QUESTION = re.compile(r"几点|谁|为什么|怎么办|到底|究竟|要不要|[?？]$")
CLOCK = re.compile(
    r"(?P<period>早上|上午|下午|傍晚|晚上|凌晨|夜里|中午)?"
    r"(?P<hour>[零〇一二两三四五六七八九十\d]{1,3})"
    r"(?:(?:点(?!点|心|儿|都|也)|时(?!候|间|长))"
    r"(?P<minutes>半|[零〇一二两三四五六七八九十\d]{1,3}(?=分))?|[:：](?P<digits>\d\d))"
)
TIME = re.compile(CLOCK.pattern + r"|[零〇一二两三四五六七八九十百\d]{1,4}(?:分钟|秒|小时|次|天)")
NEGATIVE = re.compile(
    r"没[有来去进见碰到拿离听看开]|不在|绝不|从未|不曾|并未|我没|未曾|从来不|绝对没"
)
OBJECT = re.compile(
    r"钥匙|门锁|钟声|钟芯|脚步|停电|电话|窗户|手表|录音|日记|教室|楼梯|房间|门口|走廊|庭院|门厅|仓库|药瓶|袋子|箱子"
)
NOISE = re.compile(
    r"^(?:自动|跳过|快进|读档|存档|继续游戏|开始游戏|返回标题|返回主菜单|设置|选择章节|保存游戏|载入游戏|按任意键|确认|取消|关闭|Log|Save|Load|Options)$",
    re.IGNORECASE,
)
FORBIDDEN = re.compile(
    r"https?://|www\.|<\|.*?\|>|根据攻略|后面剧情|剧透一下|真相其实是|(?:最终|真正的?)?凶手(?:肯定|就|一定)?是[^谁哪？?]|(?:就|一定)是.{1,8}杀的|下一章|别的周目|后续剧情|[a-z]:\\",
    re.IGNORECASE,
)
SILENCE = frozenset(
    {
        "",
        "-",
        "—",
        "——",
        "–",
        "...",
        "…",
        "……",
        "null",
        "none",
        "skip",
        "pass",
        "无",
        "略",
        "沉默",
        "不插话",
        "保持沉默",
        "保持安静",
        "无话可说",
        "没什么好说的",
    }
)
# min gap, urgent gap, number of uneventful lines per review
PACING = {
    "quiet": (140, 36, 25),
    "normal": (70, 20, 12),
    "lively": (26, 12, 6),
    "chatty": (12, 6, 3),
}
DROP_AFTER = 35
# Leave most of the 45 s delivery window for network and model latency.
FRESH_FOR = 7.0
# OCR has already waited for a stable image. Do not spend the response budget
# queuing these lines behind a previous turn or an old burst.
SETTLED_FRESH_FOR = 0.65


@dataclass(frozen=True)
class Beat:
    seq: int
    mode: str
    score: int
    reason: str
    peer: int | None = None


def useful(row: dict, *, bridge=False) -> bool:
    text = row["text"].strip()
    return (
        row["kind"] in OBSERVATIONS
        and (row["source"] in ("ocr", "player") or (bridge and row["source"] == "bridge"))
        and not row["superseded_by"]
        and not row["replaces"]
        and (row["confidence"] is None or row["confidence"] >= 0.80)
        and not NOISE.fullmatch(text)
        and len(re.findall(r"[\w\u3400-\u9fff]", text)) >= 2
    )


def overlap(text):
    return {
        s[i : i + 2] for s in re.findall(r"[\w\u3400-\u9fff]+", text) for i in range(len(s) - 1)
    } - {
        "没有",
        "什么",
        "一个",
        "我的",
        "我们",
        "自己",
        "这里",
        "那个",
        "这个",
        "你们",
        "知道",
        "不是",
        "时候",
        "但是",
        "怎么",
        "真的",
        "好像",
        "刚才",
        "因为",
        "所以",
        "看见",
        "已经",
        "可以",
        "今天",
        "他就",
        "一张",
        "一份",
        "一点",
        "一半",
        "一只",
        "这次",
        "那天",
        "有人",
        "看清",
        "上面",
        "下面",
        "东西",
        "旁边",
        "之前",
        "以后",
    }


def _number(s):
    if s.isdigit():
        return int(s)
    parts = s.translate(str.maketrans("零〇一二两三四五六七八九", "001223456789"))
    if "十" in parts:
        left, _, right = parts.partition("十")
        if "十" in right:
            return -1
        return int(left or 1) * 10 + int(right or 0)
    return int(parts)


def clock_minutes(text):
    """Compare times on a clock only. A duration or an unspecified AM/PM is not a conflict."""
    times = set()
    for m in CLOCK.finditer(text):
        part, h = m["period"], _number(m["hour"])
        minute = m["digits"] or m["minutes"] or "0"
        mm = 30 if minute == "半" else _number(minute)
        if not (0 <= h < 24 and 0 <= mm < 60):
            continue
        if part in ("下午", "傍晚", "晚上", "夜里", "中午") and 1 <= h < 12:
            h += 12
        if not part and 1 <= h <= 12 and not m["digits"]:
            times.update({(h % 12) * 60 + mm, (h % 12 + 12) * 60 + mm})
        else:
            times.add(h * 60 + mm)
    return times


def _polarity_differs(a, b):
    # A denial in a separate sentence need not apply to the shared subject.
    for first in re.split(r"[。！？；，!?,\n]", a):
        for second in re.split(r"[。！？；，!?,\n]", b):
            if bool(NEGATIVE.search(first)) == bool(NEGATIVE.search(second)):
                continue
            shared = len(overlap(first) & overlap(second))
            obj = set(OBJECT.findall(first)).intersection(OBJECT.findall(second))
            if shared >= 3 or (shared >= 2 and obj):
                return True
    return False


def assess(row, previous):
    text = row["text"]
    mode, score, reason = "remark", 1, "剧情有进展"
    peer = None
    if row["kind"] == "choice":
        mode, score, reason = "moment", 6, "出现选择，别替玩家做决定"
    if QUESTION.search(text):
        score = max(score, 2)
    if MOMENT.search(text) and score < 5:
        mode, score, reason = "moment", 5, "有趣或有情绪的片刻"
    if (TIME.search(text) or NEGATIVE.search(text) or OBJECT.search(text)) and score < 4:
        mode, score, reason = "clue", 4, "时间、地点或否定说法"
    if TURN.search(text) and score < 6:
        mode, score, reason = "clue", 6, "说法出现转折"
    if row["kind"] in ("evidence", "testimony") or TENSION.search(text):
        mode, score, reason = "clue", 7, "有新线索或证词"
    words = overlap(text)
    hours = clock_minutes(text)
    objects = set(OBJECT.findall(text))
    if words:
        for old in reversed(previous[-220:]):
            before = old["text"]
            if old["seq"] >= row["seq"] or text == before:
                continue
            same_person = bool(row["speaker"] and row["speaker"] == old["speaker"])
            related = len(words & overlap(before))
            common = objects.intersection(OBJECT.findall(before))
            if not (
                related >= 3
                or (same_person and related >= 2)
                or (common and (same_person or related >= 2 or hours))
            ):
                continue
            times = clock_minutes(before)
            different_time = hours and times and hours.isdisjoint(times)
            if different_time or _polarity_differs(text, before):
                peer = old["seq"]
                mode, score, reason = "clue", 9, "有相关的时间或肯否差异，先核实两句是否指同一件事"
                break
    return Beat(row["seq"], mode, score, reason, peer)


class Rhythm:
    """Coalesce a burst, keep the strongest beat. Silence and elapsed time alone do not trigger."""

    def __init__(self, pace, per_hour=30):
        self.gap, self.urgent, self.batch = PACING[pace]
        # Spread the allowance across gameplay. Two quick reactions can still form a burst.
        self.interval = 3600 / per_hour
        if per_hour > 80:
            self.gap = min(self.gap, max(8, round(self.interval * 0.65)))
            self.urgent = min(self.urgent, max(5, round(self.interval * 0.35)))
        self.next_slot = -1e9
        self.focus_time = 0.0
        self.stable_input = False
        self.pending = None
        self.count = 0
        self.last_attempt = -1e9
        self.last_seen = 0.0
        self.first = 0.0
        self.recent = []

    def hear(self, row, previous, now, *, bridge=False, settled=False):
        if not useful(row, bridge=bridge):
            return
        key = (row["speaker"], row["text"])
        if key in self.recent[-6:]:
            return
        self.recent = (*self.recent[-5:], key)
        beat = assess(row, previous)
        if now - self.last_seen > DROP_AFTER:
            self.discard()
        self.count += 1
        if not self.pending:
            self.first = now
        if (
            not self.pending
            or beat.score >= self.pending.score
            or now - self.focus_time > (SETTLED_FRESH_FOR if self.stable_input else FRESH_FOR)
            or beat.seq - self.pending.seq > 6
        ):
            self.pending = beat
            self.focus_time = now
            self.stable_input = settled
        self.last_seen = now

    def discard(self, now=None):
        self.pending = None
        self.count = 0
        if now is not None:
            self.last_attempt = now

    def take(self, now):
        p = self.pending
        if not p:
            return None
        if now - self.last_seen > DROP_AFTER:
            self.discard()
            return None
        if now - self.focus_time > (SETTLED_FRESH_FOR if self.stable_input else FRESH_FOR):
            # Wait for the next line instead of spending a turn on an old topic.
            self.pending = None
            return None
        # Give a possible contradiction first use of a burst slot. Ordinary turns wait.
        early = 1.0 if p.score >= 8 else 0.65 if p.score >= 5 else 0.35 if p.score >= 4 else 0
        if now < self.next_slot - early * self.interval:
            return None
        if p.score < 4 and self.count < self.batch:
            return None
        if now - self.last_attempt < (self.urgent if p.score >= 7 else self.gap):
            return None
        if not self.stable_input and now - self.last_seen < 0.95 and now - self.first < 3:
            return None
        self.discard(now)
        self.next_slot = max(self.next_slot, now) + self.interval
        return p


def select_scene(records, beat: Beat, question="", *, deep=False):
    """Prefer complete quotes and a small number of earlier callbacks over a full log."""
    data = {e["seq"]: e for e in records}
    focus = data.get(beat.seq)
    if not focus:
        return []
    q = question or focus["text"]
    named = [int(n) for n in re.findall(r"#(\d{1,9})", q)]
    cues = " ".join(f"#{n}" for n in [beat.seq, beat.peer] if n)
    if question:
        # An explicit question may refer to a much earlier scene. Let it drive retrieval.
        hit, mode = _select(
            records, question, 1200 if deep else 980, fill=deep, follow_evidence=True
        )
    else:
        # Everyday reactions already get the six most recent lines below. Don't
        # fill spare capacity with older zero-score dialogue just to fill a budget.
        fill = deep or beat.peer is not None or beat.score >= 7
        hit, mode = _select(records, f"{cues} {q[:350]}", 1150 if deep else 950, fill=fill)
    selected = {}
    left = (2000 if deep else 1700) if question else (1680 if deep else 1320)

    def add(e):
        nonlocal left
        if e and e["seq"] not in selected:
            cost = len(line(e)) + 1
            if cost <= left or not selected:
                left -= cost
                selected[e["seq"]] = e

    for n in (beat.seq, beat.peer, *named):
        add(data.get(n))
    for e in reversed(records[-6:]):
        add(e)
    if mode in ("wide", "unclear"):
        for e in reversed(records):
            if e["kind"] in ("evidence", "testimony"):
                add(e)
    for e in reversed(hit):
        add(e)
    if deep and mode not in ("wide", "unclear"):
        for e in reversed(records):
            if e["kind"] in ("evidence", "testimony"):
                add(e)
    return [selected[n] for n in sorted(selected)]


def prompt(scene, beat, chat, *, question="", advisor=False, deep=False):
    # JSON keeps dialogue and chat separate from the instructions.
    case = [line(row) for row in scene]
    memory = [("我" if c["role"] == "player" else "豆子", c["text"][:100]) for c in chat[-4:]]
    if advisor:
        instruction = "换个角度，凭新依据补一句疑点。没有就回-。"
    elif deep and question:
        instruction = (
            "两句内直接回朋友，给判断和一两条可核对的线索。缺依据直说，不写分析报告，不指认凶手。"
        )
    elif deep and beat.peer:
        instruction = "核对两句是否真有冲突，点透疑点，别用分析腔。没矛盾回-。"
    elif deep:
        instruction = "对照关键证词、时间和物证，说破反常之处，不指认凶手。"
    elif question:
        instruction = "直接回朋友，最多两句。缺依据直说。"
    elif beat.peer:
        instruction = "提醒前后对不上的地方，没矛盾回-。"
    elif beat.mode == "moment":
        instruction = "随口吐槽或说说喜恶，别重复前面的话。"
    elif beat.mode == "clue":
        instruction = "有哪里不对劲或好玩？随口提一句。"
    else:
        instruction = "聊句对人物的喜恶或气氛感受。"
    payload = {"已见原文": case, "当前编号": beat.seq}
    if beat.peer:
        payload["核对是否同一件事"] = [beat.peer, beat.seq]
    if not advisor:
        if memory:
            payload["最近聊天"] = memory
        if question:
            payload["玩家的话"] = question
    return instruction + "\n" + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def clean_reply(result, scene, prior, *, question=False, deep=False):
    text = " ".join(result.text.split()).strip("「」“”")
    if text.lower() in SILENCE or len(re.findall(r"[\w\u3400-\u9fff]", text)) < 2:
        return None
    if len(text) > (140 if question else (105 if deep else 85)) or FORBIDDEN.search(text):
        return None
    if re.search(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", text):
        return None
    if not 1 <= len(result.refs) <= 4 or not all(type(n) is int for n in result.refs):
        return None
    ids = {e["seq"] for e in scene}
    if not set(result.refs).issubset(ids):
        return None
    if any(int(n) not in ids for n in re.findall(r"#(\d{1,9})", text)):
        return None
    if not question:
        for m in prior[-8:]:
            if m["role"] != "partner":
                continue
            a, b = overlap(m["text"]), overlap(text)
            if text == m["text"] or (a and b and len(a & b) / len(a | b) > 0.64):
                return None
    return text, list(dict.fromkeys(result.refs))
