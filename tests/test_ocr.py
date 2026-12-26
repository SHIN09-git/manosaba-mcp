import os
import time
from types import SimpleNamespace

import numpy as np
import pytest

from manosaba_mcp.models import Layout
from manosaba_mcp.ocr import (
    Reader,
    Reading,
    Stability,
    _merge_name_boxes,
    rect,
    signature,
    strips,
    viewport,
)
from manosaba_mcp.watcher import Collector, Watcher, single_watcher, status

WIN = pytest.mark.skipif(os.name != "nt", reason="Windows-only capture package")


def test_wide_layout_letterbox():
    assert viewport(2560, 1080) == (320, 0, 2240, 1080)
    assert viewport(1920, 1200) == (0, 60, 1920, 1140)
    assert rect(2560, 1080, (0, 0.5, 1, 0.75)) == (320, 540, 2240, 810)
    assert Reading("没有去过").key != Reading("有去过").key
    assert Reading("19:03").key != Reading("19:30").key
    layout = Layout()
    assert layout.name == (0.13, 0.635, 0.48, 0.790)
    # Default name box covers real-game speaker bounds (0.156..0.341, 0.651..0.782) and sits above body.
    assert layout.name[0] <= 0.156 and layout.name[1] <= 0.651
    assert layout.name[2] >= 0.341 and layout.name[3] >= 0.782
    assert layout.name[3] < layout.body[1]


def test_merge_name_boxes_handles_oversized_initial_and_filters_noise():
    # Oversized first char (height 95) + horizontally adjacent smaller tail (height 48) on same baseline.
    boxes = [
        [[10, 5], [95, 5], [95, 100], [10, 100]],
        [[100, 48], [260, 48], [260, 96], [100, 96]],
    ]
    assert _merge_name_boxes(boxes, ["夏", "川晴奈"], [0.98, 0.95]) == ("夏川晴奈", 0.95)

    # Filters UI words, low scores (<0.62), punctuation-only, overlong text (>24 chars),
    # single ASCII characters (diamond/border noise), and low-confidence single CJK chars (<0.80).
    assert (
        _merge_name_boxes(None, ["AUTO", "跳过", "——", "甲" * 25], [0.99, 0.99, 0.99, 0.99]) is None
    )
    assert _merge_name_boxes(None, ["小祁"], [0.55]) is None
    for noise in ("I", "l", "1", "0"):
        assert _merge_name_boxes(None, [noise], [0.99]) is None
    assert _merge_name_boxes(None, ["我"], [0.72]) is None
    # High-confidence single CJK speaker (>=0.80) and multi-char fragment merge (>=0.62) are kept.
    assert _merge_name_boxes(None, ["我"], [0.88]) == ("我", 0.88)
    assert _merge_name_boxes(boxes, ["夏", "川晴奈"], [0.68, 0.92]) == ("夏川晴奈", 0.68)

    # Joins ASCII English names with a space.
    en_boxes = [
        [[0, 10], [40, 10], [40, 40], [0, 40]],
        [[46, 10], [120, 10], [120, 40], [46, 40]],
    ]
    assert _merge_name_boxes(en_boxes, ["Mr", "Holmes"], [0.92, 0.96]) == ("Mr Holmes", 0.92)


@WIN
def test_strips_preserves_colored_name_channel_and_colored_staggered_name_ocr():
    from pathlib import Path

    from PIL import Image, ImageDraw, ImageFont

    # 1. strips() returns 4-tuple and preserves high saturation colored text in name_gray via max(axis=2).
    blank = np.zeros((1080, 1920, 3), dtype=np.uint8)
    layout = Layout()
    nx, ny, _nr, _nb = rect(1920, 1080, layout.name)
    blank[ny + 10 : ny + 40, nx + 10 : nx + 40] = (30, 35, 240)  # bright red in BGR
    parts = strips(blank, layout)
    assert len(parts) == 4
    _body_gray, name_gray, game_h, name_bgr = parts
    assert game_h == 1080 and name_bgr.shape[2] == 3
    assert int(name_gray.max()) == 240

    # 2. Synthetic 2560x1440 frame with diamond texture + oversized rose-colored initial + staggered tail.
    fonts = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Fonts"
    font_path = str(fonts / ("msyhbd.ttc" if (fonts / "msyhbd.ttc").is_file() else "simhei.ttf"))
    canvas = Image.new("RGB", (2560, 1440), (24, 24, 30))
    draw = ImageDraw.Draw(canvas)
    # Subtle diamond pattern behind name area (mimicking real-game nameplate).
    for gx in range(360, 960, 44):
        for gy in range(930, 1130, 44):
            draw.polygon(
                [(gx, gy - 14), (gx + 14, gy), (gx, gy + 14), (gx - 14, gy)],
                fill=(42, 34, 44),
            )
    big = ImageFont.truetype(font_path, 104)
    small = ImageFont.truetype(font_path, 54)
    body_f = ImageFont.truetype(font_path, 44)
    draw.text(
        (405, 960), "夏", font=big, fill=(238, 92, 148), stroke_width=3, stroke_fill=(25, 15, 22)
    )
    draw.text(
        (518, 1014),
        "川晴奈",
        font=small,
        fill=(246, 232, 238),
        stroke_width=2,
        stroke_fill=(25, 15, 22),
    )
    draw.text((560, 1175), "钟声是从二楼走廊传来的。", font=body_f, fill=(248, 248, 248))

    bgr = np.asarray(canvas)[:, :, ::-1].copy()
    reading = Reader().read(strips(bgr, layout), layout)
    assert reading is not None
    assert reading.speaker == "夏川晴奈"
    assert "钟声是从二楼走廊传来的" in reading.text
    assert reading.confidence >= 0.80


