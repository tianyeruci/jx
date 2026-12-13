"""Evidence-bound consultation case extraction for the business-advisor RAG.

The standalone sample cleaner and the production ``personal_business_consultation``
strategy share the same semantic contract here.  This module deliberately does
not perform provider calls or Dify writes; callers supply the already anonymised
source blocks and decide how to publish/fallback.
"""

from __future__ import annotations

import re
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator

SCHEMA_VERSION = "consultation-rag-v1"

PROBLEM_CATEGORIES = (
    "流量与引流",
    "私域与转化",
    "产品设计与产品梯度",
    "定位与方向",
    "定价与销售",
    "交付与用户筛选",
    "内容与表达",
    "社群与留存",
    "执行与增长节奏",
    "其他商业问题",
)
CASE_STAGES = (
    "从0到1探索",
    "已有基础未闭环",
    "初步验证待优化",
    "已验证待放大",
    "放大后的交付或效率优化",
    "不明确",
)


class ConsultationRagEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal["background", "problem", "advice"]
    quote: str = Field(min_length=4, max_length=1200)
    # Qwen may carry the historical v2 evidence binding into the v1 shape.
    # Accept it as an optional strengthening signal, but never require it for
    # v1 and never trust unknown block IDs.
    source_block_ids: list[str] = Field(default_factory=list, max_length=50)


class ConsultationRagCase(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    primary_problem: str = Field(min_length=10, max_length=500)
    problem_category: str = Field(pattern="|".join(re.escape(v) for v in PROBLEM_CATEGORIES))
    case_stage: str = Field(pattern="|".join(re.escape(v) for v in CASE_STAGES))
    relevant_background: list[str] = Field(default_factory=list, max_length=10)
    problem_signals: list[str] = Field(default_factory=list, max_length=10)
    retrieval_queries: list[str] = Field(min_length=3, max_length=6)
    reference_advice: list[str] = Field(default_factory=list, max_length=24)
    evidence: list[ConsultationRagEvidence] = Field(min_length=1, max_length=40)


class ConsultationRagResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    schema_version: str = SCHEMA_VERSION
    cases: list[ConsultationRagCase] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def check_schema_version(self) -> "ConsultationRagResponse":
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"咨询案例schema_version必须为{SCHEMA_VERSION}")
        return self


_NON_FACTUAL_RE = re.compile(
    r"(?:建议|应该|可以|必须|不要|计划|准备|打算|拟|预计|未来)"
)
_NON_FACTUAL_PROBLEM_RE = re.compile(
    r"(?:建议|应该|可以|必须|不要|计划|准备|打算|希望|想要|拟|预计|未来)"
)


def _normalized(text: str) -> str:
    text = re.sub(r"(?m)^\s*[-+*>]\s+", "", text or "")
    text = re.sub(r"[`*_#]", "", text)
    return re.sub(r"\s+", "", text)


def evidence_quote_matches(quote: str, source: str) -> bool:
    source_norm = _normalized(source)
    quote_norm = _normalized(quote)
    if not quote_norm:
        return False
    if quote_norm in source_norm:
        return True
    parts = [part for part in re.split(r"(?:\.{3,}|…+)", quote_norm) if part]
    if len(parts) < 2 or any(len(part) < 4 for part in parts):
        return False
    position = 0
    for part in parts:
        position = source_norm.find(part, position)
        if position < 0:
            return False
        position += len(part)
    return True


def _is_factual(value: str, *, problem_signal: bool = False) -> bool:
    expression = _NON_FACTUAL_PROBLEM_RE if problem_signal else _NON_FACTUAL_RE
    return bool(value.strip() and not expression.search(value.strip()))


