"""A passive Windows caption above the game. Never takes focus or accepts input.

Supports true per-pixel RGBA transparency (UpdateLayeredWindow), classic rounded RGBA
cards, safe-zone random placement, typewriter reveal, and smooth fade-out.
"""

from __future__ import annotations

import contextlib
import ctypes
import functools
import os
import random
import threading
import time
import uuid
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from . import capture
from .ocr import viewport

TITLES = {"moment": "随口一说", "remark": "一起看", "clue": "有个疑点", "answer": "回你一句"}
DEEP_TITLES = {"clue": "深度推理", "answer": "深度回复", "moment": "深度留意", "remark": "深度补充"}
SAFE_ZONES = ("top_left", "top_center", "top_right", "mid_left", "mid_right")
CHAR_DELAY = 0.028
PUNCT_DELAY = 0.075
MAX_TYPING_SECONDS = 1.35
FADE_SECONDS = 0.35
_PAUSE_CHARS = frozenset("，。！？…；：、,.!?;:")


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


def char_delay(ch: str) -> float:
    return PUNCT_DELAY if ch in _PAUSE_CHARS else CHAR_DELAY


def _typing_scale(text: str) -> float:
    # Keep pauses proportional, including on long two-sentence replies.
    duration = sum(char_delay(ch) for ch in text[:-1])
    return min(1.0, MAX_TYPING_SECONDS / duration) if duration else 1.0


def _corner_radius(width: int) -> int:
    s = min(2, max(0.75, max(240, width) / 490))
    return max(7, round(10 * s))


_FONT_BOLD = (
    "Noto Sans SC Bold (TrueType).otf",
    "NotoSansSC-Bold.otf",
    "NotoSansSC-Bold.ttf",
    "NotoSansCJKsc-Bold.otf",
    "Noto Sans SC Medium (TrueType).otf",
    "NotoSansSC-Medium.otf",
    "msyhbd.ttc",
    "msyh.ttc",
    "simhei.ttf",
)
_FONT_MEDIUM = (
    "Noto Sans SC Medium (TrueType).otf",
    "NotoSansSC-Medium.otf",
    "NotoSansSC-Medium.ttf",
    "NotoSansCJKsc-Medium.otf",
    "Noto Sans SC (TrueType).otf",
    "NotoSansSC-Regular.otf",
    "NotoSansCJKsc-Regular.otf",
    "msyh.ttc",
    "simhei.ttf",
)
_SSAA = 2


@functools.lru_cache(maxsize=4)
def _font_path(bold: bool = False) -> str | None:
    dirs = [Path(os.environ.get("SystemRoot", "C:/Windows")) / "Fonts"]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
    candidates = _FONT_BOLD if bold else _FONT_MEDIUM
    for name in candidates:
        for directory in dirs:
            path = directory / name
            if path.is_file():
                return str(path)
    return None


@functools.lru_cache(maxsize=64)
def _font(size: int, bold: bool = False):
    path = _font_path(bold)
    if path:
        return ImageFont.truetype(path, size)
    return ImageFont.truetype("DejaVuSans.ttf", size)


def _fit_text(text: str, font, max_width: float) -> str:
    if font.getlength(text) <= max_width:
        return text
    buf = text
    while len(buf) > 1 and font.getlength(buf + "…") > max_width:
        buf = buf[:-1]
    return buf + "…"


def _wrap(text, font, width):
    lines = []
    buf = ""
    for ch in text:
        if buf and font.getlength(buf + ch) > width:
            boundary = max(buf.rfind(p) for p in "，。！：；？…") + 1
            if boundary and font.getlength(buf[:boundary]) >= width * 0.62:
                lines.append(buf[:boundary])
                buf = buf[boundary:]
            elif ch in "，。、！：；？…）」』”" and len(buf) > 1:
                lines.append(buf[:-1])
                buf = buf[-1]
            else:
                lines.append(buf)
                buf = ""
        buf += ch
    if buf:
        lines.append(buf)
    return lines


