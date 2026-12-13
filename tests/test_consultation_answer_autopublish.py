"""Regression: consultation answers reach Dify without failing on JSON-mode or quote formatting.

Covers the 2026-12-11 YS incident:
1. The targeted quote-correction prompt (generation 30000+N) omitted the word
   ``json`` while ``response_format={"type": "json_object"}`` was enabled,
   causing Bailian to reject with HTTP 400 and the ledger to record a generic
   ``TRANSPORT_UNKNOWN``.
2. Models emitting JSON routinely normalize curly quotes ``“”`` to ``""``,
   ``（）`` to ``()``, or trailing ``；`` to ``。`` even when every substantive
   character is copied consecutively from the cited span.
3. The quote-correction prompt instructs the model to return ``null`` when a
   cited span does not directly answer the question, which previously crashed
   instead of dropping that non-answer span.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from ai_management.model_cleaning import PromptRequest
from ai_management.workers.tasks import model_cleaning as worker
from knowledge_cleaner.consultation_rag import (
    ConsultationAnswerCheckError,
    apply_consultation_answer_check,
    consultation_source_spans,
    locate_verbatim_consultation_quote,
    render_case_markdown,
)
from tests.test_consultation_rag_integration import _SOURCE, _ref_payload


def _advice_span(payload: dict) -> str:
    return next(
        ref["span_id"]
        for ref in payload["cases"][0]["evidence_refs"]
        if ref["kind"] == "advice"
    )


def test_realtime_chat_rejects_prompt_missing_json_keyword_before_send():
    called = False

    class DummyClient:
        def chat_json(self, *_args, **_kwargs):
            nonlocal called
            called = True
            return {}, {}

    request = PromptRequest("personal_business_consultation", "item", "a" * 64, "匿名案例", _SOURCE)
    with pytest.raises(ValueError, match="json"):
        worker._realtime_chat(
            DummyClient(),
            request,
            model="qwen-plus",
            messages_override=[{"role": "system", "content": '只输出：{"quotes":{}}'}],
        )
    assert called is False


def test_quote_correction_passes_real_json_keyword_guard_and_handles_null(monkeypatch):
    source = {
        **_SOURCE,
        "b0003": "顾问建议先验证目标客户的真实需求。",
        "b0004": "本次会议共有三位成员参加记录。",
    }
    spans = consultation_source_spans(source)
    payload = _ref_payload()
    payload["cases"][0]["evidence_refs"].append({"kind": "advice", "span_id": "b0004:1"})
    calls: list[int] = []

    class FakeClient:
        def chat_json(self, messages, *, model="qwen-plus"):
            worker._assert_json_mode_messages(messages)
            user_data = json.loads(messages[1]["content"])
            if "questions" in user_data:
                calls.append(10000)
                return {
                    "answers": [
                        {
                            "number": 1,
                            "status": "answered",
                            "evidence": [
                                {"span_id": "b0003:1", "quote": "模型改写过的首条建议"},
                                {"span_id": "b0004:1", "quote": "模型误抓的非回答句"},
                            ],
                        }
                    ]
                }, {"input_tokens": 10, "output_tokens": 5}
            calls.append(30000)
            assert set(user_data["corrections"]) == {"1:0", "1:1"}
            return {
                "quotes": {
                    "1:0": spans["b0003:1"][1],
                    "1:1": None,
                }
            }, {"input_tokens": 6, "output_tokens": 4}

    monkeypatch.setattr(worker.model_rate_limiter, "acquire", lambda **_kw: 0)
    request = PromptRequest("personal_business_consultation", "item", "a" * 64, "匿名案例", source)
    usage: dict[str, int] = {}
    result = worker._check_live_consultation_answers(
        request,
        payload,
        client=FakeClient(),
        task=SimpleNamespace(model="qwen-plus"),
        session=None,
        ordinal=1,
        generation=0,
        item_usage=usage,
    )
    assert calls == [10000, 30000]
    assert result["cases"][0]["reference_advice"] == ["顾问建议先验证目标客户的真实需求。"]
    assert usage == {"input_tokens": 16, "output_tokens": 9}


def test_punctuation_and_quote_normalization_projects_back_to_exact_source():
    source = {
        **_SOURCE,
        "b0003": "明确社群名称与定位（如“零基础写作指南”），避免含糊表达；每篇公众号文末务必添加广告位。",
    }
    spans = consultation_source_spans(source)
    first_span = "b0003:1"
    assert "“零基础写作指南”" in spans[first_span][1]
    assert spans[first_span][1].endswith("；")

    model_quote = '明确社群名称与定位(如"零基础写作指南"),避免含糊表达。'
    payload = _ref_payload(advice=False)
    checked = {
        "answers": [
            {
                "number": 1,
                "status": "answered",
                "evidence": [{"span_id": first_span, "quote": model_quote}],
            }
        ]
    }
    result = apply_consultation_answer_check(
        payload, checked, source, require_exact_quotes=True
    )
    assert result.cases[0].reference_advice == [
        "明确社群名称与定位（如“零基础写作指南”），避免含糊表达"
    ]
    body = render_case_markdown("c01", result.cases[0])
    assert "## 回答\n- 明确社群名称与定位（如“零基础写作指南”），避免含糊表达" in body
    assert "b0003" not in body


def test_verbatim_locator_still_rejects_ellipsis_paraphrase_and_omitted_negation():
    raw = "顾问不建议立即扩大广告投放。"
    assert locate_verbatim_consultation_quote("顾问不建议...广告投放", raw) is None
    assert locate_verbatim_consultation_quote("顾问建议立即扩大广告投放", raw) is None

    source = {**_SOURCE, "b0003": raw}
    checked = {
        "answers": [
            {
                "number": 1,
                "status": "answered",
                "evidence": [{"span_id": "b0003:1", "quote": "立即扩大广告投放。"}],
            }
        ]
    }
    with pytest.raises(ConsultationAnswerCheckError, match="遗漏否定"):
        apply_consultation_answer_check(
            _ref_payload(advice=False), checked, source, require_exact_quotes=True
        )


def test_explanation_without_action_kept_and_unanswered_not_invented():
    source = {
        **_SOURCE,
        "b0003": "你并不缺内容和行动力，只是在产品设计与价值传递之间缺少闭环。",
    }
    payload = _ref_payload(advice=False)
    checked = {
        "answers": [
            {
                "number": 1,
                "status": "answered",
                "evidence": [
                    {
                        "span_id": "b0003:1",
                        "quote": "你并不缺内容和行动力,只是在产品设计与价值传递之间缺少闭环",
                    }
                ],
            }
        ]
    }
    result = apply_consultation_answer_check(
        payload, checked, source, require_exact_quotes=True
    )
    body = render_case_markdown("c01", result.cases[0])
    assert "## 回答\n- 你并不缺内容和行动力，只是在产品设计与价值传递之间缺少闭环。" in body
    assert "b0003" not in body

    unanswered = apply_consultation_answer_check(
        _ref_payload(advice=False),
        {"answers": [{"number": 1, "status": "unanswered", "evidence": []}]},
        {**_SOURCE, "b0003": "这次只列问题，未讨论下一步。"},
        require_exact_quotes=True,
    )
    assert unanswered.cases[0].reference_advice == []
    assert "## 回答" not in render_case_markdown("c01", unanswered.cases[0])


def test_http_status_error_is_recorded_with_status_code():
    req = httpx.Request("POST", "https://example.invalid/chat/completions")
    resp = httpx.Response(400, request=req)
    exc = RuntimeError("wrapped")
    exc.__cause__ = httpx.HTTPStatusError("bad", request=req, response=resp)
    assert worker._lost_error_code(exc) == "PROVIDER_HTTP_400"
    assert worker._lost_error_code(TimeoutError()) == "TRANSPORT_UNKNOWN"


def _two_case_payload(extra_first_pass_span: str | None = None) -> dict:
    base = _ref_payload()
    c1 = dict(base["cases"][0])
    c1["primary_problem"] = "公众号流量与文末转化入口应该如何优化设计"
    c1["evidence_refs"] = [
        {"kind": "background", "span_id": "b0001:1"},
        {"kind": "problem", "span_id": "b0002:1"},
        {"kind": "advice", "span_id": "b0003:1"},
    ]
    if extra_first_pass_span:
        c1["evidence_refs"].append({"kind": "advice", "span_id": extra_first_pass_span})
    c2 = {
        **c1,
        "primary_problem": "朋友圈每日内容展示节奏与产品触达频次如何安排",
        "retrieval_queries": ["朋友圈每天发什么", "朋友圈产品展示节奏", "朋友圈如何触达客户"],
        "evidence_refs": [
            {"kind": "background", "span_id": "b0001:1"},
            {"kind": "problem", "span_id": "b0002:1"},
            {"kind": "advice", "span_id": "b0004:1"},
        ],
    }
    return {"schema_version": "consultation-rag-v1", "cases": [c1, c2]}


def test_verifier_prompt_forbids_assigning_same_answer_to_multiple_questions():
    from knowledge_cleaner.consultation_rag import consultation_answer_check_prompt

    source = {
        **_SOURCE,
        "b0004": "朋友圈建议每天展示一次产品内容或用户反馈。",
    }
    system, _ = consultation_answer_check_prompt(_two_case_payload(), source)
    assert "多个问题" in system


def test_disjoint_subquotes_in_one_ocr_span_pass_while_overlapping_quotes_conflict():
    ocr_span = "每篇公众号文末务必添加广告位（如加微信）朋友圈展示节奏为每天展示一次产品内容。"
    source = {**_SOURCE, "b0003": ocr_span, "b0004": "这次会议没有其他补充记录事项。"}
    payload = _two_case_payload()
    payload["cases"][1]["evidence_refs"][-1]["span_id"] = "b0003:1"

    disjoint_check = {
        "answers": [
            {
                "number": 1,
                "status": "answered",
                "evidence": [{"span_id": "b0003:1", "quote": "每篇公众号文末务必添加广告位（如加微信）"}],
            },
            {
                "number": 2,
                "status": "answered",
                "evidence": [{"span_id": "b0003:1", "quote": "朋友圈展示节奏为每天展示一次产品内容。"}],
            },
        ]
    }
    result = apply_consultation_answer_check(
        payload, disjoint_check, source, require_exact_quotes=True
    )
    assert result.cases[0].reference_advice == ["每篇公众号文末务必添加广告位（如加微信）"]
    assert result.cases[1].reference_advice == ["朋友圈展示节奏为每天展示一次产品内容。"]

    overlapping_check = {
        "answers": [
            {
                "number": 1,
                "status": "answered",
                "evidence": [{"span_id": "b0003:1", "quote": ocr_span}],
            },
            {
                "number": 2,
                "status": "answered",
                "evidence": [{"span_id": "b0003:1", "quote": "朋友圈展示节奏为每天展示一次产品内容。"}],
            },
        ]
    }
    with pytest.raises(ConsultationAnswerCheckError, match="归给多个"):
        apply_consultation_answer_check(
            payload, overlapping_check, source, require_exact_quotes=True
        )


def test_live_check_resolves_nonverbatim_then_scope_conflict_then_unaccounted_first_pass(
    monkeypatch,
):
    source = {
        **_SOURCE,
        "b0003": "每篇公众号文末务必添加广告位。",
        "b0004": "朋友圈建议每天展示一次产品内容或用户反馈。",
        "b0005": "本次咨询共有三位团队成员旁听记录。",
    }
    payload = _two_case_payload(extra_first_pass_span="b0005:1")
    seen_generations: list[int] = []
    ambiguous_owner = False

    class SequentialFakeClient:
        def chat_json(self, messages, *, model="qwen-plus"):
            worker._assert_json_mode_messages(messages)
            data = json.loads(messages[1]["content"])
            if "questions" in data and "unaccounted" not in data:
                seen_generations.append(10000)
                return {
                    "answers": [
                        {
                            "number": 1,
                            "status": "answered",
                            "evidence": [
                                {"span_id": "b0003:1", "quote": "公众号结尾记得放广告入口"},
                                {"span_id": "b0004:1", "quote": source["b0004"]},
                            ],
                        },
                        {
                            "number": 2,
                            "status": "answered",
                            "evidence": [
                                {"span_id": "b0004:1", "quote": source["b0004"]},
                            ],
                        },
                    ]
                }, {"input_tokens": 10, "output_tokens": 6}
            if "corrections" in data:
                seen_generations.append(30000)
                assert list(data["corrections"]) == ["1:0"]
                return {"quotes": {"1:0": source["b0003"]}}, {"input_tokens": 4, "output_tokens": 3}
            if "conflicts" in data:
                seen_generations.append(50000)
                assert list(data["conflicts"]) == ["b0004:1"]
                return {"owners": {"b0004:1": None if ambiguous_owner else 2}}, {
                    "input_tokens": 5,
                    "output_tokens": 2,
                }
            assert "unaccounted" in data
            seen_generations.append(60000)
            assert list(data["unaccounted"]) == ["b0005:1"]
            return {"decisions": {"b0005:1": None}}, {"input_tokens": 5, "output_tokens": 2}

    monkeypatch.setattr(worker.model_rate_limiter, "acquire", lambda **_kw: 0)
    request = PromptRequest("personal_business_consultation", "item", "a" * 64, "匿名案例", source)
    usage: dict[str, int] = {}
    result = worker._check_live_consultation_answers(
        request,
        payload,
        client=SequentialFakeClient(),
        task=SimpleNamespace(model="qwen-plus"),
        session=None,
        ordinal=1,
        generation=0,
        item_usage=usage,
    )
    assert seen_generations == [10000, 30000, 50000, 60000]
    assert result["cases"][0]["reference_advice"] == [source["b0003"]]
    assert result["cases"][1]["reference_advice"] == [source["b0004"]]
    assert usage == {"input_tokens": 24, "output_tokens": 13}

    seen_generations.clear()
    ambiguous_owner = True
    with pytest.raises(ConsultationAnswerCheckError) as exc_info:
        worker._check_live_consultation_answers(
            request,
            payload,
            client=SequentialFakeClient(),
            task=SimpleNamespace(model="qwen-plus"),
            session=None,
            ordinal=1,
            generation=0,
            item_usage={},
        )
    assert exc_info.value.diagnostic_code == "answer_scope_conflict"


def test_missing_case_evidence_prompt_and_retry_hint_require_problem_ref():
    from ai_management.model_cleaning import _CONSULTATION_SYSTEM_PROMPT
    from ai_management.workers.tasks.model_cleaning import _model_contract_retry_hint

    assert '"kind":"problem","span_id":"b0001:1"' in _CONSULTATION_SYSTEM_PROMPT
    hint = _model_contract_retry_hint(ValueError("咨询案例4缺少background或problem证据"))
    assert '"kind":"problem"' in hint and "evidence_refs" in hint


def test_quote_envelope_recovers_compressed_span_and_relocates_unique_off_by_one_span(
    monkeypatch,
):
    from knowledge_cleaner.consultation_rag import recover_contiguous_quote_envelope

    raw = "建议暂缓高客单产品开发（如千元私教），优先练好低价产品的转化闭环。"
    compressed = "建议暂缓高客单开发，优先练好低价闭环。"
    recovered = recover_contiguous_quote_envelope(compressed, raw)
    assert recovered == raw
    assert recover_contiguous_quote_envelope("擅自补写", raw) is None

    # Also verify unique off-by-one span_id relocation in live check
    source = {
        "b0001": "已经有客户基础。",
        "b0002": "销售表达没有形成稳定转化。",
        "b0003": "二、产品梯度与高客单规划建议说明。",
        "b0004": raw,
    }
    payload = _ref_payload(advice=False)

    class OffByOneAndCompressedClient:
        def chat_json(self, messages, *, model="qwen-plus"):
            worker._assert_json_mode_messages(messages)
            data = json.loads(messages[1]["content"])
            if "questions" in data:
                # Cited b0003:1 by mistake while quoting verbatim from b0004:1
                return {
                    "answers": [
                        {
                            "number": 1,
                            "status": "answered",
                            "evidence": [
                                {"span_id": "b0003:1", "quote": "优先练好低价产品的转化闭环。"}
                            ],
                        }
                    ]
                }, {"input_tokens": 8, "output_tokens": 4}
            raise AssertionError("Should relocate uniquely without extra call")

    monkeypatch.setattr(worker.model_rate_limiter, "acquire", lambda **_kw: 0)
    request = PromptRequest("personal_business_consultation", "item", "a" * 64, "匿名案例", source)
    res = worker._check_live_consultation_answers(
        request,
        payload,
        client=OffByOneAndCompressedClient(),
        task=SimpleNamespace(model="qwen-plus"),
        session=None,
        ordinal=1,
        generation=0,
        item_usage={},
    )
    assert res["cases"][0]["reference_advice"] == ["优先练好低价产品的转化闭环。"]



