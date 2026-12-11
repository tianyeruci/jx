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


def test_plain_consultant_answer_without_action_is_preserved():
    source = {**_SOURCE, "b0003": "顾问回答：成交率低的主要原因是产品定位模糊。"}
    result = validate_consultation_rag_response(_ref_payload(), source_blocks=source)
    assert result.cases[0].reference_advice == [source["b0003"]]


def test_missing_plain_answer_is_not_a_success():
    source = {**_SOURCE, "b0003": "顾问回答：成交率低的主要原因是产品定位模糊。"}
    with pytest.raises(ValueError, match="原文有明确建议线索"):
        validate_consultation_rag_response(_ref_payload(advice=False), source_blocks=source)


def test_real_validator_rejects_swapped_answers_within_same_source_block():
    from copy import deepcopy

    base = _ref_payload(advice=False)["cases"][0]
    other = deepcopy(base)
    base["primary_problem"] = "为什么课程页的试用转化率持续偏低"
    other["primary_problem"] = "为什么社群成员每周的留存持续偏低"
    source = {
        "b0001": "已经有客户基础。",
        "b0011": (
            "问题一：为什么课程页的试用转化率持续偏低？\n"
            "顾问回答：页面没有交代试用范围。\n"
            "问题二：为什么社群成员每周的留存持续偏低？\n"
            "顾问回答：每周发布欢迎话题。"
        ),
    }
    # Legacy quote payload exercises the same path and ensures the negative
    # cannot be explained away by an unmatched quote or bogus source ID.
    for case, issue, answer in (
        (base, "为什么课程页的试用转化率持续偏低", "顾问回答：页面没有交代试用范围。"),
        (other, "为什么社群成员每周的留存持续偏低", "顾问回答：每周发布欢迎话题。"),
    ):
        del case["evidence_refs"]
        case["evidence"] = [
            {"kind": "background", "quote": "已经有客户基础。"},
            {"kind": "problem", "quote": issue, "source_block_ids": ["b0011"]},
            {"kind": "advice", "quote": answer, "source_block_ids": ["b0011"]},
        ]
    payload = {"schema_version": "consultation-rag-v1", "cases": [base, other]}
    assert all(c.reference_advice for c in
               validate_consultation_rag_response(payload, source_blocks=source).cases)
    base["evidence"][-1], other["evidence"][-1] = other["evidence"][-1], base["evidence"][-1]
    with pytest.raises(ValueError, match="另一个明确标注的问题"):
        validate_consultation_rag_response(payload, source_blocks=source)



def test_independent_answer_check_recovers_unlabeled_non_action_answer(monkeypatch):
    import json
    from types import SimpleNamespace
    from ai_management.workers.tasks import model_cleaning as worker
    from knowledge_cleaner.consultation_rag import ConsultationAnswerCheckError

    source = {**_SOURCE, "b0003": "转化率走低的原因是产品定位模糊。"}
    request = PromptRequest("personal_business_consultation", "item", "a" * 64, "匿名案例", source)
    seen = []
    returned = {"answers": [{"number": 1, "status": "answered", "span_ids": ["b0003:1"], "quotes": [source["b0003"]]}]}

    def chat(*args, **kwargs):
        prompt = json.loads(kwargs["messages_override"][1]["content"])
        assert set(prompt) == {"questions", "source_spans"}
        seen.append(kwargs["generation"])
        return returned, {"input_tokens": 5, "output_tokens": 3}

    monkeypatch.setattr(worker, "_realtime_chat", chat)
    kwargs = dict(client=None, task=SimpleNamespace(model="current"), session=None,
                  ordinal=1, generation=0, item_usage={})
    checked = worker._check_live_consultation_answers(request, _ref_payload(advice=False), **kwargs)
    assert checked["cases"][0]["reference_advice"] == [source["b0003"]]
    assert seen == [10_000]
    assert kwargs["item_usage"] == {"input_tokens": 5, "output_tokens": 3}
    # Same problem; related background is not a meeting answer.
    background_only = {**_SOURCE, "b0003": "\u8fd9\u6279\u8bfe\u7a0b\u6709 30 \u4f4d\u62a5\u540d\u8005\u3002"}
    no_answer_request = PromptRequest(
        "personal_business_consultation", "item", "a" * 64, request.title, background_only,
    )
    returned["answers"][0] = {"number": 1, "status": "unanswered", "span_ids": [], "quotes": []}
    result = worker._check_live_consultation_answers(
        no_answer_request, _ref_payload(advice=False), **kwargs,
    )
    assert result["cases"][0]["reference_advice"] == []
    returned["answers"][0] = {"number": 1, "status": "uncertain", "span_ids": [], "quotes": []}
    with pytest.raises(ConsultationAnswerCheckError, match="未自动入库") as exc_info:
        worker._check_live_consultation_answers(request, _ref_payload(advice=False), **kwargs)
    error = exc_info.value
    assert error.diagnostic_code == "answer_uncertain"
    doc = SimpleNamespace(audit_json={})
    worker._mark_contract_failure(doc, error, final=True)
    assert doc.audit_json["consultation_answer_gate"] == {
        "outcome": "review", "reason": "answer_uncertain",
    }
    assert request.title not in doc.error_message