def _prepare_layout(
    width: int, text: str, kind: str, refs: list[int], speaker: str | None, deep: bool
):
    w = max(240, width)
    s = min(2.0, max(0.75, w / 490))
    ss = _SSAA

    def px(v: float) -> int:
        return round(v * s)

    body_sz = max(15, px(21))
    head_sz = max(13, px(15))
    small_sz = max(12, px(14))

    font = _font(body_sz * ss, False)
    heading = _font(head_sz * ss, True)
    small = _font(small_sz * ss, False)

    pad = px(24)
    inner_w2 = (w - pad * 2) * ss
    body = _wrap(text, font, inner_w2)[:6] or [""]
    if "".join(body) != text:
        last_line = body[-1]
        while len(last_line) > 1 and font.getlength(last_line + "…") > inner_w2:
            last_line = last_line[:-1]
        body[-1] = last_line + "…"

    lh = max(25, round(body_sz * 1.55))
    body_top = px(44)
    pad_bottom = px(20)
    h = body_top + lh * len(body) + pad_bottom

    # Classic card header metrics (measured at 2x for sub-pixel accuracy)
    name_x2 = (pad + px(18)) * ss
    right_x2 = (w - pad) * ss
    gap2 = px(10) * ss
    header_name = _fit_text(speaker or "豆子", heading, max(40.0 * ss, right_x2 - name_x2))
    after_name2 = name_x2 + heading.getlength(header_name) + gap2
    subtitle = (DEEP_TITLES if deep else TITLES).get(kind, "深度推理" if deep else "一起看")
    sub_w2 = small.getlength(subtitle)
    ref_candidates = []
    if refs:
        if len(refs) >= 2:
            ref_candidates.append("  ".join(f"#{n}" for n in refs[:2]))
        ref_candidates.append(f"#{refs[0]}")
    chosen_ref = ""
    show_sub = False
    for candidate in ref_candidates:
        ref_w2 = small.getlength(candidate)
        if after_name2 + sub_w2 + gap2 + ref_w2 <= right_x2:
            show_sub = True
            chosen_ref = candidate
            break
    if not show_sub:
        if after_name2 + sub_w2 <= right_x2:
            show_sub = True
        elif ref_candidates and after_name2 + small.getlength(ref_candidates[-1]) <= right_x2:
            chosen_ref = ref_candidates[-1]

    # Compact left-aligned header for transparent mode: ◆ 豆子 · 随口一说  #12
    sub_piece = f" · {subtitle}" if subtitle else ""
    trans_name_x2 = (pad + px(17)) * ss
    trans_avail2 = max(40.0 * ss, right_x2 - trans_name_x2)
    trans_name = _fit_text(speaker or "豆子", heading, trans_avail2)
    trans_cursor2 = trans_name_x2 + heading.getlength(trans_name)
    trans_sub = ""
    if sub_piece and trans_cursor2 + small.getlength(sub_piece) <= right_x2:
        trans_sub = sub_piece
        trans_cursor2 += small.getlength(sub_piece)
    trans_ref = ""
    ref_gap2 = px(10) * ss
    for candidate in ref_candidates:
        if trans_cursor2 + ref_gap2 + small.getlength(candidate) <= right_x2:
            trans_ref = candidate
            break

    return {
        "w": w,
        "h": h,
        "s": s,
        "ss": ss,
        "px": px,
        "pad": pad,
        "lh": lh,
        "body_sz": body_sz,
        "body_top": body_top,
        "font": font,
        "heading": heading,
        "small": small,
        "body": body,
        "total_chars": sum(len(row) for row in body),
        "header_name": header_name,
        "name_x2": name_x2,
        "after_name2": after_name2,
        "right_x2": right_x2,
        "subtitle": subtitle if show_sub else "",
        "ref_label": chosen_ref,
        "trans_name_x2": trans_name_x2,
        "trans_name": trans_name,
        "trans_sub": trans_sub,
        "trans_ref": trans_ref,
        "trans_ref_gap2": ref_gap2,
    }


def _slice_body(
    body: list[str], visible_chars: int | None
) -> tuple[list[str], tuple[int, str] | None]:
    total = sum(len(row) for row in body)
    if visible_chars is None or visible_chars >= total:
        return body, None
    rem = max(0, visible_chars)
    shown = []
    cursor_at = None
    for idx, row in enumerate(body):
        if rem <= 0:
            if cursor_at is None:
                cursor_at = (idx, "")
            break
        if rem >= len(row):
            shown.append(row)
            rem -= len(row)
        else:
            part = row[:rem]
            shown.append(part)
            cursor_at = (idx, part)
            rem = 0
            break
    if cursor_at is None:
        cursor_at = (max(0, len(shown) - 1), shown[-1] if shown else "")
    return shown, cursor_at


