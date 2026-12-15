from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

MODEL_STRATEGIES = frozenset(
    {
        "personal_business_consultation",
        "wechat_public_account_cognition",
        "zsxq_post",
        "xiaobot_post",
        "course_route_catalog",
    }
)
POST_STRATEGIES = frozenset(
    {
        "wechat_public_account_cognition",
        "zsxq_post",
        "xiaobot_post",
    }
)
REALTIME_ONLY_STRATEGIES = frozenset({"recent_activity"})


def get_provider_batch_ids(task: Any, *, include_terminal: bool = False) -> list[str]:
    """Return provider Batch IDs from both current and legacy task fields.

    Older rows stored only ``provider_batch_id`` while current rows also
    maintain the plural field for multi-file Batch submissions.  Runtime
    cleanup and polling must keep seeing the legacy ID until the row is
    normalized by the current worker. Polling may additionally include IDs
    persisted in ``result_counts.provider_terminal_batches``; the default view
    excludes those already-terminal IDs so cancellation and admin views do not
    treat them as active work.
    """

    batch_ids = [str(value) for value in (getattr(task, "provider_batch_ids", None) or []) if value]
    legacy_batch_id = str(getattr(task, "provider_batch_id", None) or "")
    if legacy_batch_id and legacy_batch_id not in batch_ids:
        batch_ids.append(legacy_batch_id)
    if include_terminal:
        result_counts = getattr(task, "result_counts", None) or {}
        terminal_batches = result_counts.get("provider_terminal_batches", {})
        if isinstance(terminal_batches, dict):
            for provider_batch_id in terminal_batches:
                value = str(provider_batch_id or "")
                if value and value not in batch_ids:
                    batch_ids.append(value)
    return batch_ids


ALLOWED_TOPICS = frozenset(
    {
        "战略与商业模式",
        "产品与客户",
        "市场销售与增长",
        "组织与管理",
        "财务与风险",
        "学习与成长",
        "决策与执行",
        "AI与智能体",
    }
)


@dataclass(frozen=True, slots=True)
class PromptRequest:
    strategy_code: str
    item_id: str
    content_sha256: str
    title: str
    blocks: dict[str, str]


class ModelNoResponseError(RuntimeError):
    """The provider did not return a usable model message.

    The worker is allowed one document-level retry for this class only.  A
    non-empty response that cannot satisfy the JSON contract uses a different
    exception so it is recorded and skipped without another model call.
    """


class ModelPayloadError(ValueError):
    """The provider returned non-empty content that is not usable JSON."""


class PostKnowledgeUnit(BaseModel):
    """Evidence-bound business knowledge extracted from one source article."""

    model_config = ConfigDict(extra="forbid")

    unit_id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=300)
    topic: str = ""
    problem: str = ""
    conclusion: str = ""
    reasoning: str = ""
    applicable_conditions: list[str] = Field(default_factory=list, max_length=10)
    actions: list[str] = Field(default_factory=list, max_length=10)
    risks_or_limits: list[str] = Field(default_factory=list, max_length=10)
    source_block_ids: list[str] = Field(min_length=1, max_length=50)


class PostSemanticResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    disposition: Literal["keep", "exclude", "review"]
    business_relevance: Literal["direct", "transferable", "none", "ambiguous"]
    reason_code: str = Field(min_length=1, max_length=80)
    keep_block_ids: list[str]
    drop_block_ids: list[str]
    topic: str = ""
    time_sensitive: bool
    confidence: float = Field(ge=0, le=1)
    knowledge_units: list[PostKnowledgeUnit] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def validate_semantics(self) -> "PostSemanticResponse":
        if self.disposition == "keep" and not self.keep_block_ids:
            raise ValueError("保留内容必须至少包含一个来源块")
        if self.disposition == "exclude" and self.keep_block_ids:
            raise ValueError("排除内容不能保留来源块")
        if self.topic and self.topic not in ALLOWED_TOPICS:
            raise ValueError("topic不在受控商业主题词表")
        for unit in self.knowledge_units:
            if unit.topic and unit.topic not in ALLOWED_TOPICS:
                raise ValueError("knowledge_unit topic不在受控商业主题词表")
            if not any(
                value.strip()
                for value in (
                    unit.problem,
                    unit.conclusion,
                    unit.reasoning,
                    *unit.applicable_conditions,
                    *unit.actions,
                    *unit.risks_or_limits,
                )
            ):
                raise ValueError("knowledge_unit必须至少包含一个知识字段")
        return self


class ConsultationSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    heading: Literal[
        "背景与目标",
        "关键问题",
        "顾问判断",
        "已确认决定",
        "行动计划",
        "实际结果",
    ]
    text: str = Field(min_length=1)
    source_block_ids: list[str] = Field(min_length=1)
    fact_state: Literal[
        "client_statement",
        "advisor_judgment",
        "decision",
        "plan",
        "actual_result",
    ]


class ConsultationSemanticResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sections: list[ConsultationSection] = Field(min_length=1, max_length=6)


class CourseEnrichmentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    direction_candidate: str = Field(default="", max_length=100)
    description: str = Field(default="", max_length=4000)
    problems: list[str] = Field(default_factory=list, max_length=10)
    audience: str = Field(default="", max_length=1000)
    highlights: list[str] = Field(default_factory=list, max_length=10)
    learning_outcomes: list[str] = Field(default_factory=list, max_length=10)
    route_target: str = Field(default="", max_length=2000)

    @model_validator(mode="before")
    @classmethod
    def normalize_text_fields(cls, value: Any) -> Any:
        """Tolerate qwen-plus returning a list for a single text field.

        The prompt and schema require strings, but production responses have
        occasionally used a one-or-more-item JSON array for fields such as
        ``audience`` and ``direction_candidate``.  Joining those values keeps
        the semantic candidate reviewable while preserving the strict output
        shape stored by the service.  Other field types remain subject to the
        normal Pydantic contract.
        """

        if not isinstance(value, dict):
            return value
        normalized = dict(value)
        for field_name in (
            "direction_candidate",
            "description",
            "audience",
            "route_target",
        ):
            raw = normalized.get(field_name)
            if raw is None:
                normalized[field_name] = ""
            elif isinstance(raw, list):
                normalized[field_name] = "；".join(
                    str(item).strip() for item in raw if str(item).strip()
                )
            elif not isinstance(raw, str):
                normalized[field_name] = str(raw)
        return normalized

    @model_validator(mode="after")
    def reject_unsupported_claims(self) -> "CourseEnrichmentResponse":
        serialized = self.model_dump_json()
        if "http://" in serialized.lower() or "https://" in serialized.lower():
            raise ValueError("课程AI补全不得返回链接")
        forbidden = ("保证", "必赚", "百分百", "一定能", "具体课节", "时间点")
        if any(value in serialized for value in forbidden):
            raise ValueError("课程AI补全包含未经来源支持的承诺或课节细节")
        return self


_POST_SYSTEM_PROMPT = """你是商业顾问知识库的证据门禁和知识单元提取器。请输出严格 JSON。
目标是提高商业顾问问答质量，不是机械去广告。文件名不可见，也不得猜测作者或来源。
只按给出的来源块判断：
1. 保留直接商业知识，或可迁移的决策、学习、执行方法及必要证据和限制；
2. 纯红包、节日祝福、行政通知、闲聊、纯联系方式和范围外内容排除；
3. 商业正文附带引流尾部时保留正文块、删除推广和联系方式块；
4. 推广本身是营销方法或案例证据时保留；
5. 无法无损分离、事实归属不清或证据不足时 review；
6. 不得改写来源块，不得返回不存在的块 ID；知识单元中的概括必须能由引用来源块支持。
JSON 字段必须且只能包含 disposition、business_relevance、reason_code、
keep_block_ids、drop_block_ids、topic、time_sensitive、confidence、knowledge_units。
格式契约：
- disposition 只能是 keep、exclude、review；
- business_relevance 只能是 direct、transferable、none、ambiguous；
- reason_code 必须是 1 至 80 个字符的小写英文/数字/下划线机器码；
- keep_block_ids 与 drop_block_ids 只能列出输入中的 block ID，且两者合起来必须覆盖全部 block；
- topic 只能为空字符串，或战略与商业模式、产品与客户、市场销售与增长、组织与管理、财务与风险、学习与成长、决策与执行、AI与智能体之一；
- time_sensitive 只能是 JSON 布尔值 true 或 false；
- confidence 必须是 0 到 1 的 JSON 数字，不要使用“高/中/低”、百分号或字符串。
- knowledge_units 是提取出的可检索商业知识单元数组；keep 时至少返回一个。
- 每个 knowledge_unit 必须包含 unit_id、title、topic、problem、conclusion、reasoning、
  applicable_conditions、actions、risks_or_limits、source_block_ids；没有依据的字段留空。
- knowledge_units 只能引用 keep_block_ids 中的来源块；不要编造数字、日期、人物、结果或承诺。
- 区分全文分类和单元举证。全文必须逐块归类，不合并、不跳号，不要用范围缩写；最后核对两个列表的总数和输入完全一致。
- 每个单元的 source_block_ids 只列直接支撑结论的具体编号，优先取 1 至 8 个，最多 50 个，不要复制整个 keep_block_ids。
- 数字、日期、数量必须在本单元引用块中逐字出现。不要用阿拉伯数字编号、概括步骤数量或换算中文数字；actions 中每项直接写动作。
- 如果一篇文章只有一个完整主题，knowledge_units 只返回一个；若包含多个互不依赖的主题，可拆成多个。
business_relevance 是分类标签，不是相关度分数，也不是布尔值。返回格式示例：
{"disposition":"keep","business_relevance":"direct","reason_code":"business_method","keep_block_ids":["b001"],"drop_block_ids":[],"topic":"产品与客户","time_sensitive":false,"confidence":0.8,"knowledge_units":[{"unit_id":"u001","title":"定位验证","topic":"产品与客户","problem":"客户问题不清晰","conclusion":"先访谈客户再验证定位","reasoning":"来源明确给出验证顺序","applicable_conditions":["需要确认真实客户问题"],"actions":["访谈客户","验证定位"],"risks_or_limits":["不能把计划当成结果"],"source_block_ids":["b001"]}]}"""

