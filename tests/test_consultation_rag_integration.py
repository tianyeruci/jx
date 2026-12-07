from __future__ import annotations

from pathlib import Path

import pytest

from ai_management.cleaning import STRATEGY_REGISTRY
from ai_management.model_cleaning import PromptRequest
from knowledge_cleaner.consultation_rag import (
    render_publication_markdown,
    validate_consultation_rag_response,
)


def _payload() -> dict:
    return {
        "schema_version": "consultation-rag-v1",
        "cases": [
            {
                "primary_problem": "已有客户基础但产品定位与销售表达没有形成稳定转化",
                "problem_category": "定位与方向",
                "case_stage": "已有基础未闭环",
                "relevant_background": ["已经有客户基础"],
                "problem_signals": ["销售表达没有形成稳定转化"],
                "retrieval_queries": [
                    "有没有客户基础但定位不清的类似案例？",
                    "产品销售表达无法稳定转化时有哪些相似案例？",
                    "类似经验中通常如何处理定位和转化问题？",
                ],
                "reference_advice": ["先验证目标客户的真实需求"],
                "evidence": [
                    {"kind": "background", "quote": "已经有客户基础"},
                    {"kind": "problem", "quote": "销售表达没有形成稳定转化"},
                    {"kind": "advice", "quote": "先验证目标客户的真实需求"},
                ],
            }
        ],
    }


def test_consultation_strategy_accepts_markdown_and_keeps_public_metadata_narrow(tmp_path: Path):
    source = tmp_path / "咨询会议.md"
    source.write_text(
        "# 咨询会议\n\n已经有客户基础。\n\n销售表达没有形成稳定转化。\n\n"
        "顾问建议先验证目标客户的真实需求。\n",
        encoding="utf-8",
    )
    cleaned = STRATEGY_REGISTRY["personal_business_consultation"].clean(
        source, source.name
    )
    assert len(cleaned) == 1
    assert cleaned[0].disposition == "awaiting_model"
    assert cleaned[0].metadata["record_type"] == "consulting_case"
    assert "topic" not in cleaned[0].metadata
    assert "<<<DIFY_CHILD>>>" not in cleaned[0].markdown


def test_consultation_rag_validator_requires_traceable_chinese_case_evidence():
    payload = _payload()
    result = validate_consultation_rag_response(
        payload,
        source_blocks={
            "b0001": "已经有客户基础",
            "b0002": "销售表达没有形成稳定转化",
            "b0003": "先验证目标客户的真实需求",
        },
    )
    assert result.cases[0].problem_category == "定位与方向"

    payload["cases"][0]["retrieval_queries"][0] = "similar cases?"
    try:
        validate_consultation_rag_response(
            payload,
            source_blocks={
                "b0001": "已经有客户基础",
                "b0002": "销售表达没有形成稳定转化",
                "b0003": "先验证目标客户的真实需求",
            },
        )
    except ValueError as exc:
        assert "中文自然问法" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("English retrieval query must fail the contract")


def test_consultation_rag_accepts_legacy_source_block_ids_but_rejects_unknown_ids():
    payload = _payload()
    for evidence, block_id in zip(
        payload["cases"][0]["evidence"], ("b0001", "b0002", "b0003")
    ):
        evidence["source_block_ids"] = [block_id]
    source_blocks = {
        "b0001": "已经有客户基础",
        "b0002": "销售表达没有形成稳定转化",
        "b0003": "先验证目标客户的真实需求",
    }
    result = validate_consultation_rag_response(payload, source_blocks=source_blocks)
    assert result.cases[0].evidence[0].source_block_ids == ["b0001"]

    payload["cases"][0]["evidence"][0]["source_block_ids"] = ["unknown"]
    try:
        validate_consultation_rag_response(payload, source_blocks=source_blocks)
    except ValueError as exc:
        assert "未知来源块" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("Unknown source block IDs must fail the contract")


def test_consultation_rag_treats_client_goal_as_background_not_problem_action():
    payload = _payload()
    payload["cases"][0]["relevant_background"] = ["客户希望提升产品销售"]
    payload["cases"][0]["evidence"][0]["quote"] = "客户希望提升产品销售"
    result = validate_consultation_rag_response(
        payload,
        source_blocks={
            "b0001": "客户希望提升产品销售",
            "b0002": "销售表达没有形成稳定转化",
            "b0003": "先验证目标客户的真实需求",
        },
    )
    assert result.cases[0].relevant_background == ["客户希望提升产品销售"]

    payload["cases"][0]["problem_signals"] = ["希望提升销售转化"]
    payload["cases"][0]["evidence"][1]["quote"] = "希望提升销售转化"
    result = validate_consultation_rag_response(
        payload,
        source_blocks={
            "b0001": "客户希望提升产品销售",
            "b0002": "希望提升销售转化",
            "b0003": "先验证目标客户的真实需求",
        },
    )
    assert result.cases[0].problem_signals == []


_SOURCE = {
    "b0001": "已经有客户基础。",
    "b0002": "销售表达没有形成稳定转化。",
    "b0003": "顾问建议先验证目标客户的真实需求。",
}


