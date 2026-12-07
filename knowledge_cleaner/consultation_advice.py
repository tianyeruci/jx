"""Short consultation advice pass: resolve references to the original, never rewrite them."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .consultation_rag import (
    _ACTION_CUE,
    _NO_ACTION,
    _source_has_explicit_advice,
    consultation_source_spans,
)

ADVICE_OUTPUT_CAP = 700


class AdviceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["present", "absent", "uncertain"]
    ids: list[str] = Field(max_length=48)

    @model_validator(mode="after")
    def valid_state(self) -> "AdviceSelection":
        if (self.status == "present") != bool(self.ids):
            raise ValueError("建议状态与编号列表不一致")
        if len(set(self.ids)) != len(self.ids):
            raise ValueError("建议编号重复")
        return self


@dataclass(frozen=True)
class AdviceReview:
    status: Literal["ready", "no_advice", "repair"]
    quotes: tuple[tuple[str, str], ...] = ()
    issues: tuple[str, ...] = ()


def advice_messages(blocks: Mapping[str, str], *, repair: bool = False) -> list[dict[str, str]]:
    system = (
        '只选咨询顾问的具体做法、行动或确认的后续决定。输出一个 JSON 对象：'
        '{"status":"present","ids":["b0001:1"]}。'
        '不得抄写原文、添加字段或发明编号。'
        '背景、理由、目标、曾经做过的事、纯标题不是建议。'
        '检查各个议题，保留有执行含义的建议，不重复选择同一做法；'
        '连在一起才完整的建议可选相邻两段。'
        '确实没有建议时 status 为 absent、ids 为空；分不清则用 uncertain、ids 为空。'
    )
    if repair:
        system += '这是一次局部补查，只修正所给段落存在的真实建议。'
    spans = {key: text for key, (_, text) in consultation_source_spans(blocks).items()}
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(spans, ensure_ascii=False)},
    ]


def verify_advice_selection(
    payload: Mapping[str, Any], blocks: Mapping[str, str], *, protected: tuple[str, ...] = (),
) -> AdviceReview:
    selection = AdviceSelection.model_validate(payload)
    spans = consultation_source_spans(blocks)
    if selection.status != "present":
        if selection.status == "uncertain" or _source_has_explicit_advice(blocks):
            return AdviceReview("repair", issues=("有明确建议线索但未提取，或无法确认",))
        return AdviceReview("no_advice")
    verified: list[tuple[str, str]] = []
    issues: list[str] = []
    for key in selection.ids:
        if key not in spans:
            issues.append(f"编号不存在：{key}")
            continue
        block, source = spans[key]
        if not _ACTION_CUE.search(source) or _NO_ACTION.search(source):
            issues.append(f"疑似不是建议：{key}")
            continue
        if any(value and value.casefold() in source.casefold() for value in protected):
            issues.append(f"含待脱敏信息：{key}")
            continue
        pair = (block, source)
        if pair not in verified:
            verified.append(pair)
    if issues:
        return AdviceReview("repair", tuple(verified), tuple(issues))
    return AdviceReview("ready", tuple(verified))


def make_review_fallback(
    blocks: Mapping[str, str], *, selected_blocks: tuple[str, ...], protected: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Keep authorized, already-redacted text for review, never for publication."""
    evidence = []
    for id_ in dict.fromkeys(selected_blocks):
        text = blocks.get(id_, "")
        if text and not any(x and x.casefold() in text.casefold() for x in protected):
            evidence.append({"block": id_, "text": text})
    return {"status": "review_required", "publishable": False, "source_excerpts": evidence}