_CONSULTATION_SYSTEM_PROMPT = """你是商业咨询案例 RAG 清洗器。请输出严格 JSON。
本策略当前主契约是 consultation-rag-v1：把一份匿名化会议纪要按“一级独立核心问题/主题”拆成 1~8 个
可独立检索的问题案例：一篇对应一个一级独立核心问题/主题（通常与原文的一级编号章节或核心议题对齐，
结语/总结中的诊断与行动归入最相关主题，不要把同一大节内的子项拆成多篇，也不要跳过任何一个包含具体建议、
增长指标或诊断判断的章节）；共同背景可在多篇重复引用，但原文中每一条回答/建议只归属唯一最直接回应的那一篇，
严禁跨篇重复；每篇必须收齐原文该主题下的全部回答编号（不要只挑 1 条代表句）。
“现有产品/当前业务”等现状盘点清单只属于 background，绝不能选入 advice。主契约 JSON 只能包含：
{"schema_version":"consultation-rag-v1","cases":[{"primary_problem":"...",
"problem_category":"...","case_stage":"...","relevant_background":[],
"problem_signals":[],"retrieval_queries":[],"reference_advice":[],"evidence_refs":[{"kind":"problem","span_id":"b0001:1"}]}]}。
problem_category 只能使用：流量与引流、私域与转化、产品设计与产品梯度、定位与方向、
定价与销售、交付与用户筛选、内容与表达、社群与留存、执行与增长节奏、其他商业问题。
case_stage 只能使用：从0到1探索、已有基础未闭环、初步验证待优化、已验证待放大、
放大后的交付或效率优化、不明确。evidence 的 kind 只能是 background、problem、advice，
每条 evidence_refs 只选输入 source_spans 中真实存在的编号；
不要把摘要当作引文，也不要把原话标到无关段落。没有原文支撑就不要生成该条。
每个案例的 evidence_refs 必须至少有一条 kind=problem 的原文编号；有 relevant_background 时还须有 kind=background 的编号，缺少独立 problem 原文编号的案例不要单拆。
新输出：背景、问题和建议的原文都从输入的 source_spans 选编号，先扫原文全部章节，找会议中对问题已经给出的回答（也包括能力判断、短板诊断、解释、原因和取舍，均算回答），再把它们归到原文中实际回答的唯一案例。纯鼓劲/鼓励语（如“别再犹豫”“现在就是最好的时机”）不算回答，不要选入 advice。原文某核心主题确实没有回答时仍独立成篇，不选 advice；原文明确有建议时，全部 case 不能一个 advice 都没有。每个 case 使用 evidence_refs 数组，每项仅有 kind 和 span_id。kind 只能是 background、problem 或 advice。原文、出处由程序从该编号回填，不要复制或改写原句，不要同时输出 evidence。reference_advice 留空。建议就是会议对具体问题的回答，可以没有具体行动；表达不含“建议”也可以，不能由模型代答。只有直接回应提问的解释/判断/建议才算回答；独立背景、目标、现有产品盘点、已经发生的动作不能充当回答。逐一对照问题原文与回答原文，避免把同页、同块的另一问题的回答错配。保留否定、频率和前提；原文没有回答不选 advice。
relevant_background/problem_signals 只能写原文已明确陈述的已发生事实或短板的可读文字，不能写原文编号，严禁由顾问建议反推原文不存在的缺陷（如仅有“建议明确X”不得反推“X不明确”），也不能把回答、计划或预计结果当事实；没有原文直接陈述的问题表现就留空数组 []。
每个案例必须提供能定位问题的 kind=problem 原文编号；背景是辅助信息，只有原文明确佐证才写 relevant_background 并给 kind=background 编号。没有可靠背景就留空，不要为了填字段漏掉问题或借用其他案例的背景。
retrieval_queries 必须是 3~6 条简体中文用户自然问法，不得输出英文或新增输入不存在的数字、专名或事实。
模型失败、契约失败或证据校验失败由服务端走整份脱敏源文档兜底；隐私、空正文和明确排除不得自动兜底。

以下字段与旧版 ConsultationCaseV2/sections 仅为历史回放兼容说明；除非任务明确要求旧版，
不要混用旧结构与 consultation-rag-v1，也不要返回额外字段。

你是商业咨询案例结构化助手。请输出严格 JSON。
输入已经匿名化。文件名不可见。所有结论必须绑定来源块 ID，保持数字、日期、否定、
人物归属和“陈述/判断/决定/计划/实际结果”的事实状态；不得补写结果或承诺。

历史回放任务可输出 schema_version=consulting_case_v2 的证据优先结构；不要只返回
schema_version，必须返回下方模板中的全部顶层字段（case_group_id 可为 null，数组可为空）：
{"schema_version":"consulting_case_v2","case_id":"case_xxxx","case_group_id":null,
"disposition":"keep_as_case|review_required|exclude","title":"...","source_date":"",
"shared_context":[],"objectives":[],"decision_units":[],"overall_evidence_level":"E0|E1|E2|E3",
"background_sufficiency":"high|medium|low","time_sensitive":false,"time_sensitive_items":[],
"source_coverage":{"kept":[],"dropped":[],"unresolved":[]},"warnings":[]}

EvidenceItem 必须是 {"text":"来源事实或明确判断","status":"customer_fact|consultant_judgment|decision|planned_action|observed_result|derived_condition","source_block_ids":["输入中已有block ID"],"priority":null}；
priority 仅 actions 可用，值只能是 primary 或 secondary，其余位置必须省略或为 null。
DecisionUnit 必须包含 unit_id、topic、local_context、problem、mechanism_or_diagnosis、actions、
observed_outcomes、result_status（unverified|partially_verified|verified|not_applicable）、
stated_conditions、derived_conditions、risks_or_limits、evidence_level（E0|E1|E2|E3）、
 retrieval_summary；每个 EvidenceItem 的 status 必须符合所在数组语义。非 E0 必须有 actions。
 risks_or_limits 只能使用 status=consultant_judgment 或 derived_condition；
 mechanism_or_diagnosis 只能使用 consultant_judgment，observed_outcomes 只能使用
 observed_result，derived_conditions 只能使用 derived_condition。E2/E3 必须有
 observed_outcomes，E3 必须 result_status=verified。keep_as_case 必须有
shared_context 和 decision_units；background_sufficiency=low 不得 keep_as_case；time_sensitive=true
必须有 time_sensitive_items，false 时必须为空。source_coverage 的 kept、dropped、unresolved
必须把输入 blocks 的每个 key 恰好覆盖一次，reason 必须是非空字符串。
DecisionUnit 中上述所有上下文字段必须是 EvidenceItem 对象数组，不能用一段字符串替代；例如
local_context=[{"text":"来源中的一句话","status":"customer_fact","source_block_ids":["b001"]}]。

若背景不足、隐私风险或证据无法闭合，使用 disposition=review_required；明确不适合时使用
disposition=exclude。不得增加输入来源没有的事实。旧 sections 结构仍被接受用于兼容历史任务：
若选择旧结构，JSON 必须且只能包含 sections；每个 section 必须包含 heading、text、source_block_ids、
fact_state，heading 只能是背景与目标、关键问题、顾问判断、已确认决定、行动计划、实际结果，
fact_state 只能是 client_statement、advisor_judgment、decision、plan、actual_result。不得混用两种结构。"""