def _contains_chinese(value: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", value))


# Only unambiguous suggestion cues trigger the empty-output guard. This is
# not an advice detector for all styles; it never grants evidence by itself.
_EXPLICIT_ADVICE = re.compile(
    r"(?:^|[。；：\n])\s*(?:顾问建议|咨询师建议|导师建议)(?!\s*[为：:]?\s*(?:暂无|无|未|不明确))(?=[^\n。；]*[\u4e00-\u9fff])"
    r"|强调[“「][^”」]{2,24}[”」]的?重要性[，,]\s*建议"
)


_OMITTED_NEGATION = re.compile(r"(?:不|不应|不宜|不得|无需|无须|未|否认|反对|不要|避免)$")


_ACTION_CUE = re.compile(
    r"建议|应[当优该着]|应沉淀|应取消|应增加|应通过|必须|需要|可以|不宜|避免|"
    r"每天|每周|后续|优先|先|设置|添加|明确|完善|调整|取消|代替|转成|优化|"
    r"扩大|增加|减少|准备|选取|建立|保留|验证|不要|不得|安排|坚持|限制|集中|聚焦|分开"
)
_NO_ACTION = re.compile(r"(?:未|没有)(?:给出|讨论|记录|形成|提出)(?:任何)?(?:建议|后续|行动)")
_JUDGMENT_ANSWER_CUE = re.compile(
    r"(?:核心短板在于|缺少闭环|不再是.{0,8}小白|需要强化|是时候用|着重突破|"
    r"具备.{0,12}潜质|价值出口|价值传递|短板在于|问题在于|关键在于|原因在于)"
)
_HEADING_SPAN_RE = re.compile(
    r"^(?:#{1,6}\s*|[一二三四五六七八九十]+[、.．]|第[一二三四五六七八九十0-9]+[章节部分])"
)
_SHORT_LEAD_RE = re.compile(
    r"^(?:[\u4e00-\u9fff]{1,8}(?:指出|强调|建议|总结|说明)|现有产品|牢记最重要的\d+件事|"
    r"补充机制与运营细节|完善社群权益|完善社群权益，包括|公众号菜单栏建议|朋友圈展示节奏建议为|"
    r"每周更新频次可参考|后端建议产品|建议|问题)[：:,，]?$"
)
_PURE_ENCOURAGEMENT_RE = re.compile(
    r"(?:别再犹豫|现在就是最好的时机|加油|相信(?:你|自己)|一定可以|你可以的|完全可以打造出属于自己)"
)
_BACKGROUND_FACT_RE = re.compile(
    r"^(?:[\u4e00-\u9fff]{1,6}已拥有|客户(?:已有|目前|正在)|现有产品|目前经营|历史原创|曾经)"
)
_INVENTORY_LEAD_RE = re.compile(r"^(?:现有|目前|当前|已有)(?:产品|服务|业务|课程|项目)[：:]?$")
_QUERY_NUM_RE = re.compile(r"\d+(?:\.\d+)?%?")
_QUERY_PROPER_NOUN_RE = re.compile(
    r"(?:小红书|抖音|快手|B站|知乎|微博|视频号|淘宝|拼多多|亚马逊|TikTok|"
    r"\b(?:SOP|KPI|OKR|ROI|CRM|SaaS|ERP)\b)",
    re.I,
)


_NUMBERED_SECTION = re.compile(
    r"(?:^|\n)\s*[一二三四五六七八九十0-9]+[、.．]\s*([^\n。]{2,48})"
)
_ADVICE_SECTION_TITLE = re.compile(r"(?:建议|行动清单|解决思路|处理思路)\s*$")


# Explicit question/answer labels are source evidence, not a definition of all
# answers. Keep unlabelled text on the existing conservative path.
_DIRECT_ANSWER = re.compile(
    r"(?:^|[。；\n])[ \t]*(?:顾问|咨询师|导师)(?:回答|答复|回应|解答)\s*[:：]"
    r"(?!\s*(?:暂无|无[。！\n]|未回答|不明确))[^\n。；]*[\u4e00-\u9fff]"
)
_QUESTION_LABEL = re.compile(
    r"(?m)^[ \t]*(?:[-*#]+[ \t]*)?(?:问题(?:[一二三四五六七八九十0-9]+)?|问)[：:]"
    r"(?P<question>[^\n。！？]+)"
)


def _explicit_question_sections(source_blocks: Mapping[str, str]) -> list[tuple[str, str, int, int]]:
    """Return question text and exact raw offsets, including sections sharing a block."""
    source = "\n".join(str(block) for block in source_blocks.values())
    labels = list(_QUESTION_LABEL.finditer(source))
    if not labels:
        labels = list(re.finditer(r"(?m)^[ \t]*(?P<question>[^\n。！？?]{6,160})[？?][ \t]*$", source))
    sections = []
    for i, label in enumerate(labels):
        end = labels[i + 1].start() if i + 1 < len(labels) else len(source)
        # A separately numbered closing belongs to the meeting as a whole.
        # Its statements can refer back to any earlier question.
        if i == len(labels) - 1:
            closing = re.compile(
                r"(?m)^[ \t#]*(?:[一二三四五六七八九十]+|\d{1,2})[、.．]\s*"
                r"(?:总结|结语|结束语|小结|(?:.{0,8})寄语|行动清单|会后行动)[^。！？?\n]{0,30}$"
            ).search(source,label.end(),end)
            if closing:
                end = closing.start()
        sections.append((label.group("question"),source,label.end(),end))
    return sections


def _check_explicit_answer_owner(case: ConsultationRagCase, sections: list[tuple[str, str, int, int]]) -> None:
    if len(sections) < 2:
        return
    problem_quotes = [_normalized(e.quote) for e in case.evidence if e.kind == "problem"]
    owners = {
        i for i, (question, _, _, _) in enumerate(sections)
        if any(q.strip("？?。！!") in _normalized(question) and len(q.strip("？?。！!")) >= 6
               for q in problem_quotes)
    }
    if not owners:
        return
    for evidence in case.evidence:
        if evidence.kind != "advice":
            continue
        matches = {
            i for i, (_, source, start, end) in enumerate(sections)
            if _advice_quote_matches(evidence.quote, source[start:end])
        }
        if matches and matches.isdisjoint(owners):
            raise ValueError("建议原文属于另一个明确标注的问题")


def _source_has_explicit_advice(source_blocks: Mapping[str, str]) -> bool:
    """An advice heading is only a cue if the following text contains a proposed action."""
    if any(_EXPLICIT_ADVICE.search(str(block)) or _DIRECT_ANSWER.search(str(block))
           for block in source_blocks.values()):
        return True
    joined = "\n".join(str(block) for block in source_blocks.values())
    headings = list(_NUMBERED_SECTION.finditer(joined))
    for index, head in enumerate(headings):
        if not _ADVICE_SECTION_TITLE.search(head.group(1)):
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(joined)
        body = joined[head.end():min(end, head.end() + 600)].strip()
        if len(body) >= 12 and not _NO_ACTION.search(body[:70]) and _ACTION_CUE.search(body):
            return True
    return False


_LIST_ITEM_PREFIX = re.compile(r"^\s*(?:[-*+•·▪●])\s+")
_LINE_BREAK_START = re.compile(
    r"^\s*(?:[-*+•·▪●]\s+|#{1,6}\s+|\d+[.、）)]\s*|[一二三四五六七八九十]+[、.．])"
)
_LINE_BREAK_END = re.compile(r"[。！？；：:]$")


def _split_line_to_spans(
    block_id: str,
    text: str,
    *,
    start_part: int,
) -> tuple[list[tuple[str, str]], int]:
    """Split a single whitespace-collapsed line into numbered spans."""
    part = start_part
    line_start, line_part = 0, 0
    out: list[tuple[str, str]] = []
    for boundary in re.finditer(r"[。！？；：]", text):
        end = boundary.end()
        sentence = text[line_start:end]
        if len(sentence) < 12:
            continue
        if sentence.endswith("：") and (
            len(sentence) < 20 or _OMITTED_NEGATION.search(sentence[:-1])
            or re.search(r"不(?:建议|应|宜)|不要|不得", sentence)
        ):
            continue
        part += 1
        line_part += 1
        out.append((f"{block_id}:{part}", sentence))
        line_start = end
    tail = text[line_start:]
    if tail and len(tail) < 6 and line_part:
        prev_key, prev_text = out[-1]
        out[-1] = (prev_key, prev_text + tail)
    elif tail:
        part += 1
        out.append((f"{block_id}:{part}", tail))
    return out, part


def consultation_source_spans(
    source_blocks: Mapping[str, str],
    *,
    version: int = 2,
) -> dict[str, tuple[str, str]]:
    """Deterministically number verbatim sentences inside source blocks.

    ``version=2`` (default for new contract runs) splits by blank lines,
    headings, and Markdown/numbered list items first while still joining
    layout-only mid-sentence wraps, then splits long lines by sentence
    punctuation.  ``version=1`` preserves the legacy flattened-block numbering
    for historical replay compatibility.
    """
    if version not in (1, 2):
        raise ValueError(f"不支持的 consultation_source_spans 版本: {version}")
    spans: dict[str, tuple[str, str]] = {}
    for block_id, value in source_blocks.items():
        if version == 1:
            source = re.sub(r"\s+", "", str(value))
            items, _ = _split_line_to_spans(block_id, source, start_part=0)
            for key, sentence in items:
                spans[key] = (block_id, sentence)
            continue
        logical_lines: list[str] = []
        for raw_line in re.split(r"\r?\n", str(value)):
            trimmed = raw_line.strip()
            if not trimmed:
                logical_lines.append("")
                continue
            starts_new = bool(_LINE_BREAK_START.match(trimmed))
            cleaned = _LIST_ITEM_PREFIX.sub("", trimmed)
            collapsed = re.sub(r"\s+", "", cleaned)
            if not collapsed:
                continue
            if (
                logical_lines
                and logical_lines[-1]
                and not starts_new
                and not _LINE_BREAK_END.search(logical_lines[-1])
            ):
                logical_lines[-1] += collapsed
            else:
                logical_lines.append(collapsed)
        part = 0
        for line in logical_lines:
            if not line:
                continue
            items, part = _split_line_to_spans(block_id, line, start_part=part)
            for key, sentence in items:
                spans[key] = (block_id, sentence)
    return spans


def _materialize_evidence_refs(
    payload: Mapping[str, Any],
    source_blocks: Mapping[str, str],
    *,
    span_version: int = 2,
) -> dict[str, Any]:
    """Use source text, never let the model pair a quote with a made-up summary."""
    normalized = dict(payload)
    raw = normalized.get("cases")
    if not isinstance(raw, list):
        return normalized
    spans = consultation_source_spans(source_blocks, version=span_version)
    cases: list[Any] = []
    advice_span_owner: dict[str, int] = {}
    for index, original in enumerate(raw, start=1):
        if not isinstance(original, dict) or "evidence_refs" not in original:
            cases.append(original)
            continue
        case = dict(original)
        refs = case.pop("evidence_refs")
        if not isinstance(refs, list) or len(refs) > 40 or case.get("evidence"):
            raise ValueError(f"咨询案例{index}原文编号结构无效")
        evidence = []
        seen: set[tuple[str, str]] = set()
        for ref in refs:
            if not isinstance(ref, dict) or set(ref) != {"kind", "span_id"}:
                raise ValueError(f"咨询案例{index}原文编号结构无效")
            kind, span_id = ref["kind"], ref["span_id"]
            if not isinstance(kind, str) or kind not in ("background", "problem", "advice"):
                raise ValueError(f"咨询案例{index}原文编号类型无效")
            if not isinstance(span_id, str) or span_id not in spans:
                raise ValueError(f"咨询案例{index}原文编号不存在")
            if (kind, span_id) in seen:
                continue
            seen.add((kind, span_id))
            if kind == "advice":
                prev_owner = advice_span_owner.get(span_id)
                if prev_owner is not None and prev_owner != index:
                    raise ValueError("同一回答被归给多个案例，归属不明确")
                advice_span_owner[span_id] = index
            block, quote = spans[span_id]
            if kind == "advice" and (
                (not _ACTION_CUE.search(quote) and not _DIRECT_ANSWER.search(quote) and not _JUDGMENT_ANSWER_CUE.search(quote))
                or _NO_ACTION.search(quote)
            ):
                from .consultation_advice import _scoped_list_quote

                scoped = _scoped_list_quote(span_id, spans)
                if scoped is None:
                    raise ValueError(f"咨询案例{index}建议编号疑似背景或没有实际建议")
                quote = scoped
            evidence.append({"kind": kind, "quote": quote, "source_block_ids": [block]})
        case["evidence"] = evidence
        cases.append(case)
    normalized["cases"] = cases
    return normalized


def _advice_quote_matches(quote: str, source: str) -> bool:
    """Require a contiguous extract, including an immediately preceding negation."""
    quote_norm, source_norm = _normalized(quote), _normalized(source)
    return bool(quote_norm) and any(
        not _OMITTED_NEGATION.search(source_norm[max(0, occurrence.start() - 4):occurrence.start()])
        for occurrence in re.finditer(re.escape(quote_norm), source_norm)
    )


def _normalize_model_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Clean fact fields; never drop advice merely because evidence is missing."""
    normalized = dict(payload)
    raw_cases = normalized.get("cases")
    if not isinstance(raw_cases, list):
        return normalized
    cases: list[Any] = []
    for raw_case in raw_cases:
        if not isinstance(raw_case, dict):
            cases.append(raw_case)
            continue
        case = dict(raw_case)
        background = case.get("relevant_background")
        if isinstance(background, list):
            case["relevant_background"] = [
                value
                for value in background
                if not isinstance(value, str) or _is_factual(value)
            ]
        signals = case.get("problem_signals")
        if isinstance(signals, list):
            case["problem_signals"] = [
                value
                for value in signals
                if not isinstance(value, str)
                or _is_factual(value, problem_signal=True)
            ]
        cases.append(case)
    normalized["cases"] = cases
    return normalized


_PUBLIC_SOURCE_LOCATOR = re.compile(r"(?<![A-Za-z0-9])b[0-9]{4}:[0-9]+(?![A-Za-z0-9])", re.I)


def _public_consultation_facts(
    values: list[str],
    evidence: list[ConsultationRagEvidence],
    spans: Mapping[str, tuple[str, str]],
    *,
    problem_signal: bool,
) -> list[str]:
    """Resolve only a locator verified for this case and field, never emit bare IDs."""
    kind = "problem" if problem_signal else "background"
    facts: list[str] = []
    for value in values:
        row = value.strip()
        loc = _PUBLIC_SOURCE_LOCATOR.fullmatch(row.strip("`[]()（） "))
        if not loc:
            if not _PUBLIC_SOURCE_LOCATOR.search(row):
                facts.append(row)
            continue
        matched = spans.get(loc.group().lower())
        if matched is None:
            continue
        block, original = matched
        source_norm = _normalized(original)
        for proof in evidence:
            if proof.kind != kind or block not in proof.source_block_ids:
                continue
            text = proof.quote.strip()
            key = _normalized(text)
            if key and key in source_norm and not _PUBLIC_SOURCE_LOCATOR.search(text) and _is_factual(text, problem_signal=problem_signal):
                facts.append(text)
                break
    return list(dict.fromkeys(facts))


def _assert_single_owner(cases: list[ConsultationRagCase]) -> None:
    """Reject any advice quote claimed by more than one case."""
    seen: list[tuple[int, str, str]] = []
    for case_index, case in enumerate(cases, start=1):
        for item in case.evidence:
            if item.kind != "advice":
                continue
            norm = _normalized(item.quote)
            if not norm:
                continue
            blocks = item.source_block_ids or [""]
            for block_id in blocks:
                for prev_case, prev_block, prev_norm in seen:
                    if prev_case == case_index:
                        continue
                    if block_id and prev_block and block_id == prev_block:
                        if norm == prev_norm or (
                            min(len(norm), len(prev_norm)) >= 8
                            and (norm in prev_norm or prev_norm in norm)
                        ):
                            raise ValueError("同一回答被归给多个案例，归属不明确")
                    elif norm == prev_norm:
                        raise ValueError("同一回答被归给多个案例，归属不明确")
                seen.append((case_index, block_id, norm))


def _filter_retrieval_queries(
    queries: list[str],
    source_text: str,
    *,
    primary_problem: str,
    problem_category: str,
) -> list[str]:
    """Drop retrieval queries that introduce numbers or proper nouns absent from source."""
    source_norm = _normalized(source_text)
    source_fold = source_text.casefold()
    kept: list[str] = []
    for raw in queries:
        query = raw.strip()
        if not query or _PUBLIC_SOURCE_LOCATOR.search(query):
            continue
        nums = _QUERY_NUM_RE.findall(query)
        if any(num not in source_norm for num in nums):
            continue
        nouns = _QUERY_PROPER_NOUN_RE.findall(query)
        if any(noun.casefold() not in source_fold for noun in nouns):
            continue
        if query not in kept:
            kept.append(query)
    if len(kept) < 3:
        clean_problem = primary_problem.strip().rstrip("？?。！!")
        fallbacks = [
            f"{clean_problem}怎么办",
            f"{problem_category}方面遇到类似情况如何处理",
            f"{clean_problem}有哪些实操思路",
        ]
        for fb in fallbacks:
            if len(kept) >= 3:
                break
            if fb not in kept:
                kept.append(fb)
    return kept[:6]


def _ground_fields(
    case: dict[str, Any],
    *,
    field_support: Mapping[str, Any] | None,
    spans: Mapping[str, tuple[str, str]],
    advice_span_ids: set[str],
    used_primary_problems: list[str] | None = None,
) -> None:
    """Enforce source-span grounding for primary_problem, background, and problem_signals.

    Fail-safe: if field_support is missing or malformed, drop background and
    problem_signals and fall back primary_problem to the case's verified
    problem quote without blocking publication.
    """
    problem_quotes = [
        str(item.get("quote") or "").strip()
        for item in case.get("evidence") or []
        if isinstance(item, dict) and item.get("kind") == "problem" and str(item.get("quote") or "").strip()
    ]
    fallback_problem = next((q for q in problem_quotes if len(q) >= 10), "")
    if not fallback_problem and problem_quotes:
        joined = "；".join(problem_quotes)
        fallback_problem = joined if len(joined) >= 10 else f"{joined}（待进一步明确问题）"

    def _safe_set_primary_problem(candidate: str) -> None:
        if not candidate:
            return
        trimmed = candidate[:500]
        if used_primary_problems is not None:
            cand_set = set(trimmed)
            if any(
                cand_set and set(prev) and len(cand_set & set(prev)) / max(1, len(cand_set | set(prev))) >= 0.80
                for prev in used_primary_problems
            ):
                return
        case["primary_problem"] = trimmed

    if not isinstance(field_support, Mapping):
        case["relevant_background"] = []
        case["problem_signals"] = []
        _safe_set_primary_problem(fallback_problem)
        if used_primary_problems is not None:
            used_primary_problems.append(str(case.get("primary_problem") or ""))
        return

    def _valid_support_ids(raw_ids: Any, *, factual_only: bool, problem_signal: bool = False) -> list[str]:
        if not isinstance(raw_ids, list):
            return []
        valid: list[str] = []
        for sid in raw_ids:
            if not isinstance(sid, str) or sid not in spans:
                continue
            text = spans[sid][1]
            if factual_only and sid in advice_span_ids and not _is_factual(text, problem_signal=problem_signal):
                continue
            valid.append(sid)
        return valid

    # 1. primary_problem
    pp_ids = _valid_support_ids(field_support.get("primary_problem_span_ids"), factual_only=False)
    if not pp_ids:
        _safe_set_primary_problem(fallback_problem)
    if used_primary_problems is not None:
        used_primary_problems.append(str(case.get("primary_problem") or ""))

    # 2. relevant_background
    bg_items = list(case.get("relevant_background") or [])
    bg_support = field_support.get("background_support")
    if isinstance(bg_support, list) and len(bg_support) == len(bg_items):
        case["relevant_background"] = [
            item
            for item, sup in zip(bg_items, bg_support)
            if _valid_support_ids(sup, factual_only=True, problem_signal=False)
        ]
    else:
        case["relevant_background"] = []

    # 3. problem_signals
    sig_items = list(case.get("problem_signals") or [])
    sig_support = field_support.get("problem_signal_support")
    if isinstance(sig_support, list) and len(sig_support) == len(sig_items):
        case["problem_signals"] = [
            item
            for item, sup in zip(sig_items, sig_support)
            if _valid_support_ids(sup, factual_only=True, problem_signal=True)
        ]
    else:
        case["problem_signals"] = []


def _remaining_text(text: str, quotes: list[str]) -> list[tuple[int, int, str]]:
    """Map unique normalized subquotes to intervals, without hiding repeated phrases."""
    mask = bytearray(len(text))
    for q in quotes:
        if len(q) < 4:
            continue
        if text in q:
            return []
        start = text.find(q)
        if start >= 0 and text.find(q, start+1) < 0:
            mask[start:start+len(q)] = b"1" * len(q)
    return [(m.start(), m.end(), text[m.start():m.end()])
            for m in re.finditer(b"\x00+",bytes(mask))
            if len(re.sub(r"[^\w]", "", text[m.start():m.end()]))>=4]


def uncovered_answer_spans(
    source_blocks: Mapping[str, str],
    response: ConsultationRagResponse | Mapping[str, Any],
    *,
    span_version: int = 2,
) -> list[str]:
    """Return answer-like source span IDs not yet covered by any case's advice."""
    from .consultation_advice import _scoped_list_quote

    spans = consultation_source_spans(source_blocks, version=span_version)
    cases = response.cases if isinstance(response, ConsultationRagResponse) else (response.get("cases") or [])
    advice_by_block: dict[str, list[str]] = {}
    non_advice_by_block: dict[str, list[str]] = {}
    for case in cases:
        evidences = case.evidence if isinstance(case, ConsultationRagCase) else (case.get("evidence") or [])
        for ev in evidences:
            kind = ev.kind if isinstance(ev, ConsultationRagEvidence) else ev.get("kind")
            quote = ev.quote if isinstance(ev, ConsultationRagEvidence) else str(ev.get("quote") or "")
            blocks = ev.source_block_ids if isinstance(ev, ConsultationRagEvidence) else (ev.get("source_block_ids") or [])
            norm = _normalized(quote)
            if not norm:
                continue
            target = advice_by_block if kind == "advice" else non_advice_by_block
            for bid in blocks or [""]:
                target.setdefault(bid, []).append(norm)

    uncovered: list[str] = []
    for span_id, (block_id, text) in spans.items():
        if len(text) < 4:
            continue
        if _HEADING_SPAN_RE.search(text) or _SHORT_LEAD_RE.fullmatch(text):
            continue
        if _standalone_goal(text) or _NO_ACTION.search(text):
            continue
        if _PURE_ENCOURAGEMENT_RE.search(text) and not (
            _JUDGMENT_ANSWER_CUE.search(text)
            or _EXPLICIT_ADVICE.search(text)
            or _DIRECT_ANSWER.search(text)
        ):
            continue
        norm_text = _normalized(text)
        covered_advice = advice_by_block.get(block_id, []) + advice_by_block.get("", [])
        gaps = _remaining_text(norm_text, covered_advice)
        if not gaps:
            continue
        covered_other = non_advice_by_block.get(block_id, []) + non_advice_by_block.get("", [])
        other_only = any(norm_text == q or (len(norm_text)>=6 and norm_text in q) for q in covered_other)
        if other_only and (text.endswith(("？","?")) or re.match(r"^(?:问[题一二三四五六七八九十0-9]*[：:]|如何|怎么|怎样)",text)):
            continue
        if other_only and not (re.search(r"建议|应当|应该|需要|可以|必须|务必|不宜|不得|不要",text)
                               or _JUDGMENT_ANSWER_CUE.search(text) or _DIRECT_ANSWER.search(text)
                               or _scoped_list_quote(span_id,spans) is not None):
            continue
        is_answer_like = bool(
            _ACTION_CUE.search(text)
            or _DIRECT_ANSWER.search(text)
            or _JUDGMENT_ANSWER_CUE.search(text)
            or _scoped_list_quote(span_id, spans) is not None
        )
        if not is_answer_like and not (len(gaps)>1 or gaps[0][2]!=norm_text):
            continue
        if _BACKGROUND_FACT_RE.search(text) and not (
            _ACTION_CUE.search(text) or _JUDGMENT_ANSWER_CUE.search(text) or _DIRECT_ANSWER.search(text)
        ):
            continue
        uncovered.append(span_id)
    return uncovered


def validate_consultation_rag_response(
    payload: Mapping[str, Any],
    *,
    source_blocks: Mapping[str, str],
    sensitive_tokens: tuple[str, ...] = (),
    _allow_missing_answers: bool = False,
    span_version: int = 2,
) -> ConsultationRagResponse:
    """Validate structure, evidence coverage and semantic safety.

    Validation is intentionally all-or-none: one unsupported case invalidates
    the whole model result, allowing the caller to use the deterministic source
    fallback rather than publishing a partial meeting.
    """

    response = ConsultationRagResponse.model_validate(
        _normalize_model_payload(_materialize_evidence_refs(payload, source_blocks, span_version=span_version))
    )
    source = "\n\n".join(str(value) for value in source_blocks.values())
    question_sections = _explicit_question_sections(source_blocks)
    public_spans = consultation_source_spans(source_blocks, version=span_version)
    for index, case in enumerate(response.cases, start=1):
        if not all(_contains_chinese(query) for query in case.retrieval_queries):
            raise ValueError(f"咨询案例{index}的retrieval_queries必须为中文自然问法")
        for value in case.relevant_background:
            if not _is_factual(value):
                raise ValueError(f"咨询案例{index}的背景/问题表现包含建议或未来动作")
        for value in case.problem_signals:
            if not _is_factual(value, problem_signal=True):
                raise ValueError(f"咨询案例{index}的背景/问题表现包含建议或未来动作")
        evidence_by_kind = {item.kind for item in case.evidence}
        if "problem" not in evidence_by_kind or (case.relevant_background and "background" not in evidence_by_kind):
            raise ValueError(f"咨询案例{index}缺少background或problem证据")
        for evidence in case.evidence:
            cited_ids = set(evidence.source_block_ids)
            if evidence.kind == "advice":
                if not cited_ids:
                    # Old responses can omit IDs. Recover only a unique exact
                    # source, or use the existing bounded repair path.
                    matches = [
                        key for key, block in source_blocks.items()
                        if _advice_quote_matches(evidence.quote, str(block))
                    ]
                    if len(matches) != 1:
                        raise ValueError(f"咨询案例{index}建议出处缺失或不唯一")
                    evidence.source_block_ids = matches
                    cited_ids = set(matches)
                if not any(
                    key in source_blocks
                    and _advice_quote_matches(evidence.quote, str(source_blocks[key]))
                    for key in cited_ids
                ):
                    raise ValueError(f"咨询案例{index}建议出处与原文不符")
            if cited_ids and not cited_ids <= set(source_blocks):
                raise ValueError(f"咨询案例{index}存在未知来源块引用")
            quote_source = (
                "\n\n".join(str(block) for key, block in source_blocks.items() if key in cited_ids)
                if cited_ids
                else source
            )
            if not evidence_quote_matches(evidence.quote, quote_source):
                raise ValueError(f"咨询案例{index}存在无法回溯的证据引用")
        case.relevant_background = _public_consultation_facts(
            case.relevant_background, case.evidence, public_spans, problem_signal=False,
        )
        case.problem_signals = _public_consultation_facts(
            case.problem_signals, case.evidence, public_spans, problem_signal=True,
        )
        _check_explicit_answer_owner(case, question_sections)
        advice_quotes = list(dict.fromkeys(
            item.quote.strip() for item in case.evidence if item.kind == "advice"
        ))
        if any(_normalized(item) not in {_normalized(q) for q in advice_quotes}
               for item in case.reference_advice):
            raise ValueError(f"咨询案例{index}建议缺少对应的原文引用")
        if len(advice_quotes) > 24:
            raise ValueError(f"咨询案例{index}建议超过上限，请合并重复建议")
        # One authoritative field: the displayed advice is the verified quote,
        # never a separately generated paraphrase that can contradict it.
        case.reference_advice = advice_quotes
        case.retrieval_queries = _filter_retrieval_queries(
            case.retrieval_queries,
            source,
            primary_problem=case.primary_problem,
            problem_category=case.problem_category,
        )
        # The fixed protocol version is never user content or published.
        serialized = response.model_dump_json(exclude={'schema_version'})
        for token in sensitive_tokens:
            if token and token.casefold() in serialized.casefold():
                raise ValueError("咨询案例模型结果仍包含受保护身份")
    _assert_single_owner(response.cases)
    if (not _allow_missing_answers and not any(case.reference_advice for case in response.cases)
            and _source_has_explicit_advice(source_blocks)):
        raise ValueError("原文有明确建议线索，但清洗结果无建议引用")
    for left in range(len(response.cases)):
        for right in range(left + 1, len(response.cases)):
            first = set(response.cases[left].primary_problem)
            second = set(response.cases[right].primary_problem)
            if first and second and len(first & second) / max(1, len(first | second)) >= 0.80:
                raise ValueError("咨询案例之间问题高度重复，疑似过度拆分")
    return response


def consultation_answers_are_explicitly_bound(
    payload: Mapping[str, Any], source_blocks: Mapping[str, str],
) -> bool:
    """Only skip the extra model pass for unambiguous, fully accounted Q&A."""
    sections = _explicit_question_sections(source_blocks)
    if not sections:
        return False
    try:
        response = validate_consultation_rag_response(payload, source_blocks=source_blocks)
    except ValueError:
        return False
    if len(sections) != len(response.cases):
        return False
    seen: set[int] = set()
    for case in response.cases:
        owners = {
            i for i, (question, _, _, _) in enumerate(sections)
            if any(_normalized(proof.quote).strip("？?。！!") == _normalized(question)
                   for proof in case.evidence if proof.kind == "problem")
        }
        if len(owners) != 1 or seen.intersection(owners) or not case.reference_advice:
            return False
        i = owners.pop()
        seen.add(i)
        _, source, start, end = sections[i]
        body = source[start:end].lstrip("？?。！! \t\r\n").strip()
        # Exact single labelled answer only; if there are notes, headings,
        # follow-up sentences or gaps, ask the independent verifier instead.
        if len(case.reference_advice) != 1 or not _DIRECT_ANSWER.search(body):
            return False
        if _normalized(case.reference_advice[0]) != _normalized(body):
            return False
    return True


class ConsultationAnswerCheckError(ValueError):
    """The bounded independent check failed; leave a visible review exception."""


def _standalone_goal(quote: str) -> bool:
    return bool(re.fullmatch(
        r"(?:本期|年度|本年度|阶段|短期|长期)?(?:经营|营收|增长)?"
        r"目标(?:明确|设定)?(?:为|是|[:：])[^。！？；]+[。！？]?",
        quote,
    ))


def _asks_goal_value(question: str) -> bool:
    return bool(re.search(r"目标.{0,8}(?:什么|多少|哪一项|哪些)", question))


def _only_repeats_goal(question: str, quote: str) -> bool:
    return _standalone_goal(quote) and not _asks_goal_value(question)


def _inventory_fact_span_ids(
    source_blocks: Mapping[str, str],
    spans: Mapping[str, tuple[str, str]],
) -> set[str]:
    """Identify factual inventory spans immediately following an inventory lead-in (e.g. '现有产品：')."""
    entries = list(source_blocks.items())
    inventory_blocks: set[str] = set()
    for idx, (bid, val) in enumerate(entries):
        text = re.sub(r"\s+", "", str(val))
        if _INVENTORY_LEAD_RE.fullmatch(text):
            inventory_blocks.add(bid)
            if idx + 1 < len(entries):
                inventory_blocks.add(entries[idx + 1][0])
    out: set[str] = set()
    for sid, (bid, text) in spans.items():
        if bid not in inventory_blocks:
            continue
        if _INVENTORY_LEAD_RE.fullmatch(text):
            out.add(sid)
            continue
        if not (
            _ACTION_CUE.search(text)
            or _DIRECT_ANSWER.search(text)
            or _JUDGMENT_ANSWER_CUE.search(text)
        ):
            out.add(sid)
    return out


def consultation_answer_check_prompt(
    payload: Mapping[str, Any], source_blocks: Mapping[str, str],
) -> tuple[str, dict[str, Any]]:
    """The verifier gets source and questions, not the extractor's answers."""
    cases = payload.get("cases")
    if not isinstance(cases, list) or not 1 <= len(cases) <= 8:
        raise ValueError("咨询案例结构无效")
    raw_spans = consultation_source_spans(source_blocks)
    source_spans = {key: text for key, (_, text) in raw_spans.items()}
    goal_spans = {key: text for key, text in source_spans.items() if _standalone_goal(text)}
    inventory_ids = _inventory_fact_span_ids(source_blocks, raw_spans)
    answer_spans = {
        key: text for key, text in source_spans.items()
        if key not in goal_spans and key not in inventory_ids
    }
    questions = []
    for i, case in enumerate(cases, 1):
        problem = case.get("primary_problem") if isinstance(case, dict) else None
        if not isinstance(problem, str) or not 10 <= len(problem.strip()) <= 500:
            raise ValueError("咨询案例问题不合规")
        excluded_ids = sorted(inventory_ids | (set() if _asks_goal_value(problem) else set(goal_spans)))
        questions.append({
            "number": i,
            "question": problem,
            "relevant_background": list(case.get("relevant_background") or []),
            "problem_signals": list(case.get("problem_signals") or []),
            "not_answer_span_ids": excluded_ids,
            **({"goal_source_spans": goal_spans} if _asks_goal_value(problem) and goal_spans else {}),
        })
    system = (
        '你是咨询会议原文核验员，只输出 JSON：{"answers":[{"number":1,'
        ' "status":"answered","evidence":[{"span_id":"b0001:1","quote":"连续原文"}],'
        ' "field_support":{"primary_problem_span_ids":["b0002:1"],'
        ' "background_support":[["b0001:1"]],"problem_signal_support":[["b0002:1"]]}}]}。'
        '每个传入问题恰好一项。只找会议当中确实回应这个问题的原文，不知道就填 uncertain；'
        '只有确无对应回答才填 unanswered。解释、原因、判断、取舍可以不含行动（均算回答）；'
        '纯鼓劲/鼓励语（如“别再犹豫”“现在就是最好的时机”）、提问、愿望、背景、已经做过的事不算回答。'
        '逐个核实题意、前后文和对象，相同页码或段落不代表同一问题。answered 必须有对应的原文编号；'
        '每条 evidence 同时给 span_id 和 quote，quote 是这个编号里的最短完整原文回答，必须连续引用。'
        '同一问题下若有多个具体做法、细则、指标、菜单项、优惠策略或诊断判断，必须逐条全部收齐，不要只挑 1 条概括句就停止。'
        '不要单独返回编号列表或引文列表。'
        '去掉同一编号夹带的标题、现状及其他问题；保留否定、前提、频次及计量。'
        '同一段原文回答最多只能归给最直接回应的唯一一个问题，严禁将同一回答同时归给多个问题；'
        '只有同一编号内两处互不重叠的不同原话分别回答不同问题时，才可各自截取对应连续原话。'
        'field_support 用于核验字段原文支撑：primary_problem_span_ids 填支撑 question 概括的原文编号（无支撑填 []）；'
        'background_support 与 relevant_background 逐条对齐，problem_signal_support 与 problem_signals 逐条对齐，'
        '每条只填原文直接陈述该事实的编号，严禁把顾问建议句当作反推缺陷的支撑（如仅有“建议明确X”不能支撑“X不明确”），无原文支撑填 []。'
        '可选回答原文只在 source_spans 中；仅明确询问目标本身的问题可以使用该问题的 goal_source_spans。'
        'not_answer_span_ids 的原文已被排除，不能选择，也不要因为缺少该编号就判成没有答案。'
        '问如何实现时，在已给的原文中找实际办法或原因，不要复述目标。'
        '先检查目标句后面和同主题的其他原文，不能只看目标句就判没有答案。'
        'unanswered 或 uncertain 的 evidence 必须是空数组。严禁代答、改写原话或挪用其他回答。'
    )
    return system, {
        "questions": questions,
        "source_spans": answer_spans,
    }


def _without_answer_evidence(payload: Mapping[str, Any]) -> dict[str, Any]:
    cases = payload.get("cases")
    if not isinstance(cases, list) or any(not isinstance(case, dict) for case in cases):
        raise ValueError("Invalid consultation cases")
    clean = []
    for case in cases:
        row = dict(case)
        row["reference_advice"] = []
        if "evidence_refs" in row:
            refs = row["evidence_refs"]
            if not isinstance(refs, list):
                raise ConsultationAnswerCheckError("咨询案例原文编号结构无效")
            row["evidence_refs"] = [r for r in refs if not isinstance(r, dict) or r.get("kind") != "advice"]
        else:
            evidence = row.get("evidence")
            if not isinstance(evidence, list):
                raise ConsultationAnswerCheckError("咨询案例原文引用结构无效")
            row["evidence"] = [r for r in evidence if not isinstance(r, dict) or r.get("kind") != "advice"]
        citations = row.get("evidence_refs", row.get("evidence", []))
        if not any(isinstance(r, dict) and r.get("kind") == "background" for r in citations):
            # A source-backed problem and answer can stand without extra background.
            # Omit unsupported context; don't create a background citation to make a field pass.
            row["relevant_background"] = []
        clean.append(row)
    return {**payload, "cases": clean}


def validate_consultation_answer_check_input(
    payload: Mapping[str, Any], source_blocks: Mapping[str, str],
) -> None:
    """Keep structure and evidence repair ahead of any paid answer check."""
    validate_consultation_rag_response(
        _without_answer_evidence(payload), source_blocks=source_blocks,
        _allow_missing_answers=True,
    )


def complete_consultation_named_list_continuations(
    verified: ConsultationRagResponse,
    source_blocks: Mapping[str, str],
    *,
    sensitive_tokens: tuple[str, ...] = (),
) -> ConsultationRagResponse:
    """Carry an explicitly recommended named list across a source-block break."""
    entries = list(source_blocks.items())
    by_block = {key: i for i, (key, _) in enumerate(entries)}
    source_by_case = [
        {key for item in case.evidence if item.kind == "advice" for key in item.source_block_ids}
        for case in verified.cases
    ]
    continuations: list[tuple[int, str, str]] = []
    claimed: set[str] = set()
    for index, case in enumerate(verified.cases):
        for proof in case.evidence:
            if proof.kind != "advice" or len(proof.source_block_ids) != 1:
                continue
            lead = _normalized(proof.quote)
            match = re.search(r"(?<!不)建议[：:]([\u4e00-\u9fff]{2,12})(页|项|阶段|模块)$", lead)
            if not match or re.search(r"不(?:建议|推荐)|不要|无需", lead[-35:]):
                continue
            key = proof.source_block_ids[0]
            position = by_block.get(key, -1)
            if position < 0 or position + 2 >= len(entries):
                continue
            if not _normalized(entries[position][1]).endswith(lead):
                continue
            next_key, following = entries[position + 1]
            end = _normalized(entries[position + 2][1])
            if not re.match(r"^(?:[一二三四五六七八九十]+|[0-9]{1,2})[、.．]", end):
                continue
            text = re.sub(r"\s+", "", str(following))
            suffix = re.escape(match.group(2))
            item = rf"[\u4e00-\u9fff]{{2,12}}{suffix}[（(][^（）()。；]{{1,80}}[）)]"
            if not re.fullmatch(rf"{item}(?:[，、,；;]?{item}){{1,5}}[。]?", text):
                continue
            if next_key in claimed or any(next_key in ids for ids in source_by_case):
                continue
            claimed.add(next_key)
            continuations.append((index, next_key, text))
    if not continuations:
        return verified
    payload = verified.model_dump(mode="json")
    for index, key, text in continuations:
        payload["cases"][index]["evidence"].append({
            "kind": "advice", "quote": text, "source_block_ids": [key],
        })
    return validate_consultation_rag_response(
        payload, source_blocks=source_blocks, sensitive_tokens=sensitive_tokens,
    )


_EQUIV_QUOTE_PUNCT = frozenset('，,。！!？?；;：:、"\'“”‘’（）()【】[]「」『』《》*_`')
_QUOTE_BRACKET_PAIRS = {
    "“": "”",
    "‘": "’",
    "（": "）",
    "(": ")",
    "【": "】",
    "[": "]",
    "「": "」",
    "『": "』",
    "《": "》",
    '"': '"',
    "'": "'",
}
_CLOSING_TO_OPENING = {closer: opener for opener, closer in _QUOTE_BRACKET_PAIRS.items()}


def locate_verbatim_consultation_quote(quote: str, source: str) -> str | None:
    """Project a contiguous quote onto the exact verbatim slice of ``source``.

    Models emitting JSON routinely normalize curly quotes to ``"``, full-width
    brackets/punctuation to ASCII, or trailing ``；``/``，`` to ``。``.  Any
    ellipsis, word insertion, deletion or reordering still returns ``None``.
    """
    source_plain = re.sub(r"\s+", "", source or "")
    quote_plain = re.sub(r"\s+", "", quote or "")
    if not quote_plain or "..." in quote_plain or "…" in quote_plain:
        return None
    if len(quote_plain) >= 4 and quote_plain in source_plain:
        return quote_plain
    s_chars: list[str] = []
    s_idx: list[int] = []
    for idx, ch in enumerate(source_plain):
        if ch not in _EQUIV_QUOTE_PUNCT:
            s_chars.append(ch)
            s_idx.append(idx)
    q_core = "".join(ch for ch in quote_plain if ch not in _EQUIV_QUOTE_PUNCT)
    if len(q_core) < 4:
        return None
    pos = "".join(s_chars).find(q_core)
    if pos < 0:
        return None
    raw_start = s_idx[pos]
    raw_end = s_idx[pos + len(q_core) - 1] + 1
    while (
        raw_start > 0
        and raw_end < len(source_plain)
        and _QUOTE_BRACKET_PAIRS.get(source_plain[raw_start - 1]) == source_plain[raw_end]
    ):
        raw_start -= 1
        raw_end += 1
    open_stack: list[str] = []
    for ch in source_plain[raw_start:raw_end]:
        if ch in _QUOTE_BRACKET_PAIRS and _QUOTE_BRACKET_PAIRS[ch] != ch:
            open_stack.append(_QUOTE_BRACKET_PAIRS[ch])
        elif open_stack and ch == open_stack[-1]:
            open_stack.pop()
        elif ch in _CLOSING_TO_OPENING and ch not in ('"', "'"):
            open_stack.clear()
    while open_stack and raw_end < len(source_plain) and source_plain[raw_end] == open_stack[-1]:
        open_stack.pop()
        raw_end += 1
    if raw_end < len(source_plain) and source_plain[raw_end] in "。！？":
        raw_end += 1
    exact = source_plain[raw_start:raw_end]
    return exact if len(exact) >= 4 else None


def recover_contiguous_quote_envelope(quote: str, source: str) -> str | None:
    """Expand an in-order compressed quote to the full contiguous slice of ``source``.

    Used only after a targeted quote-correction pass confirms the span answers
    the question (non-null) yet still omits parentheticals or modifier words
    inside the span.  Fabricated text fails the >=80% ordered-character and
    contiguous-bigram thresholds and returns ``None``.
    """
    direct = locate_verbatim_consultation_quote(quote, source)
    if direct is not None:
        return direct
    source_plain = re.sub(r"\s+", "", source or "")
    quote_plain = re.sub(r"\s+", "", quote or "")
    s_chars: list[str] = []
    s_idx: list[int] = []
    for idx, ch in enumerate(source_plain):
        if ch not in _EQUIV_QUOTE_PUNCT:
            s_chars.append(ch)
            s_idx.append(idx)
    q_core = "".join(ch for ch in quote_plain if ch not in _EQUIV_QUOTE_PUNCT)
    s_core = "".join(s_chars)
    if len(q_core) < 4 or len(s_core) < 4:
        return None
    bigrams = {q_core[i:i + 2] for i in range(len(q_core) - 1)}
    if sum(1 for bg in bigrams if bg in s_core) < min(2, len(bigrams)):
        return None
    # Standard DP LCS tracking the tightest [first_s_idx .. last_s_idx] envelope
    m, n = len(q_core), len(s_core)
    dp = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m - 1, -1, -1):
        qi = q_core[i]
        row_i = dp[i]
        row_next = dp[i + 1]
        for j in range(n - 1, -1, -1):
            if qi == s_core[j]:
                row_i[j] = 1 + row_next[j + 1]
            else:
                row_i[j] = row_next[j] if row_next[j] >= row_i[j + 1] else row_i[j + 1]
    lcs_len = dp[0][0]
    if lcs_len < max(4, int(m * 0.80)):
        return None
    matched_s: list[int] = []
    i = j = 0
    while i < m and j < n:
        if q_core[i] == s_core[j] and dp[i][j] == 1 + dp[i + 1][j + 1]:
            matched_s.append(j)
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    if not matched_s:
        return None
    raw_start = s_idx[matched_s[0]]
    raw_end = s_idx[matched_s[-1]] + 1
    while (
        raw_start > 0
        and raw_end < len(source_plain)
        and _QUOTE_BRACKET_PAIRS.get(source_plain[raw_start - 1]) == source_plain[raw_end]
    ):
        raw_start -= 1
        raw_end += 1
    open_stack: list[str] = []
    for ch in source_plain[raw_start:raw_end]:
        if ch in _QUOTE_BRACKET_PAIRS and _QUOTE_BRACKET_PAIRS[ch] != ch:
            open_stack.append(_QUOTE_BRACKET_PAIRS[ch])
        elif open_stack and ch == open_stack[-1]:
            open_stack.pop()
    while open_stack and raw_end < len(source_plain) and source_plain[raw_end] == open_stack[-1]:
        open_stack.pop()
        raw_end += 1
    if raw_end < len(source_plain) and source_plain[raw_end] in "。！？":
        raw_end += 1
    exact = source_plain[raw_start:raw_end]
    return exact if len(exact) >= 4 else None