def test_consultation_rag_unsupported_advice_must_not_disappear_silently():
    payload = _payload()
    payload["cases"][0]["reference_advice"] = ["先扩大投放"]
    with pytest.raises(ValueError, match="建议缺少对应"):
        validate_consultation_rag_response(payload, source_blocks=_SOURCE)


def test_one_authoritative_advice_quote_is_rendered():
    from knowledge_cleaner.consultation_rag import render_case_markdown
    payload = _payload()
    payload["cases"][0]["reference_advice"] = []
    result = validate_consultation_rag_response(payload, source_blocks=_SOURCE)
    assert result.cases[0].reference_advice == ["先验证目标客户的真实需求"]
    assert result.cases[0].evidence[-1].source_block_ids == ["b0003"]
    assert "先验证目标客户的真实需求" in render_case_markdown("c01", result.cases[0])


def test_missing_advice_cannot_hide_when_source_has_a_clear_cue():
    payload = _payload()
    payload["cases"][0]["reference_advice"] = []
    payload["cases"][0]["evidence"].pop()
    with pytest.raises(ValueError, match="原文有明确建议线索"):
        validate_consultation_rag_response(payload, source_blocks=_SOURCE)


@pytest.mark.parametrize("no_advice", [
    "这次只列问题，未讨论下一步。",
    "顾问建议：无。",
    "顾问建议：",
    "客户已建议销售部核对数字；本次未记录顾问建议。",
])
def test_consultation_rag_allows_actual_absence_of_advice(no_advice):
    payload = _payload()
    payload["cases"][0]["reference_advice"] = []
    payload["cases"][0]["evidence"].pop()
    result = validate_consultation_rag_response(
        payload, source_blocks={**_SOURCE, "b0003": no_advice},
    )
    assert result.cases[0].reference_advice == []


def test_advice_points_to_the_right_block_and_cannot_use_ellipsis():
    payload = _payload()
    payload["cases"][0]["reference_advice"] = []
    payload["cases"][0]["evidence"][-1]["source_block_ids"] = ["b0002"]
    with pytest.raises(ValueError, match="建议出处与原文不符"):
        validate_consultation_rag_response(payload, source_blocks=_SOURCE)
    payload["cases"][0]["evidence"][-1] = {
        "kind": "advice", "source_block_ids": ["b0003"],
        "quote": "先验证目标...真实需求",
    }
    with pytest.raises(ValueError, match="建议出处与原文不符"):
        validate_consultation_rag_response(payload, source_blocks=_SOURCE)


def test_advice_cannot_cut_away_an_immediate_negation():
    payload = _payload()
    case = payload["cases"][0]
    case["reference_advice"] = []
    case["evidence"][-1] = {
        "kind": "advice", "source_block_ids": ["b0003"], "quote": "建议立即扩大广告投放",
    }
    source = {**_SOURCE, "b0003": "顾问不建议立即扩大广告投放。"}
    with pytest.raises(ValueError, match="建议出处与原文不符"):
        validate_consultation_rag_response(payload, source_blocks=source)
    case["evidence"][-1]["quote"] = "不建议立即扩大广告投放"
    result = validate_consultation_rag_response(payload, source_blocks=source)
    assert result.cases[0].reference_advice == ["不建议立即扩大广告投放"]


def _ref_payload(advice=True):
    payload = _payload()
    case = payload["cases"][0]
    case["reference_advice"] = []
    case.pop("evidence")
    case["evidence_refs"] = [
        {"kind": "background", "span_id": "b0001:1"},
        {"kind": "problem", "span_id": "b0002:1"},
    ]
    if advice:
        case["evidence_refs"].append({"kind": "advice", "span_id": "b0003:1"})
    return payload


def test_advice_refs_materialize_original_punctuation_and_retain_negation():
    source = {**_SOURCE, "b0003": "顾问不建议马上扩大\n广告投放。"}
    result = validate_consultation_rag_response(_ref_payload(), source_blocks=source)
    case = result.cases[0]
    assert case.reference_advice == ["顾问不建议马上扩大广告投放。"]
    assert case.evidence[-1].source_block_ids == ["b0003"]
    assert case.evidence[0].quote == "已经有客户基础。"


def test_advice_refs_reject_nonexistent_and_disallow_model_rewriting():
    payload = _ref_payload()
    ref = payload["cases"][0]["evidence_refs"][-1]
    ref["span_id"] = "b0003:999"
    with pytest.raises(ValueError, match="原文编号不存在"):
        validate_consultation_rag_response(payload, source_blocks=_SOURCE)
    ref["span_id"] = "b0003:1"
    ref["quote"] = "改写的非原句"
    with pytest.raises(ValueError, match="原文编号结构无效"):
        validate_consultation_rag_response(payload, source_blocks=_SOURCE)


def test_advice_refs_reject_rationale_and_allow_absent_advice():
    source = {**_SOURCE, "b0003": "前四个用户的价值是帮助梳理交付问题。"}
    with pytest.raises(ValueError, match="建议编号疑似背景"):
        validate_consultation_rag_response(_ref_payload(), source_blocks=source)
    assert validate_consultation_rag_response(
        _ref_payload(advice=False), source_blocks=source,
    ).cases[0].reference_advice == []


