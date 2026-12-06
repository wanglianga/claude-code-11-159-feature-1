"""请求体 Pydantic 模型。"""
from __future__ import annotations

import re
from datetime import date

from pydantic import BaseModel, Field, field_validator

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_future_date(v: str) -> str:
    if not DATE_RE.match(v or ""):
        raise ValueError("日期格式必须为 YYYY-MM-DD")
    try:
        d = date.fromisoformat(v)
    except ValueError as exc:
        raise ValueError("非法日期") from exc
    if d < date.today():
        raise ValueError("交付日期不能早于今天")
    return v


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class SpecInput(BaseModel):
    paper: str = Field(min_length=1, max_length=64)
    size_label: str = Field(min_length=1, max_length=64)
    size_mm: str = Field(min_length=1, max_length=64)
    sides: str = Field(pattern="^(single|double)$")
    quantity: int = Field(ge=1, le=1_000_000)
    delivery_date: str
    notes: str = Field(default="", max_length=1000)

    @field_validator("delivery_date")
    @classmethod
    def _date(cls, v: str) -> str:
        return _validate_future_date(v)


class OrderCreateIn(SpecInput):
    title: str = Field(min_length=1, max_length=120)


class QuoteLineIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    amount_fen: int = Field(ge=0, le=10_000_000_000)


class QuoteCreateIn(BaseModel):
    lines: list[QuoteLineIn] = Field(min_length=1, max_length=20)
    note: str = Field(default="", max_length=500)
    valid_days: int = Field(default=7, ge=1, le=60)


class ChangeRequestIn(BaseModel):
    reason: str = Field(min_length=5, max_length=500)
    spec: SpecInput


class CancelRequestIn(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


class ReviewDecisionIn(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    note: str = Field(default="", max_length=1000)


class ClaimIn(BaseModel):
    station: str = Field(default="", max_length=64)


class CancelHandleIn(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    note: str = Field(default="", max_length=500)


class ChangeRejectIn(BaseModel):
    note: str = Field(default="", max_length=500)


# ---- 个性化信件 ----

class LetterSignTemplateIn(BaseModel):
    mapping: dict[str, str] = Field(min_length=1, max_length=40)
    letter_title: str = Field(default="", max_length=120)


class LetterReleaseIn(BaseModel):
    confirm_letter_nos: list[str] = Field(min_length=1, max_length=5000)
    manifest_sha256: str = Field(min_length=32, max_length=128)
    dispatch_mode: str = Field(default="per_letter", pattern="^(per_letter|batch)$")


class LetterUpdateIn(BaseModel):
    values: dict[str, str] = Field(min_length=1, max_length=12)
    reason: str = Field(min_length=2, max_length=300)


class LetterCancelIn(BaseModel):
    reason: str = Field(min_length=2, max_length=300)


class LetterPackingScanIn(BaseModel):
    scan_letter_no: str = Field(min_length=1, max_length=40)
    scan_address_label: str = Field(min_length=1, max_length=500)


class LetterPackingReviewIn(BaseModel):
    decision: str = Field(pattern="^(reverify|hold)$")
    note: str = Field(default="", max_length=300)


class LetterPrintIn(BaseModel):
    count: int = Field(default=1, ge=1, le=20)
    jam_at_position: int | None = Field(default=None, ge=1, le=20)


class LetterRecoverIn(BaseModel):
    action: str = Field(pattern="^(verify|reprint_unprinted|reprint_all)$")
    expected_printed_nos: list[str] = Field(default_factory=list, max_length=5000)