def apply_consultation_answer_check(
    payload: Mapping[str, Any],
    check: Mapping[str, Any],
    source_blocks: Mapping[str, str],
    *,
    sensitive_tokens: tuple[str, ...] = (),
    require_exact_quotes: bool = False,
    enforce_field_grounding: bool = False,
    span_version: int = 2,
) -> ConsultationRagResponse:
    """Keep independently checked answers with exact, bounded original quotes."""
    cases = payload.get("cases")
    rows = check.get("answers")
    if not isinstance(cases, list) or not isinstance(rows, list) or len(rows) != len(cases):
        raise ConsultationAnswerCheckError("咨询回答复核缺少问题结果")
    spans = consultation_source_spans(source_blocks, version=span_version)
    by_case: dict[int, list[str]] = {}
    claimed_spans: set[str] = set()
    span_slices: dict[str, list[tuple[int, int, int]]] = {}
    entries_by_case: dict[int, list[tuple[str, str]]] = {}
    field_support_by_case: dict[int, Mapping[str, Any] | None] = {}
    has_any_field_support = False
    for row in rows:
        raw_field_support: Mapping[str, Any] | None = None
        if isinstance(row, dict) and "field_support" in row:
            has_any_field_support = True
            if isinstance(row["field_support"], Mapping):
                raw_field_support = row["field_support"]
        if isinstance(row, dict) and "evidence" in row:
            evidence = row["evidence"]
            allowed_keys = {"number", "status", "evidence"}
            extra_keys = set(row) - allowed_keys - {"field_support"}
            if not allowed_keys <= set(row) or extra_keys or not isinstance(evidence, list) or any(
                not isinstance(item, dict) or set(item) != {"span_id", "quote"} for item in evidence
            ):
                raise ConsultationAnswerCheckError("咨询回答复核结构无效")
            row = {
                "number": row["number"],
                "status": row["status"],
                "span_ids": [item["span_id"] for item in evidence],
                "quotes": [item["quote"] for item in evidence],
            }
        keys = (set(row) - {"field_support"}) if isinstance(row, dict) else set()
        required = {"number", "status", "span_ids"}
        if keys != required | {"quotes"} and (require_exact_quotes or keys != required):
            raise ConsultationAnswerCheckError("咨询回答复核结构无效")
        i, status, ids = row["number"], row["status"], row["span_ids"]
        if (type(i) is not int or not 1 <= i <= len(cases) or i in by_case
                or not isinstance(ids, list) or len(ids) > 24
                or any(not isinstance(key, str) or key not in spans for key in ids)):
            raise ConsultationAnswerCheckError("咨询回答复核引用或问题编号无效")
        field_support_by_case[i] = raw_field_support
        quotes = row.get("quotes")
        if "quotes" in row and (
            not isinstance(quotes, list) or len(quotes) != len(ids)
            or any(not isinstance(quote, str) for quote in quotes)
        ):
            raise ConsultationAnswerCheckError("咨询回答引文须逐一对应原文编号")
        entries_by_case[i] = []
        if status == "answered" and ids:
            for j, key in enumerate(ids):
                source = spans[key][1]
                source_plain = re.sub(r"\s+", "", source)
                exact_quote = (
                    locate_verbatim_consultation_quote(quotes[j], source)
                    if quotes is not None
                    else source_plain
                )
                if exact_quote is None or len(exact_quote) < 4 or exact_quote not in source_plain:
                    raise ConsultationAnswerCheckError("咨询回答必须是编号中的连续引文")
                quote = exact_quote
                pos = source_plain.index(quote)
                end = pos + len(quote)
                prefix = source_plain[:pos]
                if _OMITTED_NEGATION.search(prefix) or re.search(r"不(?:建议|应该|可以)$", prefix):
                    raise ConsultationAnswerCheckError("咨询回答截取遗漏否定")
                question = str(cases[i - 1].get("primary_problem") or "")
                if _only_repeats_goal(question, quote):
                    raise ConsultationAnswerCheckError("咨询回答仅复述目标")
                for owner_i, s0, e0 in span_slices.get(key, ()):
                    if owner_i != i and not (end <= s0 or e0 <= pos):
                        raise ConsultationAnswerCheckError("同一回答被归给多个案例，归属不明确")
                span_slices.setdefault(key, []).append((i, pos, end))
                claimed_spans.add(key)
                if (key, quote) not in entries_by_case[i]:
                    entries_by_case[i].append((key, quote))
        elif status != "unanswered" or ids:
            raise ConsultationAnswerCheckError("咨询回答复核无法确定实际回答或归属")
        by_case[i] = list(dict.fromkeys(ids))

    materialized = _materialize_evidence_refs(
        _without_answer_evidence(payload), source_blocks, span_version=span_version
    )
    used_primary_problems: list[str] = []
    for i, (candidate, fixed) in enumerate(zip(cases, materialized["cases"]), 1):
        old_ids = []
        for ref in candidate.get("evidence_refs") or []:
            if isinstance(ref, dict) and ref.get("kind") == "advice":
                old_ids.append(ref.get("span_id"))
        # Do not let a second pass silently discard a first-pass answer.
        # A clear reassignment is allowed; an unaccounted choice is not.
        question = str(candidate.get("primary_problem") or "")
        def known_goal_only(quote: str) -> bool:
            # Ignore an obvious goal-only first-pass choice only when a
            # distinct source-backed answer was found for the same question.
            return bool(by_case[i] and _only_repeats_goal(question, quote))

        if any(
            not isinstance(key, str) or (
                key not in claimed_spans
                and not (key in spans and known_goal_only(spans[key][1]))
            )
            for key in old_ids
        ):
            raise ConsultationAnswerCheckError("首遍提到的回答未经独立复核确认")
        for item in candidate.get("evidence") or []:
            if (isinstance(item, dict) and item.get("kind") == "advice"
                    and not known_goal_only(str(item.get("quote") or "")) and not any(
                        _advice_quote_matches(str(item.get("quote") or ""), spans[key][1])
                        for key in claimed_spans
                    )):
                raise ConsultationAnswerCheckError("首遍引用的回答未经独立复核确认")
        for orphan in candidate.get("reference_advice") or []:
            # Historical payload sometimes carries a free-text recommendation
            # without an evidence ID. Do not turn a possible loss into success.
            if not isinstance(orphan, str) or (not known_goal_only(orphan) and not any(
                _advice_quote_matches(orphan, spans[key][1]) for key in claimed_spans
            )):
                raise ConsultationAnswerCheckError("首遍建议未定位到对应原文")
        for key, quote in entries_by_case[i]:
            block, _ = spans[key]
            fixed["evidence"].append({"kind": "advice", "quote": quote, "source_block_ids": [block]})
        if enforce_field_grounding or has_any_field_support:
            _ground_fields(
                fixed,
                field_support=field_support_by_case.get(i),
                spans=spans,
                advice_span_ids=claimed_spans,
                used_primary_problems=used_primary_problems,
            )
    try:
        verified = validate_consultation_rag_response(
            materialized,
            source_blocks=source_blocks,
            sensitive_tokens=sensitive_tokens,
            span_version=span_version,
        )
        return complete_consultation_named_list_continuations(
            verified, source_blocks, sensitive_tokens=sensitive_tokens,
        )
    except ValueError as exc:
        raise ConsultationAnswerCheckError(str(exc)) from exc


