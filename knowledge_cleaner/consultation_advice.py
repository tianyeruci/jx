"""Short consultation advice pass: resolve references to the original, never rewrite them."""
from __future__ import annotations

import json
import re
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


# A numbered span can end in the middle of a list in flattened OCR output.
# Inherit scope only from a contiguous, explicit advice lead-in and a list label.
_LIST_HANDOFF = re.compile(
    r"(?:目标|指标|示例|方案|做法|策略|机制|举例|例如|比如|如|包括|建议|建议为|可参考|细节|权益|产品)[：:]$"
)
_ADVICE_LEAD = re.compile(
    r"(?:建议(?:制定|明确|设定|设置|采取|执行|提供|使用|安排|增加|调整|实施|采用|把|将|全面|构建|优先|重点|为)?|"
    r"完善|补充|菜单栏建议|更新频次可参考|后端建议|牢记最重要的)"
)
_EXAMPLE_HANDOFF = re.compile(r"(?:如|例如|比如|举例|包括|建议|建议为|可参考|细节|权益|产品)[：:]$")
_HISTORY_LEAD = re.compile(r"^(?:目前|此前|过去|上周|上月|去年|截至|据统计|已经|实际|原先|现有产品)")


def _scoped_list_quote(
    key: str, spans: Mapping[str, tuple[str, str]],
) -> str | None:
    block, source = spans[key]
    part = int(key.rsplit(":", 1)[1])
    # Avoid inheriting advice scope onto a new statement or factual report.
    if part == 1 or _HISTORY_LEAD.search(source) or _NO_ACTION.search(source):
        return None
    # 1. Preserve intact lead-in chain for inline example / bare numeric target
    #    fragments (e.g. "建议...如：" + "今日下单..." or "年底达到200人").
    chain = [source]
    for earlier in range(part - 1, max(0, part - 4), -1):
        entry = spans.get(f"{block}:{earlier}")
        if not entry or not _LIST_HANDOFF.search(entry[1]):
            break
        prefix = entry[1]
        chain.insert(0, prefix)
        if _ADVICE_LEAD.search(prefix) and not _NO_ACTION.search(prefix):
            if re.search(r"(?:如|例如|比如|举例)[：:]$", prefix) or re.match(
                r"^(?:从\d|到\d|年底达到\d|净增\d|提升至?\d|达到\d)", source,
            ):
                return "".join(chain)
    # 2. Under v2 span numbering, list items under an explicit advice lead-in
    #    are already independent spans (b0001:2, b0001:3, ...). Inherit scope
    #    from the nearest advice lead-in without concatenating sibling items.
    for earlier in range(part - 1, max(0, part - 8), -1):
        entry = spans.get(f"{block}:{earlier}")
        if not entry:
            break
        prefix = entry[1]
        if _HISTORY_LEAD.search(prefix) or _NO_ACTION.search(prefix):
            return None
        if _LIST_HANDOFF.search(prefix) and _ADVICE_LEAD.search(prefix):
            return source
    return None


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
            scoped = _scoped_list_quote(key, spans)
            if scoped is None:
                issues.append(f"疑似不是建议：{key}")
                continue
            source = scoped
        if any(value and value.casefold() in source.casefold() for value in protected):
            issues.append(f"含待脱敏信息：{key}")
            continue
        pair = (block, source)
        if pair not in verified:
            verified.append(pair)
    if issues:
        return AdviceReview("repair", tuple(verified), tuple(issues))
    return AdviceReview("ready", tuple(verified))


# Find clear directives missed even when the model returns otherwise valid IDs.
# These are review triggers, not automatically published advice.
_CLEAR_DIRECTIVE = re.compile(
    r"务必|顾问(?:明确)?建议|建议(?:逐步|优先|首先|明确|制定|增加|减少|调整|保留|设置|暂停|暂缓)"
)
_REPORTED_DIRECTIVE = re.compile(r"^(?:上次|此前|去年|历史上|之前|客户自述|客户回忆|与会者回忆)")


def missed_directive_spans(
    blocks: Mapping[str, str], quotes: tuple[tuple[str, str], ...],
) -> tuple[str, ...]:
    covered: dict[str, list[str]] = {}
    for block, evidence in quotes:
        covered.setdefault(block, []).append(evidence)
    missed: list[str] = []
    for span_id, (block, sentence) in consultation_source_spans(blocks).items():
        if _REPORTED_DIRECTIVE.search(sentence) or _NO_ACTION.search(sentence):
            continue
        if any(
            not any(sentence[m.start():] in quote for quote in covered.get(block, []))
            for m in _CLEAR_DIRECTIVE.finditer(sentence)
        ):
            missed.append(span_id)
    return tuple(missed)



def missed_directive_blocks(
    blocks: Mapping[str, str], quotes: tuple[tuple[str, str], ...],
) -> tuple[str, ...]:
    spans = consultation_source_spans(blocks)
    return tuple(dict.fromkeys(spans[key][0] for key in missed_directive_spans(blocks, quotes)))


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
