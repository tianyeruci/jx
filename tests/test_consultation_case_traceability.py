"""TDD tests for v3 consultation case traceability (execution-plan-v3.md §4).

Uses synthetic redacted consultation transcripts (zero real client text).
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from ai_management.model_cleaning import PromptRequest, build_prompt_messages
from ai_management.models import CleaningOperation
from ai_management.workers.tasks import model_cleaning as worker
from knowledge_cleaner.consultation_advice import _scoped_list_quote
from knowledge_cleaner.consultation_rag import (
    apply_consultation_answer_check,
    consultation_answer_check_prompt,
    consultation_source_spans,
    render_case_markdown,
    uncovered_answer_spans,
    validate_consultation_rag_response,
)

_LOCATOR_RE = re.compile(r"(?<![A-Za-z0-9])b[0-9]{4}:[0-9]+(?![A-Za-z0-9])", re.I)


def _base_case(
    *,
    primary_problem: str = "低价年度社群如何优化权益设计并提升转化率",
    background: list[str] | None = None,
    signals: list[str] | None = None,
    queries: list[str] | None = None,
    refs: list[dict[str, str]] | None = None,
) -> dict:
    return {
        "primary_problem": primary_problem,
        "problem_category": "产品设计与产品梯度",
        "case_stage": "已有基础未闭环",
        "relevant_background": ["已有两百名私域成员和低价试听营"]
        if background is None
        else background,
        "problem_signals": ["产品表达与转化引导较弱"] if signals is None else signals,
        "retrieval_queries": (
            [
                "低价社群如何设计权益",
                "社群如何提升转化引导",
                "私域低价产品怎么做闭环",
            ]
            if queries is None
            else queries
        ),
        "reference_advice": [],
        "evidence_refs": (
            [
                {"kind": "background", "span_id": "b0001:1"},
                {"kind": "problem", "span_id": "b0002:1"},
                {"kind": "advice", "span_id": "b0003:1"},
            ]
            if refs is None
            else refs
        ),
    }


def test_v2_source_spans_split_list_items_independently_and_render_one_per_line():
    blocks = {
        "b0001": (
            "建议制定具体增长指标：\n"
            "- 渠道一好友目标：从两百提升至五百人\n"
            "- 渠道二订阅目标：从一百增长至三百人\n"
            "- 低价营成员目标：年底达到八十人"
        ),
        "b0002": "菜单栏建议：\n- 简介页\n- 服务页\n- 联系页",
    }
    v2 = consultation_source_spans(blocks, version=2)
    # Each list line is its own span, never concatenated into one span
    b1_texts = [text for key, (_, text) in v2.items() if key.startswith("b0001:")]
    assert len(b1_texts) == 4
    assert any("渠道一好友目标" in t and "渠道二订阅目标" not in t for t in b1_texts)
    assert any("渠道二订阅目标" in t and "低价营成员目标" not in t for t in b1_texts)
    assert any("低价营成员目标" in t for t in b1_texts)

    b2_texts = [text for key, (_, text) in v2.items() if key.startswith("b0002:")]
    assert len(b2_texts) == 4
    assert "简介页" in b2_texts[1]
    assert "服务页" in b2_texts[2]
    assert "联系页" in b2_texts[3]

    # _scoped_list_quote adapts cleanly for v2 independent list spans
    scoped = _scoped_list_quote("b0001:2", v2)
    assert scoped is not None
    assert "渠道一好友目标" in scoped
    assert "渠道二订阅目标" not in scoped

    # Rendering emits one bullet line per answer
    case_payload = {
        "schema_version": "consultation-rag-v1",
        "cases": [
            _base_case(
                refs=[
                    {"kind": "problem", "span_id": "b0001:1"},
                    {"kind": "advice", "span_id": "b0001:2"},
                    {"kind": "advice", "span_id": "b0001:3"},
                ],
                background=[],
                signals=[],
            )
        ],
    }
    validated = validate_consultation_rag_response(case_payload, source_blocks=blocks)
    md = render_case_markdown("case_demo_c01", validated.cases[0])
    answer_lines = [
        line
        for line in md.split("## 回答", 1)[1].split("## 常见相似案例问法", 1)[0].splitlines()
        if line.startswith("- ")
    ]
    assert len(answer_lines) == 2
    assert not _LOCATOR_RE.search(md)


def test_field_grounding_drops_unsupported_and_reverse_inferred_signals_and_hides_empty_sections():
    blocks = {
        "b0001": "客户目前经营九元试听营，已有基础成员。",
        "b0002": "当前核心短板在于产品表达与转化引导。",
        "b0003": "建议明确试听营名称与定位，并完善每日打卡权益。",
    }
    payload = {
        "schema_version": "consultation-rag-v1",
        "cases": [
            _base_case(
                primary_problem="低价试听营定位与权益如何升级优化",
                background=["客户经营九元试听营", "客户已完成季度SOP搭建"],
                signals=[
                    "产品表达与转化引导存在短板",
                    "试听营名称与定位不明确",  # reverse-inferred from advice b0003:1
                    "私域转化漏斗缺失导致信任损耗",  # unsupported hallucination
                ],
                refs=[
                    {"kind": "background", "span_id": "b0001:1"},
                    {"kind": "problem", "span_id": "b0002:1"},
                    {"kind": "advice", "span_id": "b0003:1"},
                ],
            )
        ],
    }
    checked = {
        "answers": [
            {
                "number": 1,
                "status": "answered",
                "evidence": [
                    {
                        "span_id": "b0003:1",
                        "quote": "建议明确试听营名称与定位，并完善每日打卡权益。",
                    }
                ],
                "field_support": {
                    "primary_problem_span_ids": ["b0002:1"],
                    "background_support": [["b0001:1"], []],
                    "problem_signal_support": [["b0002:1"], ["b0003:1"], []],
                },
            }
        ]
    }
    res = apply_consultation_answer_check(
        payload, checked, blocks, require_exact_quotes=True, enforce_field_grounding=True
    )
    case = res.cases[0]
    assert case.relevant_background == ["客户经营九元试听营"]
    # b0003:1 is an advice span (non-factual suggestion), so reverse-inferred defect is dropped!
    assert case.problem_signals == ["产品表达与转化引导存在短板"]
    # Supported generalization is preserved
    assert case.primary_problem == "低价试听营定位与权益如何升级优化"

    # When field_support is missing in fail-safe mode: drop background & signals, hide empty sections,
    # and replace primary_problem with verified problem quote without raising!
    checked_missing_support = {
        "answers": [
            {
                "number": 1,
                "status": "answered",
                "evidence": [
                    {
                        "span_id": "b0003:1",
                        "quote": "建议明确试听营名称与定位，并完善每日打卡权益。",
                    }
                ],
            }
        ]
    }
    fallback_res = apply_consultation_answer_check(
        payload,
        checked_missing_support,
        blocks,
        require_exact_quotes=True,
        enforce_field_grounding=True,
    )
    fb_case = fallback_res.cases[0]
    assert fb_case.relevant_background == []
    assert fb_case.problem_signals == []
    assert fb_case.primary_problem == "当前核心短板在于产品表达与转化引导。"
    fb_md = render_case_markdown("case_fb_c01", fb_case)
    assert "## 问题表现" not in fb_md
    assert "## 与该问题直接相关的背景" not in fb_md


def test_primary_problem_falls_back_to_source_problem_sentence_when_unsupported():
    blocks = {
        "b0001": "客户已有百篇原创文章。",
        "b0002": "当前需要解决内容流量无法有效承接到付费服务的问题。",
        "b0003": "建议在每篇文章末尾固定添加咨询入口。",
    }
    payload = {
        "schema_version": "consultation-rag-v1",
        "cases": [
            _base_case(
                primary_problem="如何搭建季度增长漏斗和全自动销售SOP体系",
                background=["客户已有百篇原创文章"],
                signals=[],
                refs=[
                    {"kind": "background", "span_id": "b0001:1"},
                    {"kind": "problem", "span_id": "b0002:1"},
                    {"kind": "advice", "span_id": "b0003:1"},
                ],
            )
        ],
    }
    checked = {
        "answers": [
            {
                "number": 1,
                "status": "answered",
                "evidence": [
                    {"span_id": "b0003:1", "quote": "建议在每篇文章末尾固定添加咨询入口。"}
                ],
                "field_support": {
                    "primary_problem_span_ids": [],
                    "background_support": [["b0001:1"]],
                    "problem_signal_support": [],
                },
            }
        ]
    }
    res = apply_consultation_answer_check(
        payload, checked, blocks, require_exact_quotes=True, enforce_field_grounding=True
    )
    assert res.cases[0].primary_problem == "当前需要解决内容流量无法有效承接到付费服务的问题。"


def test_single_owner_rejects_same_advice_span_in_two_cases():
    blocks = {
        "b0001": "客户已有内容基础与低价试听营。",
        "b0002": "主题一：产品梯队如何规划。",
        "b0003": "主题二：阶段能力短板如何突破。",
        "b0004": "建议将阶段重点聚焦于打磨低价入门产品，再上探高价服务。",
    }
    c1 = _base_case(
        primary_problem="产品梯队与高低价衔接应该如何规划",
        refs=[
            {"kind": "background", "span_id": "b0001:1"},
            {"kind": "problem", "span_id": "b0002:1"},
            {"kind": "advice", "span_id": "b0004:1"},
        ],
    )
    c2 = _base_case(
        primary_problem="阶段能力短板应该如何优先突破",
        refs=[
            {"kind": "background", "span_id": "b0001:1"},
            {"kind": "problem", "span_id": "b0003:1"},
            {"kind": "advice", "span_id": "b0004:1"},
        ],
    )
    with pytest.raises(ValueError, match="归给多个"):
        validate_consultation_rag_response(
            {"schema_version": "consultation-rag-v1", "cases": [c1, c2]},
            source_blocks=blocks,
        )


def test_coverage_stage4_backfill_80000_handles_assignment_null_and_warning_without_blocking(
    monkeypatch,
):
    blocks = {
        "b0001": "客户已有稳定内容输出。",
        "b0002": "当前希望完善产品梯队和促单转化。",
        "b0003": "建议先构建低价到中价的价格阶梯。",
        "b0004": "建议明确赠品策略与限时优惠机制，例如当日报名赠送资料包。",
        "b0005": "建议补充社群每日早起打卡机制以提升活跃度。",
        "b0006": "你完全可以做成自己的事业，别再犹豫，现在就是最好的时机。",
    }
    payload = {
        "schema_version": "consultation-rag-v1",
        "cases": [
            _base_case(
                primary_problem="如何构建产品梯队并提升促单转化",
                background=["客户已有稳定内容输出"],
                signals=[],
                refs=[
                    {"kind": "background", "span_id": "b0001:1"},
                    {"kind": "problem", "span_id": "b0002:1"},
                    {"kind": "advice", "span_id": "b0003:1"},
                ],
            )
        ],
    }
    seen_generations: list[int] = []

    class FakeClient:
        def chat_json(self, messages, *, model="qwen-plus"):
            worker._assert_json_mode_messages(messages)
            user_data = json.loads(messages[1]["content"])
            if "uncovered" in user_data:
                seen_generations.append(80000)
                # Assign b0004:1, adjudicate b0005:1 as null (not invented!)
                decisions = {}
                for sid in user_data["uncovered"]:
                    if sid == "b0004:1":
                        decisions[sid] = {"number": 1, "quote": blocks["b0004"]}
                    else:
                        decisions[sid] = None
                return {"decisions": decisions}, {"input_tokens": 12, "output_tokens": 6}
            seen_generations.append(10000)
            return {
                "answers": [
                    {
                        "number": 1,
                        "status": "answered",
                        "evidence": [{"span_id": "b0003:1", "quote": blocks["b0003"]}],
                        "field_support": {
                            "primary_problem_span_ids": ["b0002:1"],
                            "background_support": [["b0001:1"]],
                            "problem_signal_support": [],
                        },
                    }
                ]
            }, {"input_tokens": 20, "output_tokens": 10}

    monkeypatch.setattr(worker.model_rate_limiter, "acquire", lambda **_kw: 0)
    request = PromptRequest("personal_business_consultation", "item", "a" * 64, "匿名案例", blocks)
    usage: dict[str, int] = {}
    coverage_warnings: list[str] = []
    result = worker._check_live_consultation_answers(
        request,
        payload,
        client=FakeClient(),
        task=SimpleNamespace(model="qwen-plus"),
        session=None,
        ordinal=1,
        generation=0,
        item_usage=usage,
        coverage_warnings=coverage_warnings,
    )
    assert seen_generations == [10000, 80000]
    assert blocks["b0003"] in result["cases"][0]["reference_advice"]
    assert blocks["b0004"] in result["cases"][0]["reference_advice"]
    assert blocks["b0005"] not in result["cases"][0]["reference_advice"]
    assert blocks["b0006"] not in result["cases"][0]["reference_advice"]
    assert coverage_warnings == ["b0005:1"]  # null is not evidence of exclusion

    # When Stage 4 fails, warn with span IDs only and do NOT block publication
    class FailingStage4Client:
        def chat_json(self, messages, *, model="qwen-plus"):
            user_data = json.loads(messages[1]["content"])
            if "uncovered" in user_data:
                raise RuntimeError("provider timeout")
            return {
                "answers": [
                    {
                        "number": 1,
                        "status": "answered",
                        "evidence": [{"span_id": "b0003:1", "quote": blocks["b0003"]}],
                        "field_support": {
                            "primary_problem_span_ids": ["b0002:1"],
                            "background_support": [["b0001:1"]],
                            "problem_signal_support": [],
                        },
                    }
                ]
            }, {"input_tokens": 20, "output_tokens": 10}

    warnings_after_fail: list[str] = []
    result_fail = worker._check_live_consultation_answers(
        request,
        payload,
        client=FailingStage4Client(),
        task=SimpleNamespace(model="qwen-plus"),
        session=None,
        ordinal=1,
        generation=0,
        item_usage={},
        coverage_warnings=warnings_after_fail,
    )
    assert result_fail["cases"][0]["reference_advice"] == [blocks["b0003"]]
    assert "b0004:1" in warnings_after_fail
    assert all(_LOCATOR_RE.fullmatch(w) for w in warnings_after_fail)


def test_judgment_counts_as_answer_and_pure_encouragement_is_excluded():
    blocks = {
        "b0001": "客户已有稳定内容输出。",
        "b0002": "当前希望明确自身能力短板与突破方向。",
        "b0003": "你并不缺内容和行动力，只是在产品设计与价值传递之间缺少闭环。",
        "b0004": "核心短板在于产品表达能力与转化引导能力。",
        "b0005": "你完全可以打造出属于自己的一人公司体系，别再犹豫，现在就是最好的时机。",
    }
    payload = {
        "schema_version": "consultation-rag-v1",
        "cases": [
            _base_case(
                primary_problem="如何识别核心能力短板并找到突破方向",
                background=["客户已有稳定内容输出"],
                signals=[],
                refs=[
                    {"kind": "background", "span_id": "b0001:1"},
                    {"kind": "problem", "span_id": "b0002:1"},
                ],
            )
        ],
    }
    checked = {
        "answers": [
            {
                "number": 1,
                "status": "answered",
                "evidence": [
                    {"span_id": "b0003:1", "quote": blocks["b0003"]},
                ],
                "field_support": {
                    "primary_problem_span_ids": ["b0002:1"],
                    "background_support": [["b0001:1"]],
                    "problem_signal_support": [],
                },
            }
        ]
    }
    res = apply_consultation_answer_check(
        payload, checked, blocks, require_exact_quotes=True, enforce_field_grounding=True
    )
    # b0004:1 (diagnosis/judgment) should be detected as uncovered answer; b0005:1 (pure encouragement) must NOT!
    uncovered = uncovered_answer_spans(blocks, res)
    assert "b0004:1" in uncovered
    assert "b0005:1" not in uncovered


def test_unanswered_topic_still_publishes_without_answer_section():
    blocks = {
        "b0001": "客户正在筹备线上专题训练营。",
        "b0002": "问题：高客单价企业内训应该如何定价与设计交付周期？",
        "b0003": "本次会议时间有限，高客单价内训暂未展开讨论。",
    }
    payload = {
        "schema_version": "consultation-rag-v1",
        "cases": [
            _base_case(
                primary_problem="高客单价企业内训如何定价与设计交付周期",
                background=["客户正在筹备线上专题训练营"],
                signals=[],
                refs=[
                    {"kind": "background", "span_id": "b0001:1"},
                    {"kind": "problem", "span_id": "b0002:1"},
                ],
            )
        ],
    }
    checked = {
        "answers": [
            {
                "number": 1,
                "status": "unanswered",
                "evidence": [],
                "field_support": {
                    "primary_problem_span_ids": ["b0002:1"],
                    "background_support": [["b0001:1"]],
                    "problem_signal_support": [],
                },
            }
        ]
    }
    res = apply_consultation_answer_check(
        payload, checked, blocks, require_exact_quotes=True, enforce_field_grounding=True
    )
    assert res.cases[0].reference_advice == []
    md = render_case_markdown("case_unanswered_c01", res.cases[0])
    assert "## 核心问题" in md
    assert "## 回答" not in md


@pytest.mark.parametrize("retry", [0, 20])
def test_v1_replay_compatibility_and_generation_80000_settlement(service_db, retry):
    # v1 span numbering remains explicitly available for legacy replay
    blocks = {
        "b0001": "客户已有百篇原创内容，计划优化低价产品。",
        "b0002": "建议：\n- 明确入门产品定位\n- 增加每日打卡权益",
    }
    v1_spans = consultation_source_spans(blocks, version=1)
    assert "b0002:1" in v1_spans
    # Legacy materialized payload replays without crashing
    legacy_payload = {
        "schema_version": "consultation-rag-v1",
        "cases": [
            {
                "primary_problem": "已有内容基础如何优化入门低价产品定位",
                "problem_category": "产品设计与产品梯度",
                "case_stage": "已有基础未闭环",
                "relevant_background": ["客户已有百篇原创内容"],
                "problem_signals": [],
                "retrieval_queries": [
                    "如何优化入门低价产品",
                    "低价产品怎么做定位",
                    "入门社群怎么加权益",
                ],
                "reference_advice": ["建议：明确入门产品定位增加每日打卡权益"],
                "evidence": [
                    {
                        "kind": "background",
                        "quote": "客户已有百篇原创内容",
                        "source_block_ids": ["b0001"],
                    },
                    {"kind": "problem", "quote": "计划优化低价产品", "source_block_ids": ["b0001"]},
                    {
                        "kind": "advice",
                        "quote": "建议：明确入门产品定位增加每日打卡权益",
                        "source_block_ids": ["b0002"],
                    },
                ],
            }
        ],
    }
    replayed = validate_consultation_rag_response(legacy_payload, source_blocks=blocks)
    assert len(replayed.cases) == 1

    # Check the actual projection for both stage-4 attempts, including a nonzero retry.
    # Projecting a receipt must not release an unverified charge.
    task = SimpleNamespace(id="task", batch_id="this-batch")
    document = SimpleNamespace(id="case", sequence=3)
    rows = [
        (80000, "case", "this-batch", "succeeded"),
        (80001, "case", "this-batch", "succeeded"),
        (80002, "case", "this-batch", "succeeded"),
        (80000, "another", "this-batch", "succeeded"),
        (80000, "case", "another-batch", "succeeded"),
        (80001, "case", "this-batch", "unknown"),
    ]
    with service_db() as session:
        receipts = []
        for i, (offset, item, batch, state) in enumerate(rows):
            generation = retry + offset
            op = CleaningOperation(
                operation_key=f"operation-{i}",
                operation_token=f"attempt-{i}",
                kind="bailian_realtime_call",
                owner_type="model_task",
                owner_id=task.id,
                batch_id=batch,
                generation=generation,
                ordinal=document.sequence,
                request_fingerprint=f"{i:064x}",
                provider_marker=f"realtime:{task.id}:{item}:{generation}",
                cost_state="held",
                state=state,
            )
            session.add(op)
            receipts.append(op)
        session.commit()
        worker._apply_realtime_receipts(session, task, document, retry)
        session.commit()
        session.expire_all()
        assert [op.business_applied_at is not None for op in receipts] == [True, True] + [False] * 4
        assert all(op.cost_state == "held" for op in receipts)


def test_retrieval_query_filters_unsupported_numbers_and_proper_nouns():
    blocks = {
        "b0001": "客户已有私域社群和写作服务。",
        "b0002": "希望提升九元社群的转化率。",
        "b0003": "建议每天在朋友圈展示一次产品内容或用户反馈。",
    }
    payload = {
        "schema_version": "consultation-rag-v1",
        "cases": [
            _base_case(
                primary_problem="如何提升九元私域社群的日常转化率",
                background=["客户已有私域社群和写作服务"],
                signals=[],
                queries=[
                    "九元社群如何提升日常转化",
                    "30天内如何做到50%复购率",  # unsupported numbers 30, 50%
                    "小红书和抖音矩阵怎么做转化",  # unsupported platform proper nouns
                    "私域社群每天怎么发朋友圈",
                    "低价社群如何引导私域转化",
                ],
                refs=[
                    {"kind": "background", "span_id": "b0001:1"},
                    {"kind": "problem", "span_id": "b0002:1"},
                    {"kind": "advice", "span_id": "b0003:1"},
                ],
            )
        ],
    }
    validated = validate_consultation_rag_response(payload, source_blocks=blocks)
    queries = validated.cases[0].retrieval_queries
    assert all("50%" not in q and "30天" not in q for q in queries)
    assert all("小红书" not in q and "抖音" not in q for q in queries)
    assert len(queries) >= 3


def test_prompt_uses_independent_core_problem_split_and_field_support():
    blocks = {
        "b0001": "客户已有稳定私域基础。",
        "b0002": "主题一：产品权益如何设计。",
        "b0003": "建议完善每日打卡与资料包权益。",
    }
    request = PromptRequest("personal_business_consultation", "item", "a" * 64, "匿名案例", blocks)
    messages = build_prompt_messages(request)
    sys_prompt = messages[0]["content"]
    assert "独立核心问题" in sys_prompt
    assert "反推" in sys_prompt
    assert "背景与目标相同" not in sys_prompt

    verifier_sys, verifier_data = consultation_answer_check_prompt(
        {"schema_version": "consultation-rag-v1", "cases": [_base_case()]},
        blocks,
    )
    assert "field_support" in verifier_sys
    assert "relevant_background" in verifier_data["questions"][0]
    assert "problem_signals" in verifier_data["questions"][0]
    assert "现有产品" in sys_prompt


def test_inventory_lead_blocks_are_excluded_from_verifier_answer_spans():
    blocks = {
        "b0001": "客户已有稳定内容输出。",
        "b0002": "当前希望完善产品梯队。",
        "b0003": "现有产品：",
        "b0004": "九元打卡群、写作陪跑课、一对一语音咨询服务",
        "b0005": "建议构建价格阶梯：前端低价群，中端咨询，后端暂缓。",
    }
    _, verifier_data = consultation_answer_check_prompt(
        {"schema_version": "consultation-rag-v1", "cases": [_base_case()]},
        blocks,
    )
    assert "b0003:1" not in verifier_data["source_spans"]
    assert "b0004:1" not in verifier_data["source_spans"]
    assert "b0004:1" in verifier_data["questions"][0]["not_answer_span_ids"]
    assert "b0005:1" in verifier_data["source_spans"]


def test_synthetic_five_topic_structure_full_coverage_zero_duplication_zero_locators():
    """Synthetic 5-topic transcript mirroring five_topic's exact structure (no real text)."""
    blocks = {
        "b0001": "## 一、目标设定",
        "b0002": "客户已有百篇原创内容，私域好友两百人，曾交付写作营，现运营十元打卡群。",
        "b0003": "年度目标为实现收入突破目标额。建议制定具体增长指标：\n- 好友目标：从两百提升至三百人\n- 读者目标：从一百增长至两百人",
        "b0004": "## 二、产品体系与服务升级",
        "b0005": "现有产品：\n- 十元年度打卡群\n- 写作陪跑课\n- 一对一咨询",
        "b0006": "针对十元打卡群，建议全面优化权益：\n- 每日微课打卡\n- 提供资料包代替口头重复交付",
        "b0007": "## 三、内容结构与引流策略",
        "b0008": "建议加大产品展示：\n- 每篇文章末尾务必添加广告位\n- 朋友圈每天展示一次产品或反馈",
        "b0009": "## 四、转化策略与高客单建议",
        "b0010": "建议构建价格阶梯：\n- 前端：十元打卡群\n- 中端：一对一咨询",
        "b0011": "建议明确赠品策略与限时优惠策略：\n- 当日下单赠送资料包\n- 限时报名享原价减免",
        "b0012": "## 五、能力判断与成长建议",
        "b0013": "顾问指出：\n- 已有扎实内容基础，应着重突破产品与转化短板\n- 核心短板在于产品表达与转化引导",
        "b0014": "建议将阶段重点聚焦于打磨低价产品，再上探高价销售能力。",
        "b0015": "## 六、寄语与行动建议",
        "b0016": "你并不缺内容和行动力，只是在产品设计与价值传递之间缺少闭环。",
        "b0017": "你完全可以打造出自己的业务体系，别再犹豫，现在就是最好的时机。",
    }
    spans = consultation_source_spans(blocks, version=2)
    # Build 5 cases with 100% coverage of substantive answers, 0 dupes, 0 misassignments
    cases = [
        _base_case(
            primary_problem="年度收入与私域增长指标应如何拆解设定",
            background=["客户已有百篇原创内容与私域基础"],
            signals=[],
            refs=[
                {"kind": "background", "span_id": "b0002:1"},
                {"kind": "problem", "span_id": "b0003:1"},
                {"kind": "advice", "span_id": "b0003:2"},
                {"kind": "advice", "span_id": "b0003:3"},
            ],
        ),
        _base_case(
            primary_problem="十元年度打卡群的产品权益与交付效率如何优化",
            background=["现有十元年度打卡群与写作陪跑课"],
            signals=[],
            refs=[
                {"kind": "background", "span_id": "b0005:2"},
                {"kind": "problem", "span_id": "b0006:1"},
                {"kind": "advice", "span_id": "b0006:2"},
                {"kind": "advice", "span_id": "b0006:3"},
            ],
        ),
        _base_case(
            primary_problem="文章与朋友圈如何加强产品展示与引流节奏",
            background=["客户已有百篇原创内容与私域基础"],
            signals=[],
            refs=[
                {"kind": "background", "span_id": "b0002:1"},
                {"kind": "problem", "span_id": "b0008:1"},
                {"kind": "advice", "span_id": "b0008:2"},
                {"kind": "advice", "span_id": "b0008:3"},
            ],
        ),
        _base_case(
            primary_problem="如何构建价格阶梯并设计赠品与限时优惠促单",
            background=["客户已有百篇原创内容与私域基础"],
            signals=[],
            refs=[
                {"kind": "background", "span_id": "b0002:1"},
                {"kind": "problem", "span_id": "b0010:1"},
                {"kind": "advice", "span_id": "b0010:2"},
                {"kind": "advice", "span_id": "b0010:3"},
                {"kind": "advice", "span_id": "b0011:2"},
                {"kind": "advice", "span_id": "b0011:3"},
            ],
        ),
        _base_case(
            primary_problem="已有内容基础下核心能力短板与阶段成长路径如何聚焦",
            background=["客户已有百篇原创内容与私域基础"],
            signals=[],
            refs=[
                {"kind": "background", "span_id": "b0002:1"},
                {"kind": "problem", "span_id": "b0013:2"},
                {"kind": "advice", "span_id": "b0013:2"},
                {"kind": "advice", "span_id": "b0013:3"},
                {"kind": "advice", "span_id": "b0014:1"},
                {"kind": "advice", "span_id": "b0016:1"},
            ],
        ),
    ]
    checked = {
        "answers": [
            {
                "number": idx,
                "status": "answered",
                "evidence": [
                    {"span_id": ref["span_id"], "quote": spans[ref["span_id"]][1]}
                    for ref in c["evidence_refs"]
                    if ref["kind"] == "advice"
                ],
                "field_support": {
                    "primary_problem_span_ids": [
                        ref["span_id"] for ref in c["evidence_refs"] if ref["kind"] == "problem"
                    ],
                    "background_support": [
                        [
                            ref["span_id"]
                            for ref in c["evidence_refs"]
                            if ref["kind"] == "background"
                        ]
                    ],
                    "problem_signal_support": [],
                },
            }
            for idx, c in enumerate(cases, start=1)
        ]
    }
    res = apply_consultation_answer_check(
        {"schema_version": "consultation-rag-v1", "cases": cases},
        checked,
        blocks,
        require_exact_quotes=True,
        enforce_field_grounding=True,
    )
    assert len(res.cases) == 5
    # Pure encouragement b0017:1 must not be flagged as uncovered; all substantive answers covered
    uncovered = uncovered_answer_spans(blocks, res)
    assert "b0017:1" not in uncovered
    assert "b0011:2" not in uncovered
    assert "b0016:1" not in uncovered
    # 0 cross-case duplication & 0 internal locators
    all_answers = [ans for c in res.cases for ans in c.reference_advice]
    assert len(all_answers) == len(set(all_answers))
    for i, c in enumerate(res.cases, 1):
        md = render_case_markdown(f"case_syn_c{i:02d}", c)
        assert not _LOCATOR_RE.search(md)
