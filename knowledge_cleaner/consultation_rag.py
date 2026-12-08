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
    relevant_background: list[str] = Field(min_length=1, max_length=10)
    problem_signals: list[str] = Field(default_factory=list, max_length=10)
    retrieval_queries: list[str] = Field(min_length=3, max_length=6)
    reference_advice: list[str] = Field(default_factory=list, max_length=10)
    evidence: list[ConsultationRagEvidence] = Field(min_length=2, max_length=20)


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


def _source_has_explicit_advice(source_blocks: Mapping[str, str]) -> bool:
    """An advice heading is only a cue if the following text contains a proposed action."""
    if any(_EXPLICIT_ADVICE.search(str(block)) for block in source_blocks.values()):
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
                not _ACTION_CUE.search(quote) or _NO_ACTION.search(quote)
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


def validate_consultation_rag_response(
    payload: Mapping[str, Any],
    *,
    source_blocks: Mapping[str, str],
    sensitive_tokens: tuple[str, ...] = (),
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
        if not {"background", "problem"}.issubset(evidence_by_kind):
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
    if not any(case.reference_advice for case in response.cases) and _source_has_explicit_advice(
        source_blocks
    ):
        raise ValueError("原文有明确建议线索，但清洗结果无建议引用")
    for left in range(len(response.cases)):
        for right in range(left + 1, len(response.cases)):
            first = set(response.cases[left].primary_problem)
            second = set(response.cases[right].primary_problem)
            if first and second and len(first & second) / max(1, len(first | second)) >= 0.80:
                raise ValueError("咨询案例之间问题高度重复，疑似过度拆分")
    return response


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
    lines.extend(f"- {item.strip()}" for item in case.relevant_background if item.strip())
    if case.problem_signals:
        lines.extend(["", "## 问题表现"])
        lines.extend(f"- {item.strip()}" for item in case.problem_signals if item.strip())
    if case.reference_advice:
        lines.extend(["", "## 该案例中的处理思路（命中后参考，不作为核心相似条件）"])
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
