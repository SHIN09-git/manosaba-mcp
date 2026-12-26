"""Rasterize synthetic Chinese test strings only, without game files or screenshots."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from statistics import median

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from manosaba_mcp.models import Layout
from manosaba_mcp.ocr import Reader, strips

LINES = [
    ("南星", ["我没有碰过那扇门。"]),
    ("秋禾", ["晚上九点，墙上的挂钟就停了。"]),
    ("千里", ["不是下午三点，是凌晨三点。"]),
    ("", ["——木箱里没有信。"]),
    ("阿穗", ["我在北站下车，转身向西走了两步。", "钥匙在那时就不见了。"]),
    ("夏澄", ["刚才说话的人是我哥哥。", "他昨天没有回来，今天也没有。"]),
    ("吴林", ["有人改过登记簿。", "红色墨水还没有干。"]),
    ("小许", ["我在19:03见到了她，不是19:30。"]),
    ("周老师", ["窗户从里侧上了锁，桌面却是湿的。"]),
    ("老陈", ["钥匙一共两把，你有一把，我有一把。"]),
    ("沈舟", ["只剩下三张车票。"]),
    ("", ["花瓶旁边有一只银色的盒子。"]),
]


def frame(speaker, lines, width=1920, font="simsun.ttc", dark=False):
    h = width * 9 // 16
    # Simulated game typography with an unrelated menu outside the reading box.
    paper = Image.new("RGB", (width, h), (211, 209, 205) if dark else (48, 39, 45))
    paint = ImageDraw.Draw(paper)
    root = Path(os.getenv("WINDIR", "C:/Windows")) / "Fonts"
    size = round(h * 0.033)
    textfont = ImageFont.truetype(str(root / font), size)
    namefont = ImageFont.truetype(str(root / font), round(h * 0.026))
    fg, stroke = (12, 247) if dark else (246, 10)

    def write(x, y, t, f):
        paint.text(
            (round(width * x), round(h * y)),
            t,
            font=f,
            anchor="lt",
            fill=(fg,) * 3,
            stroke_width=max(1, h // 800),
            stroke_fill=(stroke,) * 3,
        )

    if speaker:
        write(0.223, 0.755, speaker, namefont)
    for n, t in enumerate(lines):
        write(0.224, 0.818 + n * 0.049, t, textfont)
    write(0.04, 0.91, "Auto", namefont)
    write(0.43, 0.18, "此行不是对白", namefont)
    return np.asarray(paper)[:, :, ::-1].copy()


def distance(a, b):
    col = list(range(len(b) + 1))
    for i, u in enumerate(a, 1):
        prev = col
        col = [i]
        for j, v in enumerate(b, 1):
            col.append(min(col[-1] + 1, prev[j] + 1, prev[j - 1] + (u != v)))
    return col[-1]


def evaluate(out=None, verbose=True):
    ocr = Reader()
    records = []
    for width, font in [
        (2560, "simsun.ttc"),
        (1920, "msyh.ttc"),
        (1600, "simsun.ttc"),
        (1280, "msyh.ttc"),
    ]:
        for s, lines in LINES:
            pic = frame(s, lines, width, font)
            layout = Layout()
            now = time.perf_counter()
            r = ocr.read(strips(pic, layout), layout)
            latency = (time.perf_counter() - now) * 1000
            text = "".join(lines)
            got = r.text if r else ""
            who = r.speaker if r else ""
            row = {
                "width": width,
                "font": font,
                "gold": text,
                "actual": got,
                "speaker": s,
                "actual_speaker": who,
                "confidence": r.confidence if r else None,
                "ms": round(latency, 2),
                "edits": distance(text, got),
            }
            records.append(row)
            if verbose and (got != text or s != who):
                print(width, s, who, text, got)
    n = len(records)
    d = sum(r["edits"] for r in records)
    chars = sum(len(r["gold"]) for r in records)
    summary = {
        "screens": n,
        "speakers_exact": sum(r["speaker"] == r["actual_speaker"] for r in records),
        "lines_exact": sum(not r["edits"] for r in records),
        "eligible": sum((r["confidence"] or 0) >= 0.8 for r in records),
        "chars": chars,
        "edit_distance": d,
        "cer_pct": round(100 * d / chars, 3),
        "median_ms": round(median(r["ms"] for r in records), 1),
        "warm_median_ms": round(median(r["ms"] for r in records[1:]), 1),
    }
    if out:
        out.write_text(
            json.dumps({"summary": summary, "items": records}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    print(summary)
    return summary


if __name__ == "__main__":
    evaluate(Path(__file__).with_name("ocr_results.json"))