def topic_for_problem_category(category: str) -> str:
    """Map sample semantic categories to the existing advisor topic enum.

    No new remote metadata field is introduced.  An unmapped category returns
    an empty string so an incorrect hard filter is never created.
    """

    mapping = {
        "定位与方向": "战略与商业模式",
        "产品设计与产品梯度": "产品与客户",
        "交付与用户筛选": "产品与客户",
        "定价与销售": "市场销售与增长",
        "流量与引流": "市场销售与增长",
        "私域与转化": "市场销售与增长",
        "内容与表达": "市场销售与增长",
        "社群与留存": "市场销售与增长",
        "执行与增长节奏": "决策与执行",
    }
    return mapping.get(category, "")


def render_case_markdown(case_id: str, case: ConsultationRagCase) -> str:
    """Render one marker-free case for local storage.

    Dify child separators are injected only immediately before publication by
    the cleaning worker; retaining raw separators here would make reprocessing
    and source fallback unsafe.
    """

    lines = [
        f"# 匿名商业案例 {case_id}",
        "",
        "## 核心问题",
        case.primary_problem.strip(),
    ]
    public_background = [
        item.strip()
        for item in case.relevant_background
        if item.strip() and not _PUBLIC_SOURCE_LOCATOR.search(item)
    ]
    if public_background:
        lines.extend(["", "## 与该问题直接相关的背景"])
        lines.extend(f"- {item}" for item in public_background)
    public_signals = [item.strip() for item in case.problem_signals if item.strip() and not _PUBLIC_SOURCE_LOCATOR.search(item)]
    if public_signals:
        lines.extend(["", "## 问题表现"])
        lines.extend(f"- {item}" for item in public_signals)
    public_advice: list[str] = []
    for raw_advice in case.reference_advice:
        for piece in re.split(r"\r?\n+", raw_advice):
            cleaned_piece = _LIST_ITEM_PREFIX.sub("", piece.strip()).strip()
            if cleaned_piece and not _PUBLIC_SOURCE_LOCATOR.search(cleaned_piece) and cleaned_piece not in public_advice:
                public_advice.append(cleaned_piece)
    if public_advice:
        lines.extend(["", "## 回答"])
        lines.extend(f"- {item}" for item in public_advice)
    lines.extend(["", "## 常见相似案例问法"])
    lines.extend(f"- {query.strip()}" for query in case.retrieval_queries if query.strip())
    return "\n".join(lines).strip() + "\n"