def test_single_watcher_lock(tmp_path):
    key = tmp_path / "watcher"
    with single_watcher(key) as first, single_watcher(key) as second:
        assert first and not second
    with single_watcher(key) as first:
        assert first


@WIN
def test_stability_partial_line_changes():
    stab = Stability(Layout(settle_ms=350))
    pixels = np.zeros(1200, np.uint8)
    assert not stab.ready(pixels, 0)
    pixels = pixels.copy()
    pixels[:35] = 255
    assert not stab.ready(pixels, 0.3)
    assert not stab.ready(pixels, 0.4)
    assert stab.ready(pixels, 0.68)
    assert not stab.ready(pixels, 2)
    pixels = pixels.copy()
    pixels[90:99] = 255
    assert not stab.ready(pixels, 3)
    assert stab.ready(pixels, 3.5)


@WIN
def test_rasterized_ocr_multiline_and_blank():
    from bench.recognition import frame

    reader = Reader()
    for dark in (False, True):
        layout = Layout(dark_text=dark)
        for speaker, lines in [
            ("余白", ["第一次停电时我还在楼下。", "第二次才去楼上。"]),
            ("", ["——他没有来过。"]),
        ]:
            image = frame(speaker, lines, dark=dark)
            reading = reader.read(strips(image, layout), layout)
            assert reading and reading.text == "".join(lines) and reading.speaker == speaker
    assert reader.read(strips(frame("", []), Layout()), Layout()) is None


@WIN
def test_collector_exact_repetition_and_negative():
    from bench.recognition import frame

    reader = Reader()
    collector = Collector(Layout(), reader)
    a = frame("小许", ["我没有碰过。"])
    b = frame("小许", ["我碰过。"])
    blank = frame("", [])
    assert collector.accept(a, 0) is None
    assert collector.accept(a, 0.5).text == "我没有碰过。"
    assert collector.accept(a, 0.8) is None
    assert collector.accept(b, 1.1) is None
    assert collector.accept(b, 1.6).text == "我碰过。"
    assert collector.accept(blank, 2.1) is None
    assert collector.accept(blank, 2.6) is None
    assert collector.accept(b, 3.1) is None
    assert collector.accept(b, 3.6).text == "我碰过。"


@WIN
def test_clean_quote_survives_uncertain_speaker(monkeypatch):
    # Name fragments may be kept for box merging without qualifying for attribution.
    r = object.__new__(Reader)
    monkeypatch.setattr(r, "_read", lambda g, h, l, name: [] if name else [("只有一把。", 0.99)])
    weak = SimpleNamespace(txts=["小许"], scores=[0.70], boxes=None)
    monkeypatch.setattr(r, "_get_name_ocr", lambda: lambda *a, **kw: weak)
    gray = np.arange(144, dtype=np.uint8).reshape(12, 12)
    reading = r.read((gray, gray, 1080, np.stack([gray] * 3, axis=2)), Layout())
    assert reading == Reading("只有一把。", "", 0.99)
    monkeypatch.setattr(
        r, "_read", lambda g, h, l, name: [("小许", 0.95)] if name else [("不清楚", 0.69)]
    )
    assert r.read((gray, gray, 1080), Layout()).confidence == 0.69


@WIN
def test_normal_name_fast_path_and_real_dialogue_threshold(monkeypatch):
    from bench.recognition import frame

    r = Reader()
    monkeypatch.setattr(r, "_get_name_ocr", lambda: pytest.fail("Simple name ran detection"))
    picture = frame("千里", ["不是下午三点，是凌晨三点。"], 1920, "msyh.ttc")
    result = r.read(strips(picture, Layout()), Layout())
    assert (result.speaker, result.text) == ("千里", "不是下午三点，是凌晨三点。")
    assert result.confidence >= 0.8


@WIN
def test_late_name_does_not_duplicate_quote_and_real_speaker_change_still_counts():
    from bench.recognition import frame

    reader = Reader()
    layout = Layout()
    body = ["我去过。"]
    blank_name = frame("", body, 1920, "msyh.ttc")
    noise = frame("0", body, 1920, "msyh.ttc")
    assert reader.read(strips(noise, layout), layout).speaker == ""
    c = Collector(layout, reader)
    recorded = []
    for i in range(6):
        pic = blank_name.copy()
        x = 810 + 12 * (i % 2)
        pic[720:740, x : x + 20] = (0, 0, 205)
        if result := c.accept(pic, i / 10):
            recorded.append(result)
    assert [r.speaker for r in recorded] == [""]
    first = frame("小许", body, 1920, "msyh.ttc")
    second = frame("南星", body, 1920, "msyh.ttc")
    assert c.accept(first, 0.6) is None and c.accept(first, 1.1) is None
    assert c.accept(second, 2) is None
    assert c.accept(second, 2.5).speaker == "南星"