_COURSE_SYSTEM_PROMPT = """你是课程目录语义补全助手。请输出严格 JSON。
只可提出方向候选、内容/问题、适用人群、课程重点、学习目标和路线目标。
不得生成或修改链接、ID、课程名、路线名、阶段、顺序、前置课程、课节、时间点、
收益承诺或来源中不存在的课程。输出全部是 pending_review 候选。
JSON 必须且只能包含 direction_candidate、description、problems、audience、
highlights、learning_outcomes、route_target；无证据的字段使用空字符串或空数组。"""


def _xiaobot_partition_prompt(request: PromptRequest, *, correction: bool) -> str:
    ids = sorted(request.blocks)
    if not ids or not all(re.fullmatch(r"b[0-9]{1,9}", key) for key in ids):
        return _POST_SYSTEM_PROMPT
    if len(ids) < 2 or any(
        len(key) != len(ids[0]) or int(key[1:]) != int(ids[0][1:]) + i for i, key in enumerate(ids)
    ):
        return _POST_SYSTEM_PROMPT
    sample = f"{ids[0]}..{ids[-1]}"
    base = _POST_SYSTEM_PROMPT.replace(
        "只能列出输入中的 block ID",
        "只列输入中的单个 block ID 或连续闭区间",
    ).replace(
        "不合并、不跳号，不要用范围缩写",
        "按每段连续的相同分类合并编号。仅这两个数组可写闭区间，例如全文连续同类时用"
        f'["{sample}"] 表示从首块到末块（含两端）。分类变化处必须分段，单独一块只写编号',
    ) + (
        "\n先完成逐块分类。单元只列最直接支持该单元的几个具体来源编号，严禁在 source_block_ids 中写范围。"
        "不要把分类清单抄进单元。用简短定性表述，不生成序号、计数、日期或百分比，标题也遵守。"
        "原文中的数值保留于直接引用的证据中。不要拼凑分散的观点或遗漏独立主题。"
    )

    if not correction:
        return base
    # Demonstrate only one representation on the single correction attempt.
    # In particular, the generic one-block example is invalid for a long post.
    prefix, marker, raw = _POST_SYSTEM_PROMPT.partition("返回格式示例：")
    example = json.loads(raw)
    example["keep_block_ids"] = [f"{sample}!drop"]
    example["knowledge_units"][0]["source_block_ids"] = [ids[0]]
    example["knowledge_units"][0]["actions"] = []
    prefix = prefix.replace(
        "只能列出输入中的 block ID，且两者合起来必须覆盖全部 block",
        "必须完整、互斥地覆盖所有输入，按下方纠正格式输出",
    ).replace(
        "不合并、不跳号，不要用范围缩写；最后核对两个列表的总数和输入完全一致",
        "不要抄写整个保留列表；用下方全范围减去明确删除项",
    )
    return (
        prefix
        + "\n本轮纠正格式：逐块判断，把所有排除块的单个编号写入 drop_block_ids，无排除时填 []。"
        + f'其余块全部应保留时，keep_block_ids 必须明确写 ["{sample}!drop"]，'
        + "表示从首块到末块扣除上述排除项，不能省略 !drop。整篇排除时 keep_block_ids 和 "
        + 'knowledge_units 都填 []，drop_block_ids 写 ["'
        + sample
        + '"]。无法判断时 review。'
        + "每个独立主题提炼简洁的定性标题和完整结论，保留必要的适用条件、行动和风险。"
        + "标题、结论、行动等文字一律不写阿拉伯数字，不编序号，不换算数量。"
        + "数值事实只通过所引原文保留。单元只引用最直接支撑本单元的具体编号，"
        + "优先一至五个。source_block_ids 禁止范围、禁止 !drop、禁止引用排除项。"
        + "示例只演示结构，不能照抄内容或示例单元的编号。"
        + marker
        + json.dumps(example, ensure_ascii=False, separators=(",", ":"))
    )


