"""Response contracts shared by the HTTP handlers and the downloadable OpenAPI file."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .models import NoteKind, ObservationKind
from .subscriptions import Engine


class Health(BaseModel):
    name: str
    version: str
    demo: bool


class CaptureInfo(BaseModel):
    state: Literal["off", "waiting", "starting", "live", "error", "external"]
    enabled: bool
    message: str
    last_seq: int | None


class Status(BaseModel):
    case_id: int
    title: str
    count: int
    capture: CaptureInfo
    service: str | None
    demo: bool
    version: str


class Record(BaseModel):
    case_id: int
    seq: int = Field(description="案内递增编号。引用记录时用这个编号。")
    kind: ObservationKind | NoteKind | Literal["reveal"]
    speaker: str
    text: str
    source: Literal["ocr", "bridge", "player", "partner", "system"]
    refs: list[int]
    replaces: int | None
    superseded_by: int | None
    confidence: float | None = Field(
        description="OCR 正文置信度为 0 到 1，其他来源为空。旧记录可能含姓名评分。"
    )
    at: int = Field(description="Unix 毫秒时间戳")


class SealState(BaseModel):
    player: bool
    partner: bool
    revealed: bool


class SyncPage(BaseModel):
    case_id: int
    title: str
    cursor: str = Field(description="下次同步的 after，如 1:12。")
    has_more: bool
    earlier: int
    events: list[Record]
    highlights: list[Record]
    sealed: SealState


class SearchPage(BaseModel):
    case_id: int
    events: list[Record]
    before: int | None


class Receipt(BaseModel):
    case_id: int
    role: Literal["partner", "player"]
    receipt: str


class RevealedGuess(BaseModel):
    suspect: str
    method: str
    motive: str
    confidence: int
    receipt: str
    at: int = Field(description="Unix 秒时间戳")


class Seals(SealState):
    answers: dict[str, RevealedGuess] | None = None
    truth: str | None = None


class Selection(BaseModel):
    case_id: int
    kept: int
    total: int
    mode: Literal["selected", "wide", "unclear", "full"]


class Context(Selection):
    cursor: str
    ids: list[int]
    text: str


class Answer(Selection):
    answer: str
    cited: list[int]
    input_tokens: int | None
    output_tokens: int | None


class Error(BaseModel):
    detail: str


class Comment(BaseModel):
    id: int
    case_id: int
    mode: Literal["clue", "moment", "remark", "review"]
    text: str
    refs: list[int]
    provider: Engine | Literal["demo"] = Field(
        description="搭档标识。含原有代号、codex:模型、agy:模型系列、api:服务ID:模型或 demo。"
    )
    deep: bool = Field(default=False, description="是否为分工模式下由深度推理搭档主答的短评。")
    at: int = Field(description="Unix 毫秒时间戳")
    elapsed_ms: int | None = Field(
        description="耗时毫秒。0.3 起自动短评从本机采到稳定对白的首帧或记录写入计至短评通过校验，不含绘制。协助单独计时。"
    )
