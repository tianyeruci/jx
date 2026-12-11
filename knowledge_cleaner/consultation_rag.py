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
    reference_advice: list[str] = Field(default_factory=list, max_length=10)
    evidence: list[ConsultationRagEvidence] = Field(min_length=1, max_length=20)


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
    return [
        (label.group("question"), source, label.end(),
         labels[i + 1].start() if i + 1 < len(labels) else len(source))
        for i, label in enumerate(labels)
    ]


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


def consultation_source_spans(source_blocks: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    """Deterministically number verbatim sentences inside source blocks."""
    spans: dict[str, tuple[str, str]] = {}
    for block_id, value in source_blocks.items():
        # Collapse layout-only wrapping; punctuation and negation are retained.
        source = re.sub(r"\s+", "", str(value))
        start, part = 0, 0
        for boundary in re.finditer(r"[。！？；：]", source):
            end = boundary.end()
            sentence = source[start:end]
            if len(sentence) < 12:
                continue
            if sentence.endswith("：") and (
                len(sentence) < 20 or _OMITTED_NEGATION.search(sentence[:-1])
                or re.search(r"不(?:建议|应|宜)|不要|不得", sentence)
            ):
                continue
            part += 1
            spans[f"{block_id}:{part}"] = (block_id, sentence)
            start = end
        tail = source[start:]
        if tail and len(tail) < 6 and part:
            key = f"{block_id}:{part}"
            spans[key] = (block_id, spans[key][1] + tail)
        elif tail:
            spans[f"{block_id}:{part + 1}"] = (block_id, tail)
    return spans


def _materialize_evidence_refs(
    payload: Mapping[str, Any], source_blocks: Mapping[str, str],
) -> dict[str, Any]:
    """Use source text, never let the model pair a quote with a made-up summary."""
    normalized = dict(payload)
    raw = normalized.get("cases")
    if not isinstance(raw, list):
        return normalized
    spans = consultation_source_spans(source_blocks)
    cases: list[Any] = []
    for index, original in enumerate(raw, start=1):
        if not isinstance(original, dict) or "evidence_refs" not in original:
            cases.append(original)
            continue
        case = dict(original)
        refs = case.pop("evidence_refs")
        if not isinstance(refs, list) or len(refs) > 20 or case.get("evidence"):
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
            block, quote = spans[span_id]
            if kind == "advice" and (
                (not _ACTION_CUE.search(quote) and not _DIRECT_ANSWER.search(quote))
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


def validate_consultation_rag_response(
    payload: Mapping[str, Any],
    *,
    source_blocks: Mapping[str, str],
    sensitive_tokens: tuple[str, ...] = (),
    _allow_missing_answers: bool = False,
) -> ConsultationRagResponse:
    """Validate structure, evidence coverage and semantic safety.

    Validation is intentionally all-or-none: one unsupported case invalidates
    the whole model result, allowing the caller to use the deterministic source
    fallback rather than publishing a partial meeting.
    """

    response = ConsultationRagResponse.model_validate(
        _normalize_model_payload(_materialize_evidence_refs(payload, source_blocks))
    )
    source = "\n\n".join(str(value) for value in source_blocks.values())
    question_sections = _explicit_question_sections(source_blocks)
    public_spans = consultation_source_spans(source_blocks)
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
        if len(advice_quotes) > 10:
            raise ValueError(f"咨询案例{index}建议超过十条，请合并重复建议")
        # One authoritative field: the displayed advice is the verified quote,
        # never a separately generated paraphrase that can contradict it.
        case.reference_advice = advice_quotes
        serialized = response.model_dump_json()
        for token in sensitive_tokens:
            if token and token.casefold() in serialized.casefold():
                raise ValueError("咨询案例模型结果仍包含受保护身份")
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


def consultation_answer_check_prompt(
    payload: Mapping[str, Any], source_blocks: Mapping[str, str],
) -> tuple[str, dict[str, Any]]:
    """The verifier gets source and questions, not the extractor's answers."""
    cases = payload.get("cases")
    if not isinstance(cases, list) or not 1 <= len(cases) <= 8:
        raise ValueError("咨询案例结构无效")
    source_spans = {key: text for key, (_, text) in consultation_source_spans(source_blocks).items()}
    goal_spans = {key: text for key, text in source_spans.items() if _standalone_goal(text)}
    answer_spans = {key: text for key, text in source_spans.items() if key not in goal_spans}
    questions = []
    for i, case in enumerate(cases, 1):
        problem = case.get("primary_problem") if isinstance(case, dict) else None
        if not isinstance(problem, str) or not 10 <= len(problem.strip()) <= 500:
            raise ValueError("咨询案例问题不合规")
        questions.append({
            "number": i,
            "question": problem,
            "not_answer_span_ids": [] if _asks_goal_value(problem) else list(goal_spans),
            **({"goal_source_spans": goal_spans} if _asks_goal_value(problem) and goal_spans else {}),
        })
    system = (
        '你是咨询会议原文核验员，只输出 JSON：{"answers":[{"number":1,'
        ' "status":"answered","evidence":[{"span_id":"b0001:1","quote":"连续原文"}]}]}。'
        '每个传入问题恰好一项。只找会议当中确实回应这个问题的原文，不知道就填 uncertain；'
        '只有确无对应回答才填 unanswered。解释、原因、判断、取舍可以不含行动；'
        '提问、愿望、背景、已经做过的事不能单独算回答。逐个核实题意、前后文和对象，'
        '相同页码或段落不代表同一问题。answered 必须有对应的原文编号；'
        '每条 evidence 同时给 span_id 和 quote，quote 是这个编号里的最短完整原文回答，必须连续引用。'
        '不要单独返回编号列表或引文列表。'
        '去掉同一编号夹带的标题、现状及其他问题；保留否定、前提、频次及计量。'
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


def apply_consultation_answer_check(
    payload: Mapping[str, Any], check: Mapping[str, Any], source_blocks: Mapping[str, str],
    *, sensitive_tokens: tuple[str, ...] = (), require_exact_quotes: bool = False,
) -> ConsultationRagResponse:
    """Keep independently checked answers with exact, bounded original quotes."""
    cases = payload.get("cases")
    rows = check.get("answers")
    if not isinstance(cases, list) or not isinstance(rows, list) or len(rows) != len(cases):
        raise ConsultationAnswerCheckError("咨询回答复核缺少问题结果")
    spans = consultation_source_spans(source_blocks)
    by_case: dict[int, list[str]] = {}
    span_owner: dict[str, int] = {}
    quotes_by_ref: dict[tuple[int, str], str] = {}
    for row in rows:
        if isinstance(row, dict) and "evidence" in row:
            evidence = row["evidence"]
            if set(row) != {"number", "status", "evidence"} or not isinstance(evidence, list) or any(
                not isinstance(item, dict) or set(item) != {"span_id", "quote"} for item in evidence
            ):
                raise ConsultationAnswerCheckError("咨询回答复核结构无效")
            row = {
                "number": row["number"],
                "status": row["status"],
                "span_ids": [item["span_id"] for item in evidence],
                "quotes": [item["quote"] for item in evidence],
            }
        keys = set(row) if isinstance(row, dict) else set()
        required = {"number", "status", "span_ids"}
        if keys != required | {"quotes"} and (require_exact_quotes or keys != required):
            raise ConsultationAnswerCheckError("咨询回答复核结构无效")
        i, status, ids = row["number"], row["status"], row["span_ids"]
        if (type(i) is not int or not 1 <= i <= len(cases) or i in by_case
                or not isinstance(ids, list) or len(ids) > 10
                or any(not isinstance(key, str) or key not in spans for key in ids)):
            raise ConsultationAnswerCheckError("咨询回答复核引用或问题编号无效")
        quotes = row.get("quotes")
        if "quotes" in row and (
            not isinstance(quotes, list) or len(quotes) != len(ids)
            or any(not isinstance(quote, str) for quote in quotes)
        ):
            raise ConsultationAnswerCheckError("咨询回答引文须逐一对应原文编号")
        if status == "answered" and ids:
            for j, key in enumerate(ids):
                source = spans[key][1]
                quote = re.sub(r"\s+", "", quotes[j]) if quotes is not None else source
                source_plain = re.sub(r"\s+", "", source)
                if len(quote) < 4 or quote not in source_plain:
                    raise ConsultationAnswerCheckError("咨询回答必须是编号中的连续引文")
                prefix = source_plain[:source_plain.index(quote)]
                if _OMITTED_NEGATION.search(prefix) or re.search(r"不(?:建议|应该|可以)$", prefix):
                    raise ConsultationAnswerCheckError("咨询回答截取遗漏否定")
                question = str(cases[i - 1].get("primary_problem") or "")
                if _only_repeats_goal(question, quote):
                    raise ConsultationAnswerCheckError("咨询回答仅复述目标")
                quotes_by_ref[i, key] = quote
                if key in span_owner and span_owner[key] != i:
                    raise ConsultationAnswerCheckError("同一回答被归给多个案例，归属不明确")
                span_owner[key] = i
        elif status != "unanswered" or ids:
            raise ConsultationAnswerCheckError("咨询回答复核无法确定实际回答或归属")
        by_case[i] = list(dict.fromkeys(ids))

    materialized = _materialize_evidence_refs(_without_answer_evidence(payload), source_blocks)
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
                key not in span_owner
                and not (key in spans and known_goal_only(spans[key][1]))
            )
            for key in old_ids
        ):
            raise ConsultationAnswerCheckError("首遍提到的回答未经独立复核确认")
        for item in candidate.get("evidence") or []:
            if (isinstance(item, dict) and item.get("kind") == "advice"
                    and not known_goal_only(str(item.get("quote") or "")) and not any(
                        _advice_quote_matches(str(item.get("quote") or ""), spans[key][1])
                        for key in span_owner
                    )):
                raise ConsultationAnswerCheckError("首遍引用的回答未经独立复核确认")
        for orphan in candidate.get("reference_advice") or []:
            # Historical payload sometimes carries a free-text recommendation
            # without an evidence ID. Do not turn a possible loss into success.
            if not isinstance(orphan, str) or (not known_goal_only(orphan) and not any(
                _advice_quote_matches(orphan, spans[key][1]) for key in span_owner
            )):
                raise ConsultationAnswerCheckError("首遍建议未定位到对应原文")
        for key in by_case[i]:
            block, _ = spans[key]
            quote = quotes_by_ref[i, key]
            fixed["evidence"].append({"kind": "advice", "quote": quote, "source_block_ids": [block]})
    try:
        verified = validate_consultation_rag_response(
            materialized, source_blocks=source_blocks, sensitive_tokens=sensitive_tokens,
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
        "",
        "## 与该问题直接相关的背景",
    ]
    lines.extend(f"- {item.strip()}" for item in case.relevant_background if item.strip() and not _PUBLIC_SOURCE_LOCATOR.search(item))
    public_signals = [item.strip() for item in case.problem_signals if item.strip() and not _PUBLIC_SOURCE_LOCATOR.search(item)]
    if public_signals:
        lines.extend(["", "## 问题表现"])
        lines.extend(f"- {item}" for item in public_signals)
    if case.reference_advice:
        lines.extend(["", "## 回答"])
        lines.extend(f"- {item.strip()}" for item in case.reference_advice if item.strip())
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
    "validate_consultation_rag_response",
]