def build_prompt_messages(
    request: PromptRequest,
    *,
    repair_hint: str = "",
) -> list[dict[str, str]]:
    if request.strategy_code in POST_STRATEGIES:
        system = (
            _xiaobot_partition_prompt(request, correction=bool(repair_hint.strip()))
            if request.strategy_code == "xiaobot_post"
            else _POST_SYSTEM_PROMPT
        )
    elif request.strategy_code == "personal_business_consultation":
        system = _CONSULTATION_SYSTEM_PROMPT
    elif request.strategy_code == "course_route_catalog":
        system = _COURSE_SYSTEM_PROMPT
    else:
        raise ValueError("策略不使用大模型语义清洗")
    payload = {
        "item_id": request.item_id,
        "content_sha256": request.content_sha256,
        "title": request.title,
        "blocks": request.blocks,
    }
    if request.strategy_code == "personal_business_consultation":
        from knowledge_cleaner.consultation_rag import consultation_source_spans

        payload.pop("blocks")
        payload["source_spans"] = {
            k: value for k, (_, value) in consultation_source_spans(request.blocks).items()
        }
    return [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": (
                f"共 {len(request.blocks)} 个来源块，逐一核对 keep_block_ids 和 drop_block_ids。\n"
                if request.strategy_code in POST_STRATEGIES
                else ""
            )
            + "请根据以下 JSON 来源块返回 JSON 结果：\n"
            + json.dumps(payload, ensure_ascii=False, sort_keys=True)
            + (
                "\n\n上一次输出未通过结构契约。请在不改写来源正文的前提下"
                "重新输出完整 JSON，并满足这一项纠正要求：" + repair_hint.strip()
                if repair_hint.strip()
                else ""
            ),
        },
    ]


def build_custom_id(request: PromptRequest, prompt_version: str) -> str:
    raw = "|".join(
        [
            request.strategy_code,
            request.item_id,
            request.content_sha256,
            prompt_version,
        ]
    )
    return f"clean_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]}"


def choose_call_mode(
    strategy_code: str,
    candidate_count: int,
    estimated_input_tokens: int,
    *,
    batch_candidate_threshold: int = 100,
    batch_token_threshold: int = 200_000,
    batch_enabled: bool = False,
) -> Literal["realtime", "batch"]:
    if strategy_code in REALTIME_ONLY_STRATEGIES:
        return "realtime"
    if strategy_code not in MODEL_STRATEGIES:
        raise ValueError("策略不使用大模型")
    # Content strategies may use Batch only when the operator explicitly
    # enables it.  The default remains realtime, preserving per-document
    # isolation for normal production runs.
    if not batch_enabled:
        return "realtime"
    if (
        candidate_count >= batch_candidate_threshold
        or estimated_input_tokens >= batch_token_threshold
    ):
        return "batch"
    return "realtime"


def build_model_request_body(
    messages: list[dict[str, str]], *, model: str = "qwen-plus", output_token_ceiling: int = 12000
) -> dict[str, Any]:
    """Build the single canonical Qwen request used by realtime and Batch.

    Keeping the request body in one seam prevents the two transports from
    silently drifting in temperature, thinking, or structured-output policy.
    The provider currently supports JSON-object mode; a JSON Schema is not
    forced here because the configured Qwen-compatible endpoint does not
    advertise the stricter schema variant.
    """

    if output_token_ceiling <= 0:
        raise ValueError("输出 token 上限必须为正数")
    return {
        "model": model,
        "messages": messages,
        "temperature": 0.01,
        "seed": 1234,
        "enable_thinking": False,
        "max_tokens": output_token_ceiling,
        "response_format": {"type": "json_object"},
    }