def test_numbered_advice_section_cannot_silently_publish_without_advice():
    source = {
        **_SOURCE,
        "b0003": "四、产品权益与交付边界建议\n课程权益应优先沉淀为图文课和录播视频课。"
                 "\n五、背景信息\n客户已拥有订阅者。",
    }
    with pytest.raises(ValueError, match="原文有明确建议线索"):
        validate_consultation_rag_response(_ref_payload(advice=False), source_blocks=source)


def test_heading_alone_or_explicit_absence_is_not_advice():
    source = {
        **_SOURCE,
        "b0003": "四、产品权益与交付边界建议\n本次未讨论任何建议。"
                 "\n五、背景信息\n客户已拥有订阅者。",
    }
    assert validate_consultation_rag_response(
        _ref_payload(advice=False), source_blocks=source,
    ).cases[0].reference_advice == []


def test_publication_injects_child_boundaries_only_at_publish_time():
    rendered = render_publication_markdown(
        "# 匿名案例\n\n## 核心问题\n问题一\n\n## 背景\n背景一",
        child_max_chars=20,
    )
    assert "<<<DIFY_CHILD>>>" in rendered
    assert not rendered.startswith("<<<DIFY_CHILD>>>")


def test_model_request_shape_uses_rag_v1_contract():
    from ai_management.model_cleaning import build_prompt_messages

    prompt = build_prompt_messages(
        PromptRequest(
            strategy_code="personal_business_consultation",
            item_id="item-1",
            content_sha256="a" * 64,
            title="匿名咨询案例",
            blocks={"b0001": "已经有客户基础"},
        )
    )[0]["content"]
    assert "consultation-rag-v1" in prompt
    assert "retrieval_queries" in prompt
    # Keep historical fields in the prompt for replaying older model tasks.
    assert "consulting_case_v2" in prompt


def test_model_contract_retry_hint_repairs_non_factual_case_fields():
    from ai_management.workers.tasks.model_cleaning import _model_contract_retry_hint

    hint = _model_contract_retry_hint(
        ValueError("咨询案例1的背景/问题表现包含建议或未来动作")
    )
    assert "relevant_background" in hint
    assert "reference_advice" in hint


def test_model_worker_renders_case_and_maps_existing_topic_field():
    from ai_management.workers.tasks import model_cleaning as worker

    document = worker.CleaningDocument(
        title="匿名商业咨询案例 source",
        status="model_processing",
        stage="model_running",
        content_sha256="b" * 64,
        metadata_json={
            "record_type": "consulting_case",
            "source_title": "匿名商业咨询案例 source",
            "case_id": "case_1234567890abcdef",
        },
        audit_json={},
        chunking_json={
            "doc_form": "hierarchical_model",
            "process_mode": "hierarchical",
            "parent_mode": "full-doc",
            "parent_separator": "<<<DIFY_PARENT>>>",
            "child_separator": "<<<DIFY_CHILD>>>",
            "parent_max_tokens": 1000,
            "child_max_tokens": 800,
        },
    )
    request = PromptRequest(
        strategy_code="personal_business_consultation",
        item_id="item-1",
        content_sha256="b" * 64,
        title=document.title,
        blocks={
            "b0001": "已经有客户基础",
            "b0002": "销售表达没有形成稳定转化",
            "b0003": "先验证目标客户的真实需求",
        },
    )
    worker._apply_model_payload(
        document,
        "personal_business_consultation",
        request,
        _payload(),
    )
    assert document.status == "pending"
    assert document.metadata_json["topic"] == "战略与商业模式"
    assert document.metadata_json["case_id"].endswith("_c01")
    assert "<<<DIFY_CHILD>>>" not in document.cleaned_markdown


def test_repair_hint_for_empty_consultation_background_after_fact_filter():
    from ai_management.workers.tasks.model_cleaning import _model_contract_retry_hint

    class SafeValidationError(ValueError):
        def errors(self):
            return [{"loc": ("cases", 1, "relevant_background"), "type": "too_short"}]

    hint = _model_contract_retry_hint(SafeValidationError("redacted"))
    assert "relevant_background" in hint
    assert "kind=background" in hint
    assert "redacted" not in hint


def test_consultation_rag_rejects_real_quote_from_wrong_block():
    payload = _payload()
    payload["cases"][0]["evidence"][1]["source_block_ids"] = ["b0001"]
    blocks = {
        "b0001": payload["cases"][0]["evidence"][0]["quote"],
        "b0002": payload["cases"][0]["evidence"][1]["quote"],
        "b0003": payload["cases"][0]["evidence"][2]["quote"],
    }
    try:
        validate_consultation_rag_response(payload, source_blocks=blocks)
    except ValueError:
        pass
    else:
        raise AssertionError("A quote may not be anchored to a different block")
    payload["cases"][0]["evidence"][1]["source_block_ids"] = ["b0002"]
    assert validate_consultation_rag_response(payload, source_blocks=blocks).cases
