"""Schemas shared by the HTTP interface, watcher and MCP tools."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

ObservationKind = Literal["line", "testimony", "evidence", "scene", "choice"]
NoteKind = Literal["clue", "hypothesis", "question", "conflict", "alibi", "relation"]
OBSERVATIONS = ("line", "testimony", "evidence", "scene", "choice")
NOTES = ("clue", "hypothesis", "question", "conflict", "alibi", "relation")
LABELS = {
    "line": "对白",
    "testimony": "证词",
    "evidence": "物证",
    "scene": "现场",
    "choice": "选项",
    "clue": "线索",
    "hypothesis": "推测",
    "question": "待查",
    "conflict": "疑点",
    "alibi": "不在场",
    "relation": "关系",
    "reveal": "揭晓",
}
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
Body = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)]
Positive = Annotated[int, Field(strict=True, ge=1, le=2147483647)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    @field_validator("*", mode="before")
    @classmethod
    def clean_controls(cls, v):
        if isinstance(v, str):
            if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]", v):
                raise ValueError("文本含不可见的控制符。")
            return re.sub(r"[\r\n\t\u2028\u2029]+", " ", v).strip()
        return v


class Bound(Strict):
    case_id: Positive | None = None


class Observation(Bound):
    visible: Literal[True]
    kind: ObservationKind = "line"
    text: Body
    speaker: str = Field(default="", max_length=48)
    event_key: str | None = Field(default=None, min_length=1, max_length=120)

    @field_validator("visible", mode="before")
    @classmethod
    def actual_true(cls, v):
        if v is not True:
            raise ValueError("只接收玩家已经看到的内容。")
        return v


class Correction(Bound):
    target: Positive
    speaker: str = Field(default="", max_length=48)
    text: Body


class Note(Bound):
    kind: NoteKind = "clue"
    text: Body
    refs: list[Positive] = Field(default_factory=list, max_length=12)
    replaces: Positive | None = None

    @model_validator(mode="after")
    def check_refs(self):
        self.refs = list(dict.fromkeys(self.refs))
        if self.kind == "conflict" and len(self.refs) < 2:
            raise ValueError("标记疑点需要至少两条不同的依据。")
        return self


class Guess(Bound):
    suspect: Short
    method: str = Field(min_length=1, max_length=500)
    motive: str = Field(min_length=1, max_length=500)
    confidence: int = Field(strict=True, ge=0, le=100)


class Reveal(Bound):
    confirmed: Literal[True]
    truth: str = Field(min_length=1, max_length=400)

    @field_validator("confirmed", mode="before")
    @classmethod
    def confirmed_by_player(cls, value):
        if value is not True:
            raise ValueError("请先确认剧情已揭晓。")
        return value


class NewCase(Strict):
    title: Short


class Layout(Strict):
    # Normalized against the game's 16:9 content, not the desktop or title bar.
    body: tuple[float, float, float, float] = (0.205, 0.793, 0.83, 0.972)
    name: tuple[float, float, float, float] | None = (0.13, 0.635, 0.48, 0.790)
    threshold: int = Field(default=168, ge=80, le=235)
    settle_ms: int = Field(default=380, ge=160, le=1800)
    dark_text: bool = False

    @field_validator("body", "name")
    @classmethod
    def check_rect(cls, v):
        if v is not None:
            x, y, right, bottom = v
            if not (
                0 <= x < right <= 1
                and 0 <= y < bottom <= 1
                and right - x >= 0.03
                and bottom - y >= 0.018
            ):
                raise ValueError("识别框超出画面或太小。")
        return v


class Ask(Bound):
    question: str = Field(min_length=1, max_length=400)
    full: bool = False