@WIN
@pytest.mark.parametrize("width", [1280, 1920, 2560])
@pytest.mark.parametrize("body_right", [0.83, 0.88])
def test_isolated_advance_icon_does_not_postpone_or_repeat_dialogue(width, body_right):
    from bench.recognition import frame

    layout = Layout(body=(0.205, 0.793, body_right, 0.972), name=None)
    pic = frame("", ["钟只敲了九下。"], width, "msyh.ttc")
    h = pic.shape[0]
    calls = []

    def read(parts, layout):
        calls.append(True)
        return Reading("钟只敲了九下。")

    collector = Collector(layout, SimpleNamespace(read=read))
    times = []
    for i in range(17):
        blinking = pic.copy()
        y = round((0.901 + (i % 3) * 0.003) * h)
        blinking[y : y + round(h * 0.045), int(width * 0.809) : int(width * 0.842)] = 250
        if collector.accept(blinking, i / 10):
            times.append(i)
    assert times == [4] and len(calls) == 1


@WIN
def test_advance_icon_filter_leaves_ocr_crop_and_custom_text_alone():
    # The drawing moves with the 16:9 viewport, including when pillarboxed.
    image = np.zeros((1080, 2560, 3), dtype=np.uint8)
    layout = Layout(body=(0.205, 0.793, 0.90, 0.972), name=None)
    empty = signature(strips(image, layout), layout)[0]
    x, y, r, b = rect(2560, 1080, (0.817, 0.910, 0.831, 0.936))
    image[y:b, x:r] = 255
    parts = strips(image, layout)
    assert np.array_equal(signature(parts, layout)[0], empty)
    assert np.count_nonzero(parts[0]) == (b - y) * (r - x)
    # A character on the right means this is no longer an isolated mark.
    image[y:b, r + 46 : r + 54] = 255
    both = signature(strips(image, layout), layout)[0]
    image[y:b, x:r] = 0
    assert not np.array_equal(signature(strips(image, layout), layout)[0], both)


@WIN
def test_digits_and_punctuation_next_to_right_margin_still_affect_stability():
    layout = Layout(name=None)
    image = np.zeros((1080, 1920, 3), dtype=np.uint8)
    # The lower line runs up to the final character and punctuation.
    image[982:1010, 450:1552:8] = 255
    before = signature(strips(image, layout), layout)[0]
    image[982:1010, 1558:1563] = 255
    digit = signature(strips(image, layout), layout)[0]
    image[1004:1012, 1575:1584] = 255
    ending = signature(strips(image, layout), layout)[0]
    s = Stability(layout)
    assert not s.ready(before, 0)
    assert not s.ready(digit, 0.3)
    assert not s.ready(ending, 0.6)
    assert not s.ready(ending, 0.9)
    assert s.ready(ending, 1.0)


@WIN
def test_moving_nameplate_never_blocks_body_or_loses_speaker_change():
    from bench.recognition import frame

    who = ["小许"]
    calls = []

    def read(parts, layout):
        calls.append(who[0])
        return Reading("我去过。", who[0], 0.99)

    c = Collector(Layout(), SimpleNamespace(read=read))
    a = frame("小许", ["我去过。"])
    results = []
    for i in range(30):
        pic = a.copy()
        x = 815 + 12 * (i % 2)
        pic[720:740, x : x + 20] = (0, 0, 205)
        if value := c.accept(pic, i / 10):
            results.append(value)
    assert calls == ["小许"] and results == [Reading("我去过。", "小许", 0.99)]
    # Stopping the animation must not post the same dialogue twice.
    assert c.accept(a, 3.0) is None and c.accept(a, 3.5) is None
    who[0] = "南星"
    b = frame("南星", ["我去过。"])
    assert c.accept(b, 4) is None and c.accept(b, 4.5).speaker == "南星"
    assert c.first_seen == 4


@WIN
def test_watcher_integration_pause(db, monkeypatch):
    from bench.recognition import frame
    from manosaba_mcp import capture

    pic = frame("夏澄", ["纸上有一行字。"])

    class Input:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def get(self, _):
            time.sleep(0.06)
            return time.monotonic(), pic

    monkeypatch.setattr(capture, "game_window", lambda: True)
    monkeypatch.setattr(capture, "GameCapture", Input)
    process = Watcher(db)
    process.enable()
    try:
        deadline = time.monotonic() + 12
        while db.current()["counter"] == 0 and time.monotonic() < deadline:
            time.sleep(0.1)
        assert status(db)["state"] == "live"
        assert db.sync()["events"][0]["text"] == "纸上有一行字。"
        time.sleep(0.52)
        assert db.current()["counter"] == 1
    finally:
        process.disable()
    assert status(db)["state"] == "off"