def test_independent_check_cannot_silently_drop_a_reported_answer():
    from knowledge_cleaner.consultation_rag import apply_consultation_answer_check

    with pytest.raises(ValueError, match="未经独立复核"):
        apply_consultation_answer_check(
            _ref_payload(),
            {"answers": [{"number": 1, "status": "unanswered", "span_ids": []}]},
            _SOURCE,
        )


def test_answer_rolls_forward_without_optional_background_evidence():
    from knowledge_cleaner.consultation_rag import (
        apply_consultation_answer_check,
        validate_consultation_answer_check_input,
    )

    payload = _ref_payload()
    row = payload["cases"][0]
    row["evidence_refs"] = row["evidence_refs"][1:]
    validate_consultation_answer_check_input(payload, _SOURCE)

    checked = {"answers": [{"number": 1, "status": "answered", "span_ids": ["b0003:1"]}]}
    result = apply_consultation_answer_check(payload, checked, _SOURCE)
    assert result.cases[0].relevant_background == []
    assert [x.kind for x in result.cases[0].evidence] == ["problem", "advice"]
    assert result.cases[0].reference_advice == [_SOURCE["b0003"]]

    row["evidence_refs"] = row["evidence_refs"][1:]
    with pytest.raises(ValueError):
        validate_consultation_answer_check_input(payload, _SOURCE)


def test_verifier_uses_only_exact_subspan_and_does_not_publish_goal_as_answer():
    from knowledge_cleaner.consultation_rag import apply_consultation_answer_check
    source = {**_SOURCE, "b0003": "当前报名人数为三十人，产品定位模糊是成交率低的主要原因。"}
    payload = _ref_payload(advice=False)
    quote = "产品定位模糊是成交率低的主要原因。"
    check = {"answers": [{"number": 1, "status": "answered", "span_ids": ["b0003:1"], "quotes": [quote]}]}
    result = apply_consultation_answer_check(payload, check, source, require_exact_quotes=True)
    assert result.cases[0].reference_advice == [quote]
    check["answers"][0]["quotes"] = ["报告证明确实有成交率问题"]
    with pytest.raises(ValueError, match="连续引文"):
        apply_consultation_answer_check(payload, check, source, require_exact_quotes=True)

    goal = "年度目标明确为实现收入突破两万元。"
    source["b0003"] = goal
    payload["cases"][0]["primary_problem"] = "如何改善客户转化并达成年度销售目标"
    check["answers"][0].update(span_ids=["b0003:1"], quotes=[goal])
    with pytest.raises(ValueError, match="仅复述目标"):
        apply_consultation_answer_check(payload, check, source, require_exact_quotes=True)


