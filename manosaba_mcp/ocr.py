"""Recognize stable, visible *rows*, not full screenshots or game resources."""

from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np
from PIL import Image

from .models import Layout

UI = re.compile(
    r"^(?:auto|menu|log|skip|load|save|options|new\s*game|gallery|exit|"
    r"自动|快进|回看|存档|读档|返回|设置|关闭|跳过|上一页|下一页)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Reading:
    text: str
    speaker: str = ""
    confidence: float = 1.0

    @property
    def key(self) -> str:
        # Never deduplicate by semantic similarity. A digit or a negation matters.
        return self.speaker + "\n" + "".join(self.text.split())


def viewport(width: int, height: int) -> tuple[int, int, int, int]:
    """Unity game area, assuming centered 16:9 letterboxing."""
    w, h = min(width, round(height * 16 / 9)), min(height, round(width * 9 / 16))
    x, y = (width - w) // 2, (height - h) // 2
    return (x, y, x + w, y + h)


def rect(width, height, box):
    x, y, r, b = viewport(width, height)
    return tuple(
        round(coord * dim) + offset
        for coord, dim, offset in zip(box, (r - x, b - y, r - x, b - y), (x, y, x, y))
    )


def preview(image: Image.Image, layout: Layout, area: str) -> Image.Image:
    if area == "dialogue":
        parts = [rect(*image.size, box) for box in (layout.body, layout.name) if box]
        image = image.crop(
            (
                min(p[0] for p in parts),
                min(p[1] for p in parts),
                max(p[2] for p in parts),
                max(p[3] for p in parts),
            )
        )
    else:
        image = image.crop(viewport(*image.size))
    w = {"scene": 1024, "dialogue": 1120, "detail": 1920}[area]
    image.thumbnail((w, w), Image.Resampling.LANCZOS)
    return image


def strips(frame: np.ndarray, layout: Layout):
    """Input is WGC's BGRA, or a BGR fixture."""
    import cv2

    h, w = frame.shape[:2]
    game_height = viewport(w, h)[3] - viewport(w, h)[1]
    bx, by, br, bb = rect(w, h, layout.body)
    body_crop = frame[by:bb, bx:br]
    body_gray = cv2.cvtColor(
        body_crop, cv2.COLOR_BGRA2GRAY if body_crop.shape[2] == 4 else cv2.COLOR_BGR2GRAY
    )
    if layout.dark_text:
        body_gray = 255 - body_gray

    name_gray = None
    name_bgr = None
    if layout.name:
        nx, ny, nr, nb = rect(w, h, layout.name)
        name_crop = frame[ny:nb, nx:nr]
        name_bgr = name_crop[:, :, :3].copy()
        if layout.dark_text:
            name_gray = 255 - cv2.cvtColor(name_bgr, cv2.COLOR_BGR2GRAY)
        else:
            # Max channel preserves bright colored first characters for Stability detection.
            b, g, r = cv2.split(name_bgr)
            name_gray = cv2.max(cv2.max(b, g), r)
    return body_gray, name_gray, game_height, name_bgr


def _ignore_advance_icon(mask, layout: Layout, base: int):
    """Exclude the isolated blinking mark from settling only. Never crop OCR input."""
    left, top, right, bottom = layout.body
    h, w = mask.shape
    # Fractions of the 16:9 game viewport, independent of a custom dialogue box.
    x0 = round((0.803 - left) * w / (right - left))
    x1 = min(w, round((0.850 - left) * w / (right - left)))
    y0 = max(0, round((0.892 - top) * h / (bottom - top)))
    y1 = min(h, round((0.965 - top) * h / (bottom - top)))
    gap = max(1, round(base * 0.081))  # same run separation as row_images
    if x0 < gap or x0 >= x1 or y0 >= y1:
        return
    band = mask[y0:y1]
    if not band[:, x0 - gap : x0].any() and not band[:, x1 : x1 + gap].any():
        band[:, x0:x1] = 0


def signature(parts, layout: Layout):
    """Keep nameplate animation independent of the dialogue's settle timer."""
    import cv2

    layers = []
    for i, size in enumerate(((600, 100), (250, 32))):
        gray = parts[i]
        if gray is not None:
            mask = cv2.threshold(gray, layout.threshold, 255, cv2.THRESH_BINARY)[1]
            if i == 0:
                _ignore_advance_icon(mask, layout, parts[2])
            layers.append(cv2.resize(mask, size, interpolation=cv2.INTER_AREA).reshape(-1))
    return layers[0], layers[1] if len(layers) > 1 else None


class Stability:
    """A frame is recognized once its text stops changing. Blank resets allow later repeats."""

    def __init__(self, layout: Layout):
        self.delay = layout.settle_ms / 1000
        self.prev = None
        self.since = 0.0
        self.done = False

    def ready(self, pixels: np.ndarray, now: float) -> bool:
        import cv2

        changed = self.prev is None
        if not changed:
            diff = cv2.absdiff(pixels, self.prev)
            # Compare to a fixed reference so that slow typewriter animation accumulates.
            changed = np.count_nonzero(diff > 36) > 6
        if changed:
            self.prev = pixels
            self.since = now
            self.done = False
        if self.done or now - self.since < self.delay:
            return False
        self.done = True
        return True


def spans(index: np.ndarray, gap: int):
    if index.size:
        for part in np.split(index, np.flatnonzero(np.diff(index) > gap) + 1):
            yield int(part[0]), int(part[-1]) + 1


def row_images(gray, base, layout, *, name=False):
    """Segment by projected white strokes; the detector commonly drops long dashes."""
    if gray is None:
        return
    import cv2

    m = gray >= layout.threshold
    active = np.flatnonzero(m.sum(1) >= max(2, round(base / 650)))
    dy, dx = max(3, round(base * 0.011)), max(6, round(base * 0.023))
    for top, bottom in spans(active, max(3, round(base * 0.0048))):
        height = bottom - top
        if height < max(3, base * 0.005) or height > base * (0.16 if name else 0.054):
            continue
        part = m[top:bottom]
        # Isolated white UI (e.g. the continue icon) to the right of a line is not text.
        runs = list(spans(np.flatnonzero(part.any(0)), round(base * 0.081)))
        if not runs:
            continue
        left, right = runs[0]
        if not name and left > gray.shape[1] * 0.28:
            continue
        if right - left < max(3, base * 0.004) or part[:, left:right].mean() > 0.69:
            continue
        crop = gray[max(0, top - dy) : bottom + dy, max(0, left - dx) : right + dx]
        # Local contrast, remove the semi-transparent scene, keep thin punctuation.
        floor = max(0, layout.threshold - 88)
        lut = np.clip((np.arange(256, dtype=float) - floor) * (255 / (245 - floor)), 0, 255).astype(
            np.uint8
        )
        enhanced = 255 - cv2.LUT(crop, lut)
        yield enhanced


def _merge_name_boxes(boxes, txts, scores) -> tuple[str, float] | None:
    """Merge horizontally adjacent speaker-name boxes (e.g. oversized colored initial + rest)."""
    if txts is None or scores is None or not len(txts) or not len(scores):
        return None
    items = []
    for i, (raw_txt, raw_score) in enumerate(zip(txts, scores)):
        text = str(raw_txt).strip()
        score = float(raw_score)
        if not text or score < 0.62 or UI.fullmatch(text) or len(text) > 24:
            continue
        if not any(ch.isalnum() for ch in text):
            continue
        if boxes is not None and i < len(boxes):
            pts = np.asarray(boxes[i], dtype=float)
            x0, x1 = float(pts[:, 0].min()), float(pts[:, 0].max())
            y0, y1 = float(pts[:, 1].min()), float(pts[:, 1].max())
        else:
            x0, x1, y0, y1 = float(i * 10), float(i * 10 + 10), 0.0, 20.0
        items.append((x0, x1, y0, y1, text, score))
    if not items:
        return None
    items.sort(key=lambda it: it[0])
    # Group boxes that share vertical overlap / baseline alignment and sit adjacent horizontally.
    groups: list[list[tuple[float, float, float, float, str, float]]] = []
    for item in items:
        x0, x1, y0, y1, _, _ = item
        h = max(1.0, y1 - y0)
        placed = False
        for group in groups:
            gx0 = min(g[0] for g in group)
            gx1 = max(g[1] for g in group)
            gy0 = min(g[2] for g in group)
            gy1 = max(g[3] for g in group)
            gh = max(1.0, gy1 - gy0)
            v_overlap = min(y1, gy1) - max(y0, gy0)
            min_h = min(h, gh)
            max_h = max(h, gh)
            # Same speaker line: overlapping vertical band (or close baseline) and reasonable horizontal gap.
            v_aligned = v_overlap >= min_h * 0.25 or abs(y1 - gy1) <= max_h * 0.45
            h_close = x0 - gx1 <= max_h * 1.6 and x1 >= gx0
            if v_aligned and h_close:
                group.append(item)
                placed = True
                break
        if not placed:
            groups.append([item])
    # Pick the strongest speaker group (prefer higher combined text weight * confidence).
    best = max(groups, key=lambda g: (sum(len(it[4]) * it[5] for it in g), max(it[5] for it in g)))
    best.sort(key=lambda it: it[0])
    merged = ""
    for _, _, _, _, part, _ in best:
        if (
            merged
            and merged[-1].isascii()
            and merged[-1].isalnum()
            and part[0].isascii()
            and part[0].isalnum()
        ):
            merged += " "
        merged += part
    merged = merged.strip()
    if not merged or len(merged) > 24 or UI.fullmatch(merged):
        return None
    min_score = min(it[5] for it in best)
    if len(merged) == 1 and (merged.isascii() or min_score < 0.80):
        return None
    return merged, min_score


class Reader:
    def __init__(self):
        from rapidocr import RapidOCR

        self.ocr = RapidOCR(
            params={
                "Global.log_level": "warning",
                "Global.use_cls": False,
                "Global.use_det": False,
                "EngineConfig.onnxruntime.intra_op_num_threads": 3,
                "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            }
        )
        self._name_ocr = None

    def _get_name_ocr(self):
        if self._name_ocr is None:
            from rapidocr import RapidOCR

            self._name_ocr = RapidOCR(
                params={
                    "Global.log_level": "error",
                    "Global.use_cls": False,
                    "Global.use_det": True,
                    # This is a cropped nameplate. Avoid expanding its short side
                    # to the detector's full-page default of 736 pixels.
                    "Det.limit_side_len": 288,
                    "EngineConfig.onnxruntime.intra_op_num_threads": 3,
                    "EngineConfig.onnxruntime.inter_op_num_threads": 1,
                }
            )
        return self._name_ocr

    def _read(self, gray, base, layout, name):
        found = []
        for row in row_images(gray, base, layout, name=name):
            result = self.ocr(row, use_det=False, use_cls=False)
            if not result.txts:
                continue
            text, score = result.txts[0].strip(), float(result.scores[0])
            if not text or score < (0.80 if name else 0.56) or UI.fullmatch(text):
                continue
            has_word = any(ch.isalnum() for ch in text)
            if name:
                # Match the detector's noise rules on the recognition-only path.
                if not has_word or len(text) > 24 or (len(text) == 1 and text.isascii()):
                    continue
            elif not has_word and not re.fullmatch(r"[.。…？！!?—「」]{2,}", text):
                continue
            found.append((text, score))
            if len(found) >= (1 if name else 5):
                break
        return found

    def _read_name(self, name_bgr, name_gray, base, layout):
        if name_bgr is None or not name_bgr.size or name_gray is None:
            return self._read(name_gray, base, layout, True)
        import cv2

        if cv2.meanStdDev(name_bgr)[1].max() < 2.0:
            return []
        rows = np.flatnonzero((name_gray >= layout.threshold).sum(1) >= 2)
        # Short single-line nameplates usually need recognition only. A tall or
        # staggered initial still gets the box detector and fragment merging.
        simple = bool(len(rows) and rows[-1] - rows[0] + 1 <= base * 0.05)
        fast = self._read(name_gray, base, layout, True) if simple else []
        if fast and fast[0][1] >= 0.90:
            return fast
        result = self._get_name_ocr()(name_bgr, use_det=True, use_cls=False)
        merged = _merge_name_boxes(
            getattr(result, "boxes", None),
            getattr(result, "txts", None),
            getattr(result, "scores", None),
        )
        if merged and merged[1] >= 0.80:
            return [merged]
        return fast if simple else self._read(name_gray, base, layout, True)

    def read(self, parts, layout: Layout) -> Reading | None:
        body, name, base = parts[:3]
        name_bgr = parts[3] if len(parts) > 3 else None
        lines = self._read(body, base, layout, False)
        if not lines:
            return None
        speaker = self._read_name(name_bgr, name, base, layout)
        text = ""
        for line, _ in lines:
            if (
                text
                and text[-1].isascii()
                and text[-1].isalnum()
                and line[0].isascii()
                and line[0].isalnum()
            ):
                text += " "
            text += line
        who = speaker[0][0] if speaker and speaker[0][1] >= 0.80 else ""
        # An uncertain name is omitted. Never discard a clear quote because of it.
        return Reading(text, who, round(min(s for _, s in lines), 3))