def _normalize_post_semantic_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Adapt known qwen presentation variants without relaxing evidence checks."""

    normalized = dict(payload)
    disposition = str(normalized.get("disposition") or "").strip().casefold()
    normalized["disposition"] = {
        "保留": "keep",
        "partial_keep": "keep",
        "keep_partial": "keep",
        "排除": "exclude",
        "删除": "exclude",
        "drop": "exclude",
        "复核": "review",
        "待复核": "review",
    }.get(disposition, disposition)
    raw_relevance = normalized.get("business_relevance")
    if isinstance(raw_relevance, bool):
        normalized["business_relevance"] = "direct" if raw_relevance else "none"
    elif isinstance(raw_relevance, (int, float)):
        # Qwen sometimes emits a relevance score despite the categorical
        # contract.  These observed score bands only map the taxonomy; source
        # block coverage and the rest of the semantic contract stay strict.
        normalized["business_relevance"] = (
            "direct"
            if raw_relevance >= 0.65
            else "transferable"
            if raw_relevance >= 0.35
            else "none"
        )
    else:
        relevance = str(raw_relevance or "").strip().casefold()
        normalized["business_relevance"] = {
            "直接": "direct",
            "直接相关": "direct",
            "强相关": "direct",
            "high": "direct",
            "高度相关": "direct",
            "可迁移": "transferable",
            "可复用": "transferable",
            "可迁移复用": "transferable",
            "medium": "transferable",
            "中等相关": "transferable",
            "无关": "none",
            "不相关": "none",
            "范围外": "none",
            "low": "none",
            "不确定": "ambiguous",
            "模糊": "ambiguous",
        }.get(relevance, relevance)
    reason_code = str(normalized.get("reason_code") or "").strip()
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", reason_code):
        normalized["reason_code"] = {
            "keep": "business_method",
            "exclude": "out_of_scope",
            "review": "ambiguous_evidence",
        }.get(str(normalized.get("disposition") or ""), "invalid_model_reason")
    confidence = normalized.get("confidence")
    if isinstance(confidence, str):
        raw_confidence = confidence.strip().casefold()
        known_confidence = {
            "高": 0.8,
            "较高": 0.8,
            "很高": 0.9,
            "中": 0.5,
            "中等": 0.5,
            "一般": 0.5,
            "低": 0.2,
            "较低": 0.2,
            "很低": 0.1,
        }
        if raw_confidence in known_confidence:
            normalized["confidence"] = known_confidence[raw_confidence]
        else:
            try:
                normalized["confidence"] = (
                    float(raw_confidence[:-1]) / 100
                    if raw_confidence.endswith("%")
                    else float(raw_confidence)
                )
            except ValueError:
                pass
    if isinstance(normalized.get("time_sensitive"), str):
        value = str(normalized["time_sensitive"]).strip().casefold()
        normalized["time_sensitive"] = {
            "是": True,
            "true": True,
            "否": False,
            "false": False,
        }.get(value, normalized["time_sensitive"])
    return normalized


def _expand_partition(ids: list[str], available: set[str]) -> list[str]:
    """Expand explicit closed ranges only, bounded by this article's known block count."""
    result = []
    for item in ids:
        if ".." not in item:
            result.append(item)
            continue
        match = re.fullmatch(r"b([0-9]{1,9})\.\.b([0-9]{1,9})", item)
        if not match:
            raise ValueError("来源分类区间格式错误")
        first, last = match.groups()
        start, end = int(first), int(last)
        if len(first) != len(last) or end < start or len(result) + end - start + 1 > len(available):
            raise ValueError("来源分类区间越界或重复")
        for n in range(start, end + 1):
            key = f"b{n:0{len(first)}d}"
            if key not in available:
                raise ValueError("来源分类区间包含未知来源块")
            result.append(key)
    return result


_POST_NUMBER = re.compile(r"(?<![A-Za-z0-9_])\d+(?:[.,]\d+)*[%％]?(?![A-Za-z0-9_])")


def validate_semantic_response(
    strategy_code: str,
    payload: dict[str, Any],
    *,
    available_block_ids: set[str],
    source_blocks: dict[str, str] | None = None,
    correction: bool = False,
) -> PostSemanticResponse:
    if strategy_code not in POST_STRATEGIES:
        raise ValueError("该校验器只适用于帖子/文章策略")
    result = PostSemanticResponse.model_validate(_normalize_post_semantic_payload(payload))
    if strategy_code == "xiaobot_post":
        result.drop_block_ids = _expand_partition(result.drop_block_ids, available_block_ids)
        keep = result.keep_block_ids
        if correction and len(keep) == 1 and keep[0].endswith("!drop"):
            # Only an explicit full-span decision authorizes the subtraction.
            # Missing IDs in an ordinary list are never inferred.
            span = keep[0].removesuffix("!drop")
            full = _expand_partition([span], available_block_ids)
            if ".." not in span or set(full) != available_block_ids:
                raise ValueError("来源分类区间必须显式覆盖全部输入")
            removed = set(result.drop_block_ids)
            keep = [key for key in full if key not in removed]
            if not keep:
                raise ValueError("来源分类区间扣除后无保留块，应明确排除")
        else:
            keep = _expand_partition(keep, available_block_ids)
        result.keep_block_ids = keep
    referenced = result.keep_block_ids + result.drop_block_ids
    if len(referenced) != len(set(referenced)):
        raise ValueError("来源块不能重复归类")
    unknown = set(referenced) - available_block_ids
    if unknown:
        raise ValueError(f"模型返回未知来源块：{sorted(unknown)}")
    if set(referenced) != available_block_ids:
        raise ValueError("keep_block_ids 与 drop_block_ids 必须完整覆盖来源块")
    kept_ids = set(result.keep_block_ids)
    unit_ids: set[str] = set()
    evidence = "\n".join(
        source_blocks[block_id]
        for block_id in result.keep_block_ids
        if source_blocks and block_id in source_blocks
    )
    for unit in result.knowledge_units:
        if unit.unit_id in unit_ids:
            raise ValueError("knowledge_unit unit_id不能重复")
        unit_ids.add(unit.unit_id)
        unknown_unit_blocks = set(unit.source_block_ids) - available_block_ids
        if unknown_unit_blocks:
            raise ValueError(f"knowledge_unit引用未知来源块：{sorted(unknown_unit_blocks)}")
        if not set(unit.source_block_ids) <= kept_ids:
            raise ValueError("knowledge_unit只能引用keep来源块")
        if source_blocks is not None:
            unit_text = "\n".join(
                [
                    unit.title,
                    unit.problem,
                    unit.conclusion,
                    unit.reasoning,
                    *unit.applicable_conditions,
                    *unit.actions,
                    *unit.risks_or_limits,
                ]
            )
            unit_evidence = "\n".join(source_blocks[block_id] for block_id in unit.source_block_ids)
            if not set(_POST_NUMBER.findall(unit_text)) <= set(_POST_NUMBER.findall(unit_evidence)):
                raise ValueError("knowledge_unit包含来源未支持的数字或日期")
    if (
        source_blocks is not None
        and result.disposition in {"keep", "review"}
        and result.keep_block_ids
        and not result.knowledge_units
    ):
        raise ValueError("模型未返回可检索的知识单元")
    if result.disposition == "keep" and result.knowledge_units and not evidence:
        raise ValueError("knowledge_unit缺少来源证据")
    return result