def render_publication_markdown(markdown: str, *, child_max_chars: int = 800) -> str:
    """Insert deterministic child boundaries without changing local Markdown."""

    from .chunking import DIFY_CHILD_SEPARATOR

    cleaned = re.sub(r"\n\s*<<<DIFY_(?:PARENT|CHILD)>>>\s*\n", "\n\n", markdown or "").strip()
    if not cleaned:
        return ""
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n+", cleaned) if part.strip()]
    children: list[str] = []
    current: list[str] = []
    size = 0
    for paragraph in paragraphs:
        extra = len(paragraph) + (2 if current else 0)
        if current and size + extra > child_max_chars:
            children.append("\n\n".join(current))
            current = []
            size = 0
        current.append(paragraph)
        size += len(paragraph) + (2 if len(current) > 1 else 0)
    if current:
        children.append("\n\n".join(current))
    return f"\n\n{DIFY_CHILD_SEPARATOR}\n\n".join(children).strip() + "\n"


__all__ = [
    "CASE_STAGES",
    "PROBLEM_CATEGORIES",
    "SCHEMA_VERSION",
    "ConsultationRagCase",
    "ConsultationRagEvidence",
    "ConsultationRagResponse",
    "evidence_quote_matches",
    "render_case_markdown",
    "render_publication_markdown",
    "topic_for_problem_category",
    "uncovered_answer_spans",
    "validate_consultation_rag_response",
]