def render_card(
    width: int,
    text: str,
    kind: str,
    refs: list[int],
    *,
    speaker: str | None = None,
    deep: bool = False,
    visible_chars: int | None = None,
    layout=None,
) -> Image.Image:
    """2x SSAA anti-aliased RGBA rounded card. Final size is invariant across typewriter frames."""
    lay = layout or _prepare_layout(width, text, kind, refs, speaker, deep)
    w, h, s, ss = lay["w"], lay["h"], lay["s"], lay["ss"]
    px, pad, lh, body_top = lay["px"], lay["pad"], lay["lh"], lay["body_top"]
    font, heading, small = lay["font"], lay["heading"], lay["small"]

    ink = (255, 248, 233, 255)
    if deep:
        card_bg = (33, 37, 41, 242)
        border = (108, 155, 141, 255)
        bar = (75, 135, 118, 255)
        accent = (169, 223, 208, 255)
        sub_ink = (184, 199, 194, 255)
        ref_ink = (159, 194, 183, 255)
    else:
        card_bg = (36, 38, 43, 242)
        border = (180, 151, 97, 255)
        bar = (165, 83, 73, 255)
        accent = (228, 195, 136, 255)
        sub_ink = (191, 184, 169, 255)
        ref_ink = (195, 180, 155, 255)

    w2, h2 = w * ss, h * ss
    radius2 = _corner_radius(w) * ss
    hi = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    try:
        pen = ImageDraw.Draw(hi)
        pen.rounded_rectangle(
            (0, 0, w2 - 1, h2 - 1),
            radius=radius2,
            fill=card_bg,
            outline=border,
            width=max(2, px(1) * ss),
        )
        bar_x2 = px(6) * ss
        pen.line((bar_x2, px(14) * ss, bar_x2, h2 - px(14) * ss), fill=bar, width=px(3) * ss)
        dx2, dy2 = (pad + px(6)) * ss, px(22) * ss
        d_rx2, d_ry2 = px(5) * ss, px(6.5) * ss
        pen.polygon(
            [(dx2, dy2 - d_ry2), (dx2 + d_rx2, dy2), (dx2, dy2 + d_ry2), (dx2 - d_rx2, dy2)],
            fill=accent,
        )
        pen.text((lay["name_x2"], dy2), lay["header_name"], font=heading, fill=accent, anchor="lm")
        if lay["subtitle"]:
            pen.text(
                (lay["after_name2"], dy2), lay["subtitle"], font=small, fill=sub_ink, anchor="lm"
            )
        if lay["ref_label"]:
            pen.text(
                (lay["right_x2"], dy2), lay["ref_label"], font=small, fill=ref_ink, anchor="rm"
            )

        shown, cursor = _slice_body(lay["body"], visible_chars)
        pad2 = pad * ss
        lh2 = lh * ss
        top2 = body_top * ss
        for i, row in enumerate(shown):
            pen.text((pad2, top2 + i * lh2), row, font=font, fill=ink, anchor="lt")
        if cursor is not None:
            row_idx, prefix = cursor
            cx2 = pad2 + round(font.getlength(prefix)) + round(3 * s * ss)
            cy2 = top2 + row_idx * lh2 + round(3.5 * s * ss)
            cw2 = max(4, round(2.2 * s * ss))
            ch2 = round(lay["body_sz"] * 1.85)
            if cx2 + cw2 < w2 - pad2:
                pen.rounded_rectangle(
                    (cx2, cy2, cx2 + cw2, cy2 + ch2), radius=max(2, cw2 // 2), fill=accent
                )
        return hi.resize((w, h), Image.Resampling.LANCZOS)
    finally:
        hi.close()


def render_transparent(
    width: int,
    text: str,
    kind: str,
    refs: list[int],
    *,
    speaker: str | None = None,
    deep: bool = False,
    visible_chars: int | None = None,
    layout=None,
) -> Image.Image:
    """2x SSAA crisp transparent floating typography with delicate outline & directional shadow."""
    lay = layout or _prepare_layout(width, text, kind, refs, speaker, deep)
    w, h, s, ss = lay["w"], lay["h"], lay["s"], lay["ss"]
    px, pad, lh, body_top = lay["px"], lay["pad"], lay["lh"], lay["body_top"]
    font, heading, small = lay["font"], lay["heading"], lay["small"]

    if deep:
        accent = (186, 244, 227, 255)
        sub_ink = (212, 236, 228, 248)
        ref_ink = (182, 218, 207, 242)
        ink = (246, 255, 252, 255)
    else:
        accent = (247, 220, 158, 255)
        sub_ink = (236, 228, 212, 248)
        ref_ink = (224, 210, 186, 242)
        ink = (255, 252, 245, 255)

    body_stroke = max(2, round(2.5 * s))
    head_stroke = max(2, round(2.2 * s))
    small_stroke = max(2, round(1.8 * s))
    body_stroke_col = (14, 16, 22, 220)
    head_stroke_col = (14, 16, 22, 212)
    small_stroke_col = (14, 16, 22, 200)
    shadow_col = (10, 12, 18, 145)
    shadow_dy2 = max(2, round(1.5 * s * ss))

    w2, h2 = w * ss, h * ss
    pad2 = pad * ss
    lh2 = lh * ss
    top2 = body_top * ss
    dx2, dy2 = (pad + px(5)) * ss, px(22) * ss
    d_rx2, d_ry2 = px(4.8) * ss, px(6.2) * ss

    name_x2 = lay["trans_name_x2"]
    sub_x2 = name_x2 + heading.getlength(lay["trans_name"])
    ref_x2 = (
        sub_x2
        + (small.getlength(lay["trans_sub"]) if lay["trans_sub"] else 0)
        + lay["trans_ref_gap2"]
    )
    shown, cursor = _slice_body(lay["body"], visible_chars)

    cursor_box = None
    if cursor is not None:
        row_idx, prefix = cursor
        cx2 = pad2 + round(font.getlength(prefix)) + round(3 * s * ss)
        cy2 = top2 + row_idx * lh2 + round(3.5 * s * ss)
        cw2 = max(4, round(2.2 * s * ss))
        ch2 = round(lay["body_sz"] * 1.85)
        if cx2 + cw2 < w2 - pad2:
            cursor_box = (cx2, cy2, cx2 + cw2, cy2 + ch2, max(2, cw2 // 2))

    # Layer 1: clean directional drop shadow (no fat +1 stroke bloom).
    shadow_raw = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    shadow = None
    fg = None
    hi = None
    try:
        sp = ImageDraw.Draw(shadow_raw)
        sy2 = dy2 + shadow_dy2
        sp.polygon(
            [(dx2, sy2 - d_ry2), (dx2 + d_rx2, sy2), (dx2, sy2 + d_ry2), (dx2 - d_rx2, sy2)],
            fill=shadow_col,
        )
        sp.text((name_x2, sy2), lay["trans_name"], font=heading, fill=shadow_col, anchor="lm")
        if lay["trans_sub"]:
            sp.text((sub_x2, sy2), lay["trans_sub"], font=small, fill=shadow_col, anchor="lm")
        if lay["trans_ref"]:
            sp.text((ref_x2, sy2), lay["trans_ref"], font=small, fill=shadow_col, anchor="lm")
        for i, row in enumerate(shown):
            sp.text(
                (pad2, top2 + i * lh2 + shadow_dy2),
                row,
                font=font,
                fill=shadow_col,
                anchor="lt",
            )
        if cursor_box is not None:
            cx0, cy0, cx1, cy1, cr = cursor_box
            sp.rounded_rectangle(
                (cx0, cy0 + shadow_dy2, cx1, cy1 + shadow_dy2), radius=cr, fill=shadow_col
            )
        shadow = shadow_raw.filter(ImageFilter.GaussianBlur(radius=max(2.0, 2.4 * s * ss)))

        # Layer 2: sharp foreground glyphs with delicate thin outline.
        fg = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        pen = ImageDraw.Draw(fg)
        pen.polygon(
            [(dx2, dy2 - d_ry2), (dx2 + d_rx2, dy2), (dx2, dy2 + d_ry2), (dx2 - d_rx2, dy2)],
            fill=accent,
            outline=head_stroke_col,
            width=max(2, round(1.6 * s)),
        )
        pen.text(
            (name_x2, dy2),
            lay["trans_name"],
            font=heading,
            fill=accent,
            anchor="lm",
            stroke_width=head_stroke,
            stroke_fill=head_stroke_col,
        )
        if lay["trans_sub"]:
            pen.text(
                (sub_x2, dy2),
                lay["trans_sub"],
                font=small,
                fill=sub_ink,
                anchor="lm",
                stroke_width=small_stroke,
                stroke_fill=small_stroke_col,
            )
        if lay["trans_ref"]:
            pen.text(
                (ref_x2, dy2),
                lay["trans_ref"],
                font=small,
                fill=ref_ink,
                anchor="lm",
                stroke_width=small_stroke,
                stroke_fill=small_stroke_col,
            )
        for i, row in enumerate(shown):
            pen.text(
                (pad2, top2 + i * lh2),
                row,
                font=font,
                fill=ink,
                anchor="lt",
                stroke_width=body_stroke,
                stroke_fill=body_stroke_col,
            )
        if cursor_box is not None:
            cx0, cy0, cx1, cy1, cr = cursor_box
            pen.rounded_rectangle(
                (cx0, cy0, cx1, cy1),
                radius=cr,
                fill=accent,
                outline=(14, 16, 22, 165),
                width=1,
            )

        hi = Image.alpha_composite(shadow, fg)
        return hi.resize((w, h), Image.Resampling.LANCZOS)
    finally:
        shadow_raw.close()
        if shadow is not None:
            shadow.close()
        if fg is not None:
            fg.close()
        if hi is not None:
            hi.close()


def render_overlay(
    width: int,
    text: str,
    kind: str,
    refs: list[int],
    *,
    speaker: str | None = None,
    deep: bool = False,
    style: str = "transparent",
    visible_chars: int | None = None,
    layout=None,
) -> Image.Image:
    if style == "card":
        return render_card(
            width,
            text,
            kind,
            refs,
            speaker=speaker,
            deep=deep,
            visible_chars=visible_chars,
            layout=layout,
        )
    return render_transparent(
        width,
        text,
        kind,
        refs,
        speaker=speaker,
        deep=deep,
        visible_chars=visible_chars,
        layout=layout,
    )


def card(
    width: int,
    text: str,
    kind: str,
    refs: list[int],
    *,
    speaker: str | None = None,
    deep: bool = False,
):
    """Backward-compatible opaque RGB card raster shared with offline previews and tests."""
    rgba = render_card(width, text, kind, refs, speaker=speaker, deep=deep)
    bg = Image.new("RGB", rgba.size, "#1f2327" if deep else "#222428")
    bg.paste(rgba, mask=rgba.split()[3])
    return bg


def premultiply_bgra(image: Image.Image) -> bytes:
    """Convert RGBA PIL image into 32-bit premultiplied BGRA bytes for UpdateLayeredWindow."""
    rgba = image.convert("RGBA")
    arr = np.asarray(rgba, dtype=np.uint16)
    alpha = arr[:, :, 3:4]
    rgb = (arr[:, :, :3] * alpha + 127) // 255
    bgra = np.empty((arr.shape[0], arr.shape[1], 4), dtype=np.uint8)
    bgra[:, :, 0] = rgb[:, :, 2]
    bgra[:, :, 1] = rgb[:, :, 1]
    bgra[:, :, 2] = rgb[:, :, 0]
    bgra[:, :, 3] = arr[:, :, 3]
    return bgra.tobytes()


def card_width(bounds) -> int:
    left, top, right, bottom = bounds
    x, _, r, _ = viewport(right - left, bottom - top)
    w = r - x
    pad = max(12, round(w * 0.022))
    return min(w - 2 * pad, max(min(390, w // 2), min(round(w * 0.30), 800)))


def placement(bounds, side):
    left, top, right, bottom = bounds
    x, y, r, _ = viewport(right - left, bottom - top)
    w = r - x
    pad = max(12, round(w * 0.022))
    width = card_width(bounds)
    return (left + (x + pad if side == "left" else r - pad - width), top + y + pad, width)


def random_placement(
    bounds,
    card_size: tuple[int, int],
    *,
    avoid: list[tuple[float, float, float, float]] | None = None,
    last_zone: str | None = None,
    rng: random.Random | None = None,
) -> tuple[int, int, str]:
    """Choose a random safe position inside the 16:9 viewport avoiding dialogue & face."""
    left, top, right, bottom = bounds
    vx, vy, vr, vb = viewport(right - left, bottom - top)
    gw, gh = vr - vx, vb - vy
    gx, gy = left + vx, top + vy
    cw, ch = card_size
    pad_x = max(12, round(gw * 0.022))
    pad_y = max(12, round(gh * 0.028))

    y_limit = 0.61
    if avoid:
        tops = [box[1] for box in avoid if box and len(box) == 4]
        if tops:
            y_limit = max(0.35, min(0.61, min(tops) - 0.02))

    max_x_bound = max(gx + pad_x, gx + gw - pad_x - cw)
    max_y_bound = max(gy + pad_y, gy + gh - pad_y - ch)
    safe_bottom_y = min(max_y_bound, gy + round(gh * y_limit) - ch - max(6, round(gh * 0.01)))
    max_y = max(gy + pad_y, safe_bottom_y)

    face_left = gx + round(gw * 0.34)
    face_right = gx + round(gw * 0.66)
    face_top = gy + round(gh * 0.20)

    jitter_x = round(gw * 0.045)
    left_x_min = gx + pad_x
    left_x_max = max(left_x_min, min(face_left - cw, left_x_min + jitter_x))
    right_x_max = max_x_bound
    right_x_min = min(right_x_max, max(face_right, right_x_max - jitter_x))

    top_y_min = gy + pad_y
    top_y_max = max(top_y_min, min(max_y, gy + round(gh * 0.14)))
    mid_y_min = gy + round(gh * 0.22)

    candidates: list[tuple[str, int, int, int, int]] = []
    # Top-left & top-right: safe when horizontally clear of face OR vertically above face.
    left_clear = left_x_min + cw <= face_left
    right_clear = right_x_max >= face_right
    above_face = top_y_min + ch <= face_top

    if left_clear or above_face:
        ty_max = top_y_max if left_clear else max(top_y_min, min(top_y_max, face_top - ch))
        candidates.append(("top_left", left_x_min, left_x_max, top_y_min, ty_max))
    if above_face:
        cx_min = max(left_x_min, gx + round((gw - cw) * 0.36))
        cx_max = min(right_x_max, gx + round((gw - cw) * 0.64))
        if cx_min <= cx_max:
            cy_max = max(top_y_min, min(max_y, face_top - ch - 4))
            candidates.append(("top_center", cx_min, cx_max, top_y_min, cy_max))
    if right_clear or above_face:
        ty_max = top_y_max if right_clear else max(top_y_min, min(top_y_max, face_top - ch))
        candidates.append(("top_right", right_x_min, right_x_max, top_y_min, ty_max))
    if left_clear and mid_y_min <= max_y:
        candidates.append(("mid_left", left_x_min, left_x_max, mid_y_min, max_y))
    if right_clear and mid_y_min <= max_y:
        candidates.append(("mid_right", right_x_min, right_x_max, mid_y_min, max_y))

    if not candidates:
        candidates = [
            ("top_left", left_x_min, left_x_min, top_y_min, top_y_min),
            ("top_right", right_x_max, right_x_max, top_y_min, top_y_min),
        ]

    pool = [z for z in candidates if z[0] != last_zone]
    if not pool:
        pool = candidates
    gen = rng if rng is not None else random
    zone, x0, x1, y0, y1 = gen.choice(pool)
    x = gen.randint(x0, x1) if x1 > x0 else x0
    y = gen.randint(y0, y1) if y1 > y0 else y0
    x = max(left + vx + pad_x, min(x, max_x_bound))
    y = max(top + vy + pad_y, min(y, max_y_bound))
    return (x, y, zone)


def _setup_layered_sigs(user32, gdi32) -> None:
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.UpdateLayeredWindow.argtypes = [
        wintypes.HWND,
        wintypes.HDC,
        ctypes.POINTER(wintypes.POINT),
        ctypes.POINTER(wintypes.SIZE),
        wintypes.HDC,
        ctypes.POINTER(wintypes.POINT),
        wintypes.COLORREF,
        ctypes.POINTER(_BLENDFUNCTION),
        wintypes.DWORD,
    ]
    user32.UpdateLayeredWindow.restype = wintypes.BOOL

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(_BITMAPINFOHEADER),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL


class NativeCard:
    """Layered Win32 popup rendered with 32-bit premultiplied BGRA via UpdateLayeredWindow."""

    def __init__(self):
        import win32api
        import win32con as c
        import win32gui as gui

        self.gui = gui
        self.c = c
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        _setup_layered_sigs(self.user32, self.gdi32)
        self._last_image = None
        self._last_bgra = None
        self._last_size = None
        self.window = None
        self.instance = win32api.GetModuleHandle(None)
        cls = gui.WNDCLASS()
        self.name = cls.lpszClassName = "TongxiCaption" + uuid.uuid4().hex
        cls.hInstance = self.instance
        cls.lpfnWndProc = self.handle
        gui.RegisterClass(cls)
        try:
            flags = (
                c.WS_EX_TOPMOST
                | c.WS_EX_TOOLWINDOW
                | c.WS_EX_TRANSPARENT
                | c.WS_EX_LAYERED
                | 0x08000000
            )
            self.window = gui.CreateWindowEx(
                flags, self.name, "同席 · 豆子", c.WS_POPUP, 0, 0, 1, 1, 0, 0, self.instance, None
            )
        except Exception:
            self.close()
            raise

    def handle(self, hwnd, msg, w, l):
        g, c = self.gui, self.c
        if msg == c.WM_NCHITTEST:
            return c.HTTRANSPARENT
        if msg == c.WM_MOUSEACTIVATE:
            return c.MA_NOACTIVATE
        if msg == c.WM_ERASEBKGND:
            return 1
        return g.DefWindowProc(hwnd, msg, w, l)

    def show(self, x, y, image, alpha=255):
        g, c = self.gui, self.c
        if image is not self._last_image:
            self._last_bgra = premultiply_bgra(image)
            self._last_size = image.size
            self._last_image = image
        w, h = self._last_size
        raw = self._last_bgra

        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # Top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        dst = wintypes.POINT(int(x), int(y))
        src = wintypes.POINT(0, 0)
        size = wintypes.SIZE(w, h)
        blend = _BLENDFUNCTION(0, 0, max(0, min(255, int(alpha))), 1)  # AC_SRC_OVER, AC_SRC_ALPHA

        screen_dc = None
        mem_dc = None
        hbitmap = None
        old_obj = None
        try:
            screen_dc = self.user32.GetDC(None)
            if not screen_dc:
                raise OSError("GetDC failed")
            mem_dc = self.gdi32.CreateCompatibleDC(screen_dc)
            if not mem_dc:
                raise OSError("CreateCompatibleDC failed")
            bits = ctypes.c_void_p()
            hbitmap = self.gdi32.CreateDIBSection(
                screen_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0
            )
            if not hbitmap or not bits.value:
                raise OSError("CreateDIBSection failed")
            ctypes.memmove(bits.value, raw, len(raw))
            old_obj = self.gdi32.SelectObject(mem_dc, hbitmap)
            if not old_obj:
                raise OSError("SelectObject failed")
            ok = self.user32.UpdateLayeredWindow(
                self.window,
                screen_dc,
                ctypes.byref(dst),
                ctypes.byref(size),
                mem_dc,
                ctypes.byref(src),
                0,
                ctypes.byref(blend),
                2,  # ULW_ALPHA
            )
            if not ok:
                raise OSError("UpdateLayeredWindow failed")
        finally:
            if old_obj and mem_dc:
                with contextlib.suppress(Exception):
                    self.gdi32.SelectObject(mem_dc, old_obj)
            if hbitmap:
                with contextlib.suppress(Exception):
                    self.gdi32.DeleteObject(hbitmap)
            if mem_dc:
                with contextlib.suppress(Exception):
                    self.gdi32.DeleteDC(mem_dc)
            if screen_dc:
                with contextlib.suppress(Exception):
                    self.user32.ReleaseDC(None, screen_dc)

        g.SetWindowPos(
            self.window,
            c.HWND_TOPMOST,
            0,
            0,
            0,
            0,
            c.SWP_NOMOVE | c.SWP_NOSIZE | c.SWP_NOACTIVATE | c.SWP_SHOWWINDOW,
        )
        g.PumpWaitingMessages()

    def hide(self):
        g, c = self.gui, self.c
        g.ShowWindow(self.window, c.SW_HIDE)
        g.PumpWaitingMessages()

    def ensure_top(self, target_hwnd):
        g, c = self.gui, self.c
        flags = c.SWP_NOMOVE | c.SWP_NOSIZE | c.SWP_NOACTIVATE | c.SWP_SHOWWINDOW
        if not g.IsWindowVisible(self.window):
            g.SetWindowPos(self.window, c.HWND_TOPMOST, 0, 0, 0, 0, flags)
            return
        if not (g.GetWindowLong(self.window, c.GWL_EXSTYLE) & c.WS_EX_TOPMOST):
            g.SetWindowPos(self.window, c.HWND_TOPMOST, 0, 0, 0, 0, flags)
            return
        cur = self.window
        for _ in range(256):
            cur = g.GetWindow(cur, c.GW_HWNDPREV)
            if not cur:
                return
            if cur == target_hwnd:
                g.SetWindowPos(self.window, c.HWND_TOPMOST, 0, 0, 0, 0, flags)
                return

    def close(self):
        self._last_image = None
        self._last_bgra = None
        self._last_size = None
        if self.window:
            with contextlib.suppress(Exception):
                self.gui.DestroyWindow(self.window)
            self.window = None
        with contextlib.suppress(Exception):
            self.gui.UnregisterClass(self.name, self.instance)


class Overlay:
    def __init__(self, *, avoid_provider: Callable[[], list] | None = None):
        self.cancel = threading.Event()
        self.error = ""
        self._lock = threading.Lock()
        self._thread = None
        self._last_zone: str | None = None
        self._avoid_provider = avoid_provider

    def hide(self):
        with self._lock:
            self.cancel.set()

    def show(self, text, kind, refs, prefs, *, speaker=None, deep=False, avoid=None):
        with self._lock:
            self.cancel.set()
            if os.name != "nt" or prefs.position == "panel":
                return
            prev = self._thread
            stop = threading.Event()
            self.cancel = stop
            self.error = ""
            if avoid is None and self._avoid_provider is not None:
                with contextlib.suppress(Exception):
                    avoid = self._avoid_provider()
            thread = threading.Thread(
                target=self._run,
                args=(stop, text, kind, refs, prefs, speaker, deep, prev, avoid),
                daemon=True,
                name="tongxi-caption",
            )
            self._thread = thread
            thread.start()

    def _run(self, stop, text, kind, refs, prefs, speaker=None, deep=False, prev=None, avoid=None):
        import win32gui as gui

        win = None
        try:
            if prev is not None and prev.is_alive():
                prev.join(timeout=0.5)
            if stop.is_set():
                return
            with contextlib.suppress(AttributeError, OSError):
                u32 = ctypes.WinDLL("user32", use_last_error=True)
                u32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
                u32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
                u32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))

            style = getattr(prefs, "overlay_style", "transparent")
            use_typewriter = bool(getattr(prefs, "typewriter", True))
            wait_until = time.monotonic() + max(15, prefs.seconds)
            target = capture.game_window()
            shown_until = None
            last_rect = None
            pos = None
            width = 0
            full_text_flat = ""
            total_chars = 0
            shown_chars = 0
            typing_done = not use_typewriter
            next_char_at = None
            last_drawn = None
            cached_img = None
            visible = False

            while not stop.is_set():
                now = time.monotonic()
                if shown_until is not None:
                    if now >= shown_until:
                        break
                elif now >= wait_until:
                    break
                if target is None or not gui.IsWindow(target.hwnd):
                    if win and visible:
                        win.hide()
                        visible = False
                    next_char_at = None
                    target = capture.game_window()
                    if target is None:
                        gui.PumpWaitingMessages()
                        stop.wait(0.10)
                        continue
                focused = (
                    capture.still_available(target) and gui.GetForegroundWindow() == target.hwnd
                )
                if not focused:
                    if win and visible:
                        win.hide()
                        visible = False
                    next_char_at = None
                    gui.PumpWaitingMessages()
                    stop.wait(0.08)
                    continue
                try:
                    a, b, c_x, d_y = gui.GetClientRect(target.hwnd)
                    rect = (
                        *gui.ClientToScreen(target.hwnd, (a, b)),
                        *gui.ClientToScreen(target.hwnd, (c_x, d_y)),
                    )
                except Exception:
                    if not gui.IsWindow(target.hwnd) or not capture.still_available(target):
                        if win and visible:
                            win.hide()
                            visible = False
                        next_char_at = None
                        target = None
                        gui.PumpWaitingMessages()
                        stop.wait(0.08)
                        continue
                    raise

                if rect != last_rect or pos is None:
                    width = card_width(rect)
                    if width < 240:
                        if win and visible:
                            win.hide()
                            visible = False
                        next_char_at = None
                        gui.PumpWaitingMessages()
                        stop.wait(0.08)
                        continue
                    lay = _prepare_layout(width, text, kind, refs, speaker, deep)
                    full_text_flat = "".join(lay["body"])
                    typing_scale = _typing_scale(full_text_flat)
                    total_chars = lay["total_chars"]
                    if prefs.position == "random":
                        x, y, zone = random_placement(
                            rect,
                            (lay["w"], lay["h"]),
                            avoid=avoid,
                            last_zone=self._last_zone,
                        )
                        self._last_zone = zone
                    else:
                        x, y, width = placement(rect, prefs.position)
                    pos = (x, y)
                    last_rect = rect
                    cached_img = None
                    last_drawn = None
                    if not use_typewriter or total_chars <= 1:
                        typing_done = True
                        shown_chars = total_chars
                    elif shown_chars == 0:
                        shown_chars = 1
                        typing_done = False

                if not typing_done:
                    if next_char_at is None:
                        ch = full_text_flat[min(shown_chars - 1, total_chars - 1)]
                        next_char_at = now + char_delay(ch) * typing_scale
                    else:
                        while not typing_done and now >= next_char_at:
                            shown_chars += 1
                            if shown_chars >= total_chars:
                                shown_chars = total_chars
                                typing_done = True
                                break
                            ch = full_text_flat[shown_chars - 1]
                            next_char_at += char_delay(ch) * typing_scale
                    if typing_done and shown_until is None:
                        shown_until = time.monotonic() + prefs.seconds
                elif shown_until is None:
                    shown_until = time.monotonic() + prefs.seconds

                alpha = 255
                fading = False
                if typing_done and shown_until is not None:
                    remaining = shown_until - time.monotonic()
                    if remaining <= 0:
                        break
                    if remaining < FADE_SECONDS:
                        fading = True
                        alpha = max(0, min(255, round(255 * (remaining / FADE_SECONDS))))

                desired_key = (pos, shown_chars if not typing_done else None, alpha)
                if not visible or desired_key != last_drawn:
                    if cached_img is None or last_drawn is None or last_drawn[1] != desired_key[1]:
                        cached_img = render_overlay(
                            width,
                            text,
                            kind,
                            refs,
                            speaker=speaker,
                            deep=deep,
                            style=style,
                            visible_chars=desired_key[1],
                            layout=lay,
                        )
                    win = win or NativeCard()
                    if stop.is_set() or gui.GetForegroundWindow() != target.hwnd:
                        continue
                    if alpha == 255:
                        win.show(pos[0], pos[1], cached_img)
                    else:
                        win.show(pos[0], pos[1], cached_img, alpha)
                    visible = True
                    last_drawn = desired_key
                else:
                    win.ensure_top(target.hwnd)
                gui.PumpWaitingMessages()
                step = 0.03 if (not typing_done or fading) else 0.08
                if not typing_done:
                    # Drawing can already take most of a frame. Don't add a full
                    # sleep on top when the next glyph is due.
                    step = max(0.003, min(step, next_char_at - time.monotonic()))
                stop.wait(step)
        except Exception:  # noqa: BLE001
            if stop is self.cancel:
                self.error = "字幕暂时不可用，短评仍保存在面板。"
        finally:
            if win:
                win.close()