def validate_consultation_response(
    payload: dict[str, Any],
    *,
    available_block_ids: set[str],
    source_blocks: dict[str, str] | None = None,
) -> ConsultationSemanticResponse:
    result = ConsultationSemanticResponse.model_validate(_normalize_consultation_payload(payload))
    headings = [section.heading for section in result.sections]
    if len(headings) != len(set(headings)):
        raise ValueError("咨询结构章节不能重复")
    for section in result.sections:
        unknown = set(section.source_block_ids) - available_block_ids
        if unknown:
            raise ValueError(f"咨询结果引用未知来源块：{sorted(unknown)}")
        if source_blocks is not None:
            evidence = "\n".join(source_blocks[block_id] for block_id in section.source_block_ids)
            numeric_tokens = re.findall(
                r"(?<![A-Za-z0-9_])\d+(?:[.,]\d+)?%?(?![A-Za-z0-9_])",
                section.text,
            )
            if any(token not in evidence for token in numeric_tokens):
                raise ValueError("咨询结果包含来源块未支持的数字或日期")
            # Chinese negation has interchangeable surface forms (for example
            # "未" and "没有").  Requiring the exact same spelling rejected
            # faithful summaries, including table-extraction results.  Keep
            # the gate, but compare the semantic category rather than a
            # particular character sequence.
            negations = ("没有", "不能", "并非", "不", "未", "无")
            if any(value in section.text for value in negations) and not any(
                value in evidence for value in negations
            ):
                raise ValueError("咨询结果改变了来源块的否定状态")
            people = set(re.findall(r"案例人物[A-Z]", section.text))
            if any(person not in evidence for person in people):
                raise ValueError("咨询结果改变了来源块的人物归属")
    state_contract = {
        "顾问判断": {"advisor_judgment"},
        "已确认决定": {"decision"},
        "行动计划": {"plan", "decision"},
        "实际结果": {"actual_result"},
    }
    for section in result.sections:
        allowed = state_contract.get(section.heading)
        if allowed and section.fact_state not in allowed:
            raise ValueError("咨询章节与事实状态不一致")
    return result