def test_how_question_does_not_fail_when_verifier_replaces_goal_with_source_method():
    from knowledge_cleaner.consultation_rag import (
        apply_consultation_answer_check, consultation_answer_check_prompt,
    )
    goal = "年度目标明确为实现收入突破两万元。"
    answer = "按月核对客户成交数和复购人数。"
    source = {**_SOURCE, "b0003": goal, "b0004": answer}
    payload = _ref_payload()
    row = payload["cases"][0]
    row["primary_problem"] = "如何改善客户转化并达成年度销售目标"
    _, prompt = consultation_answer_check_prompt(payload, source)
    assert prompt["questions"][0]["not_answer_span_ids"] == ["b0003:1"]
    assert "b0003:1" not in prompt["source_spans"]
    assert prompt["source_spans"]["b0004:1"] == answer
    checked = {"answers": [{"number": 1, "status": "answered", "span_ids": ["b0004:1"], "quotes": [answer]}]}
    result = apply_consultation_answer_check(payload, checked, source, require_exact_quotes=True)
    assert result.cases[0].reference_advice == [answer]

    checked["answers"][0] = {"number": 1, "status": "unanswered", "span_ids": [], "quotes": []}
    with pytest.raises(ValueError, match="未经独立复核"):
        apply_consultation_answer_check(payload, checked, source, require_exact_quotes=True)

    row["primary_problem"] = "这次会议约定的年度销售目标是多少"
    _, prompt = consultation_answer_check_prompt(payload, source)
    assert prompt["questions"][0]["not_answer_span_ids"] == []
    assert prompt["questions"][0]["goal_source_spans"] == {"b0003:1": goal}


def test_independent_verifier_repairs_only_missing_question_once(monkeypatch):
    import json
    from types import SimpleNamespace
    from ai_management.workers.tasks import model_cleaning as worker
    from knowledge_cleaner.consultation_rag import ConsultationAnswerCheckError

    request = PromptRequest("personal_business_consultation", "item", "a" * 64, "匿名案例", _SOURCE)
    calls = []
    complete = True
    def chat(*args, **kwargs):
        data = json.loads(kwargs["messages_override"][1]["content"])
        calls.append((kwargs["generation"], data.get("required_question_numbers")))
        if kwargs["generation"] == 10000 or not complete:
            return {"answers": []}, {"input_tokens": 5, "output_tokens": 3}
        return {"answers": [{"number": 1, "status": "answered", "span_ids": ["b0003:1"],
                             "quotes": [_SOURCE["b0003"]]}]}, {"input_tokens": 5, "output_tokens": 3}

    monkeypatch.setattr(worker, "_realtime_chat", chat)
    params = dict(client=None, task=SimpleNamespace(model="current"), session=None,
                  ordinal=1, generation=0, item_usage={})
    result = worker._check_live_consultation_answers(request, _ref_payload(advice=False), **params)
    assert result["cases"][0]["reference_advice"] == [_SOURCE["b0003"]]
    assert calls == [(10000, None), (20000, [1])]
    assert params["item_usage"] == {"input_tokens": 10, "output_tokens": 6}

    calls.clear()
    complete = False
    with pytest.raises(ConsultationAnswerCheckError) as err:
        worker._check_live_consultation_answers(request, _ref_payload(advice=False), **params)
    assert err.value.diagnostic_code == "answer_question_count"
    assert len(calls) == 2


def test_paired_reference_contract_cannot_mismatch_reference_and_quote_lengths():
    from knowledge_cleaner.consultation_rag import apply_consultation_answer_check
    payload = _ref_payload(advice=False)
    evidence = [{"span_id": "b0003:1", "quote": _SOURCE["b0003"]}]
    checked = {"answers": [{"number": 1, "status": "answered", "evidence": evidence}]}
    result = apply_consultation_answer_check(payload, checked, _SOURCE, require_exact_quotes=True)
    assert result.cases[0].reference_advice == [_SOURCE["b0003"]]
    evidence[0].pop("quote")
    with pytest.raises(ValueError, match="结构无效"):
        apply_consultation_answer_check(payload, checked, _SOURCE, require_exact_quotes=True)


def test_named_recommended_list_can_continue_in_next_original_block_without_leaking_next_topic():
    from knowledge_cleaner.consultation_rag import complete_consultation_named_list_continuations
    index="b0003"
    lead="课程入口设置建议：课程介绍页"
    rest="作业提交页（提交本周练习）答疑预约页（申请线上答疑）"
    source={**_SOURCE, index:lead, "b0004":rest, "b0005":"三、其他已完成的事项"}
    payload=_ref_payload(advice=False)
    case=payload["cases"][0]
    del case["evidence_refs"]
    case["evidence"]=[
        {"kind":"background","quote":source["b0001"],"source_block_ids":["b0001"]},
        {"kind":"problem","quote":source["b0002"],"source_block_ids":["b0002"]},
        {"kind":"advice","quote":lead,"source_block_ids":[index]},
    ]
    base=validate_consultation_rag_response(payload, source_blocks=source)
    corrected=complete_consultation_named_list_continuations(base,source)
    assert corrected.cases[0].reference_advice==[lead,rest]
    assert corrected.cases[0].evidence[-1].source_block_ids==["b0004"]
    assert complete_consultation_named_list_continuations(corrected,source)==corrected
    source["b0004"]="上期只有三十人报名"
    assert complete_consultation_named_list_continuations(base,source).cases[0].reference_advice==[lead]