def _normalize_consultation_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Map the fixed Chinese fact-state labels emitted by qwen to the schema.

    This is intentionally a closed mapping: unknown values still fail validation,
    and no source, number, negation, or section constraints are relaxed.
    """

    normalized = dict(payload)
    sections = normalized.get("sections")
    if not isinstance(sections, list):
        return normalized
    fact_states = {
        "客户陈述": "client_statement",
        "客户描述": "client_statement",
        "顾问判断": "advisor_judgment",
        "已确认决定": "decision",
        "决策": "decision",
        "行动计划": "plan",
        "计划": "plan",
        "实际结果": "actual_result",
    }
    normalized_sections: list[Any] = []
    for section in sections:
        if not isinstance(section, dict):
            normalized_sections.append(section)
            continue
        normalized_section = dict(section)
        # Qwen occasionally emits an empty template placeholder for a heading
        # without evidence.  It conveys no business fact and the prompt
        # expressly says not to output such headings, so discard only the
        # fully empty placeholder.  Any partially populated malformed section
        # remains a contract error for human review.
        if not str(normalized_section.get("text") or "").strip() and not normalized_section.get(
            "source_block_ids"
        ):
            continue
        value = str(normalized_section.get("fact_state") or "").strip()
        normalized_section["fact_state"] = fact_states.get(value, value)
        normalized_sections.append(normalized_section)
    normalized["sections"] = normalized_sections
    return normalized


def model_usage_pair(usage) -> tuple[int, int] | None:
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion = usage.get("completion_tokens", usage.get("output_tokens"))
    if type(prompt) is not int or type(completion) is not int or prompt <= 0 or completion < 0:
        return None
    for key, expected in (
        ("input_tokens", prompt),
        ("output_tokens", completion),
        ("total_tokens", prompt + completion),
    ):
        if key in usage and (type(usage[key]) is not int or usage[key] != expected):
            return None
    return prompt, completion


class BailianClient:
    """Minimal OpenAI-compatible Bailian client for realtime and Batch APIs."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        timeout_seconds: float = 180,
    ) -> None:
        if not api_key:
            raise ValueError("百炼 API Key 未配置")
        self.base_url = base_url.rstrip("/")
        self.client = httpx.Client(
            base_url=f"{self.base_url}/",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(timeout_seconds, connect=10),
        )

    def _request(
        self, method: str, path: str, *, retryable: bool | None = None, **kwargs: Any
    ) -> httpx.Response:
        if retryable is None:
            retryable = method.upper() in {"GET", "DELETE"}
        last_error: Exception | None = None
        attempts = 5 if retryable else 1
        for attempt in range(attempts):
            try:
                response = self.client.request(method, path, **kwargs)
            except httpx.TransportError as exc:
                last_error = exc
            else:
                if response.status_code != 429 and response.status_code < 500:
                    response.raise_for_status()
                    return response
                last_error = httpx.HTTPStatusError(
                    "百炼接口暂时不可用",
                    request=response.request,
                    response=response,
                )
                retry_after = response.headers.get("Retry-After", "")
                try:
                    delay = float(retry_after)
                except ValueError:
                    delay = float(2**attempt)
                if retryable and attempt < attempts - 1:
                    time.sleep(min(60.0, max(1.0, delay)))
                    continue
            if retryable and attempt < attempts - 1:
                time.sleep(min(60.0, float(2**attempt)))
        assert last_error is not None
        raise last_error

    def close(self) -> None:
        self.client.close()

    def chat_json(
        self,
        messages: list[dict[str, str]],
        *,
        model: str = "qwen-plus",
    ) -> tuple[dict[str, Any], dict[str, int]]:
        try:
            response = self._request(
                "POST",
                "chat/completions",
                json=build_model_request_body(messages, model=model),
            )
        except Exception as exc:
            raise ModelNoResponseError("模型服务未返回可用响应") from exc
        try:
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
        except Exception as exc:
            raise ModelNoResponseError("模型响应缺少可用消息内容") from exc
        if not isinstance(content, str) or not content.strip():
            raise ModelNoResponseError("模型返回内容为空")
        try:
            parsed = json.loads(content)
        except (TypeError, ValueError) as exc:
            raise ModelPayloadError("模型返回了非 JSON 内容") from exc
        if not isinstance(parsed, dict):
            raise ModelPayloadError("百炼结构化输出必须是JSON对象")
        # Bad meter data holds the reservation. It cannot turn good content into a retry.
        pair = model_usage_pair(payload.get("usage"))
        return parsed, {
            "input_tokens": pair[0] if pair else 0,
            "output_tokens": pair[1] if pair else 0,
            "usage_complete": pair is not None,
        }

    def upload_batch_file(self, *, name: str, content: bytes) -> str:
        response = self._request(
            "POST",
            "files",
            data={"purpose": "batch"},
            files={"file": (name, content, "application/jsonl")},
        )
        file_id = str(response.json().get("id") or "")
        if not file_id:
            raise ValueError("百炼文件上传响应缺少file id")
        return file_id

    def upload_batch_path(self, path: str) -> str:
        with open(path, "rb") as handle:
            response = self._request(
                "POST",
                "files",
                data={"purpose": "batch"},
                files={
                    "file": (
                        Path(path).name,
                        handle,
                        "application/jsonl",
                    )
                },
            )
        file_id = str(response.json().get("id") or "")
        if not file_id:
            raise ValueError("百炼文件上传响应缺少file id")
        return file_id

    def create_batch(self, input_file_id: str) -> str:
        response = self._request(
            "POST",
            "batches",
            json={
                "input_file_id": input_file_id,
                "endpoint": "/v1/chat/completions",
                "completion_window": "24h",
            },
        )
        batch_id = str(response.json().get("id") or "")
        if not batch_id:
            raise ValueError("百炼Batch创建响应缺少batch id")
        return batch_id

    def get_batch(self, batch_id: str) -> dict[str, Any]:
        response = self._request("GET", f"batches/{batch_id}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("百炼Batch状态响应无效")
        return payload

    def cancel_batch(self, batch_id: str) -> dict[str, Any]:
        response = self._request("POST", f"batches/{batch_id}/cancel")
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    def get_file_content(self, file_id: str) -> bytes:
        response = self._request("GET", f"files/{file_id}/content")
        return response.content

    def delete_file(self, file_id: str) -> None:
        try:
            self._request("DELETE", f"files/{file_id}")
        except httpx.HTTPStatusError as exc:
            # Provider Batch completion may remove its transient input/output
            # files before our cleanup task runs.  Deletion is idempotent for
            # this resource, so a missing file is already the desired state.
            if exc.response is not None and exc.response.status_code == 404:
                return
            raise


def batch_request_line(
    request: PromptRequest,
    *,
    prompt_version: str,
    model: str = "qwen-plus",
    repair_hint: str = "",
) -> bytes:
    line = {
        "custom_id": build_custom_id(request, prompt_version),
        "method": "POST",
        "url": "/v1/chat/completions",
        "body": build_model_request_body(
            build_prompt_messages(request, repair_hint=repair_hint), model=model
        ),
    }
    return (json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


__all__ = [
    "BailianClient",
    "ConsultationSemanticResponse",
    "CourseEnrichmentResponse",
    "PostSemanticResponse",
    "PromptRequest",
    "batch_request_line",
    "build_custom_id",
    "build_model_request_body",
    "build_prompt_messages",
    "choose_call_mode",
    "validate_consultation_response",
    "validate_semantic_response",
]