def test_consultation_body_resolves_only_field_and_case_bound_locator():
    from knowledge_cleaner.consultation_rag import (
        ConsultationRagEvidence, _public_consultation_facts, render_case_markdown,
        validate_consultation_rag_response,
    )
    fact = "目前课程每周直播一次。"
    problem = "学员不知道课程结束后的交付边界。"
    evidence = [
        ConsultationRagEvidence(kind="background", quote=fact, source_block_ids=["b0001"]),
        ConsultationRagEvidence(kind="problem", quote=problem, source_block_ids=["b0002"]),
    ]
    spans = {"b0001:1": ("b0001", fact), "b0002:1": ("b0002", problem),
             "b0003:1": ("b0003", fact)}
    assert _public_consultation_facts(
        ["正常的文字描述", "b0001:1", "b0002:1", "b0003:1", "b0099:1"],
        evidence, spans, problem_signal=False,
    ) == ["正常的文字描述", fact]
    assert _public_consultation_facts(
        ["b0001:1", "b0002:1", "正文误带 b0003:1"],
        evidence, spans, problem_signal=True,
    ) == [problem]


def test_consultation_answer_heading_and_renderer_backstop():
    from knowledge_cleaner.consultation_rag import ConsultationRagCase, render_case_markdown
    case = ConsultationRagCase.model_construct(
        primary_problem="怎样把课程交付范围讲清楚",
        relevant_background=["b0004:1", "每周开一次直播课"],
        problem_signals=["b0018:2"],
        reference_advice=["不明确交付范围会造成反复沟通。"],
        retrieval_queries=["怎样明确交付边界"],
    )
    body = render_case_markdown("sample",case)
    assert "## 回答\n- 不明确交付范围会造成反复沟通。" in body
    assert "每周开一次直播课" in body
    assert "b0004:1" not in body and "b0018:2" not in body
    assert "## 回答" not in render_case_markdown("sample",case.model_copy(update={"reference_advice":[]}))



def test_live_consultation_repairs_only_nonverbatim_quote(monkeypatch):
    import json
    from types import SimpleNamespace
    from ai_management.workers.tasks import model_cleaning as worker
    from knowledge_cleaner.consultation_rag import ConsultationAnswerCheckError, consultation_source_spans
    source = _SOURCE
    spans = consultation_source_spans(source)
    payload = _ref_payload()
    advice = next(r["span_id"] for r in payload["cases"][0]["evidence_refs"] if r["kind"] == "advice")
    messages = []
    good = True
    def chat(*args, **kwargs):
        p = json.loads(kwargs["messages_override"][1]["content"])
        messages.append(kwargs["generation"])
        if kwargs["generation"] == 10000:
            return {"answers": [{"number":1,"status":"answered","evidence":[
                {"span_id":advice,"quote":"不是原文中的连续引用"}
            ]}]}, {}
        assert kwargs["generation"] == 30000
        assert list(p["corrections"]) == ["1:0"]
        assert p["corrections"]["1:0"]["source"] == spans[advice][1]
        return {"quotes":{"1:0": spans[advice][1] if good else "擅自补写"}}, {"output_tokens":3}
    monkeypatch.setattr(worker, "_realtime_chat", chat)
    request=PromptRequest("personal_business_consultation","item","a"*64,"匿名案例",source)
    params=dict(client=None,task=SimpleNamespace(model="current"),session=None,ordinal=1,generation=0,item_usage={})
    assert worker._check_live_consultation_answers(request,payload,**params)["cases"][0]["reference_advice"]
    assert messages == [10000, 30000] and params["item_usage"]["output_tokens"] == 3
    good=False
    with pytest.raises(ConsultationAnswerCheckError) as exc:
        worker._check_live_consultation_answers(request,payload,**params)
    assert exc.value.diagnostic_code == "answer_nonverbatim"
