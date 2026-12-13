"""Synthetic regression cases for evidence intervals and topic ownership."""

import json
from types import SimpleNamespace

import pytest

from ai_management.model_cleaning import PromptRequest
from ai_management.workers.tasks import model_cleaning as worker
from knowledge_cleaner import consultation_rag as rag

Q = "体验活动怎样安排场次与报名奖励？"
A = "建议分上午和下午安排体验。"
B = "另建议新报名的家庭可以领取体验卡："
EX = "周日到店的顾客赠送材料包。"


def case(q, question, answer):
    return dict(
        primary_problem=q,
        problem_category="其他商业问题",
        case_stage="不明确",
        retrieval_queries=["如何设计体验活动", "怎样设计课程安排", "报名怎样安排"],
        evidence_refs=[{"kind": "problem", "span_id": question}]
        + [{"kind": "advice", "span_id": sid} for sid in answer],
    )


@pytest.mark.parametrize(
    "problem,partial", [(False, False), (False, True), (True, False), (True, True)]
)
def test_partial_quote_and_problem_evidence_do_not_hide_other_answers(problem, partial):
    blocks = {"b0001": A[:-1] + "，" + B}
    ev = []
    if problem:
        ev.append(dict(kind="problem", quote=blocks["b0001"], source_block_ids=["b0001"]))
    if partial:
        ev.append(dict(kind="advice", quote=A[:-1], source_block_ids=["b0001"]))
    assert rag.uncovered_answer_spans(blocks, {"cases": [{"evidence": ev}]}) == ["b0001:1"]


def test_unlabelled_swapped_answers_fail():
    q2 = "老会员续约的通知时间怎么安排？"
    bs = {"b0001": Q, "b0002": A, "b0003": q2, "b0004": "建议到期之前两周进行电话回访。"}
    with pytest.raises(ValueError, match="归属|另一个"):
        rag.validate_consultation_rag_response(
            {"cases": [case(Q, "b0001:1", ["b0004:1"]), case(q2, "b0003:1", ["b0002:1"])]},
            source_blocks=bs,
        )


def test_closing_does_not_become_topic_and_inventory_not_advice():
    from knowledge_cleaner.consultation_outline import make_outline

    bs = {
        "b0001": "一、体验课活动设计",
        "b0002": "现有产品：",
        "b0003": "普通班，周末班。建议增加试听名额。",
        "b0004": "二、社群运营方式",
        "b0005": "建议每周组织一次交流活动。",
        "b0006": "三、总结与寄语",
        "b0007": "建议下一阶段集中改善社群互动体验。",
    }
    o = make_outline(bs)
    assert len(o) == 2 and "b0007:1" in o[1].sources
    assert "普通班" not in "".join(o[0].sources.values())
    bs["b0007"] = "如何规划明年的业务收入目标？"
    assert len(make_outline(bs)) == 3


@pytest.mark.parametrize("outcome", ["null", "error", "ok", "missing"])
def test_backfill_preserves_context_and_rechecks(monkeypatch, outcome):
    bs = {"b0001": Q, "b0002": A, "b0003": B, "b0004": EX}
    v = rag.validate_consultation_rag_response(
        {"cases": [case(Q, "b0001:1", ["b0002:1"])]}, source_blocks=bs
    )
    calls = []

    def fake(*args, **kwargs):
        data = json.loads(kwargs["messages_override"][1]["content"])
        calls.append(data)
        if outcome == "error":
            raise ValueError
        dec = {"b0003:1": {"number": 1, "quote": B}} if outcome == "ok" else {"b0003:1": None}
        return {"decisions": {} if outcome == "missing" else dec}, {}

    monkeypatch.setattr(worker, "_realtime_chat", fake)
    warns = []
    result = worker._backfill_uncovered_consultation_answers(
        v,
        PromptRequest("personal_business_consultation", "i", "a" * 64, "合成", bs),
        client=None,
        task=SimpleNamespace(model="offline"),
        session=None,
        ordinal=1,
        generation=0,
        item_usage={},
        coverage_warnings=warns,
    )
    assert calls and "context" in calls[0] and EX in str(calls[0]["context"])
    assert (B in result["cases"][0]["reference_advice"]) == (outcome == "ok")
    assert ("b0003:1" in warns) == (outcome != "ok")


def test_multiline_headings_embedded_closing_and_unanswered():
    from knowledge_cleaner.consultation_outline import assemble, make_outline

    blocks = {
        "b0001": "一、体验课的报名奖励如何安排？\n顾问建议在周末开放预约。",
        "b0002": "二、何时开始接受异地报名？\n本次未回答此问题。",
        "b0003": "三、讲义改版如何收集意见？\n建议请学员填写匿名反馈。",
        "b0004": "四、顾问寄语与行动建议\n建议每周整理一次意见。\n相信自己，加油！",
    }
    parts = make_outline(blocks)
    assert len(parts) == 3 and not parts[1].sources
    result = assemble(
        parts,
        {},
        {"answers": [{"number": i, "ids": list(p.explicit)} for i, p in enumerate(parts, 1)]},
        blocks,
    )
    assert [len(c.reference_advice) for c in result.cases] == [1, 0, 2]
    assert result.cases[-1].reference_advice[-1] == "建议每周整理一次意见。"


def test_protocol_literal_is_not_a_person_but_case_content_stays_protected():
    blocks = {"b0001": Q, "b0002": A}
    result = {"cases": [case(Q, "b0001:1", ["b0002:1"])]}
    assert rag.validate_consultation_rag_response(
        result, source_blocks=blocks, sensitive_tokens=("consultation",)
    ).cases
    with pytest.raises(ValueError, match="受保护身份"):
        rag.validate_consultation_rag_response(
            result, source_blocks=blocks, sensitive_tokens=("上午",)
        )


def test_scope_inventory_and_absence():
    from knowledge_cleaner.consultation_outline import assemble, make_outline

    bs = {
        "b0001": "一、体验课报名",
        "b0002": "现有产品：",
        "b0003": "普通班和周末班针对新生体验，建议周末接受报名。",
        "b0004": "二、门店续租",
        "b0005": "学员要求老师尽快答复。当前情况不明。本次未回答此问题。",
    }
    parts = make_outline(bs)
    assert list(parts[0].sources.values()) == ["针对新生体验，建议周末接受报名。"]
    assert not parts[1].sources
    bs["b0005"] = "没有给出成本金额，但顾问建议提前确定续租年限。"
    parts = make_outline(bs)
    check = {"answers": [{"number": i, "ids": []} for i in [1, 2]]}
    assert assemble(parts, {}, check, bs).cases[1].reference_advice == [
        "顾问建议提前确定续租年限。"
    ]


def test_closing_belongs_to_matching_topic():
    from knowledge_cleaner.consultation_outline import make_outline

    bs = {
        "b0001": "一、体验课报名",
        "b0002": "建议安排电话预约。",
        "b0003": "二、门店续租",
        "b0004": "目前已有十家门店。",
        "b0005": "三、总结",
        "b0006": "建议体验课报名后发送签到码。",
    }
    o = make_outline(bs)
    assert "b0006:1" in o[0].sources and not o[1].sources
    assert not make_outline({"b0000": "顾问建议提前落实发票。", **bs})
    assert not make_outline(dict(bs, b0001="一、基本背景"))


def test_remaining_details_without_a_cue():
    a = "顾问建议在周末开放预约"
    assert rag.uncovered_answer_spans(
        {"b0001": a + "，报名截止周日。"},
        {"cases": [{"evidence": [dict(kind="advice", quote=a, source_block_ids=["b0001"])]}]},
    ) == ["b0001:1"]


@pytest.mark.parametrize("subject", ["体验课报名", "报名"])
def test_numbered_summary_keeps_original_owner_after_validation(subject):
    from knowledge_cleaner.consultation_outline import assemble, make_outline

    bs = {
        "b0001": "一、体验课报名应提前多久开始？",
        "b0002": "顾问建议提前发放报名表。",
        "b0003": "二、门店续租应该如何操作？",
        "b0004": "目前已有十家门店。",
        "b0005": "三、总结",
        "b0006": f"建议{subject}后发送签到码。",
    }
    parts = make_outline(bs)
    result = assemble(parts, {}, {"answers": [{"number": i, "ids": []} for i in [1, 2]]}, bs)
    assert result.cases[0].reference_advice == [bs["b0002"], bs["b0006"]]
    assert not result.cases[1].reference_advice
    assert not make_outline(dict(bs, b0001="一、背景资料"))


def test_incidental_shared_words_in_closing_are_not_explicit_subjects():
    from knowledge_cleaner.consultation_outline import make_outline

    blocks = {
        "b0001": "一、课程的设计方案",
        "b0002": "顾问建议调整课程难度。",
        "b0003": "二、活动的举办频率",
        "b0004": "顾问建议定期组织活动。",
        "b0005": "三、个人成长方向",
        "b0006": "顾问指出需要积累实战经验。",
        "b0007": "四、总结与寄语",
        "b0008": "顾问指出课程、活动都只是实践方式，关键在于逐步积累经验。",
    }
    sections = make_outline(blocks)
    assert len(sections) == 3 and "b0008:1" in sections[2].sources


def test_out_of_vocabulary_metadata_does_not_discard_verified_quotes():
    from knowledge_cleaner.consultation_outline import assemble, make_outline

    bs = {
        "b0001": "一、体验活动怎样安排场次与报名奖励？",
        "b0002": A,
        "b0003": "二、如何收集讲义修改意见？",
        "b0004": "顾问建议定期开展问卷调查。",
    }
    bad = case(Q, "b0001:1", ["b0002:1"])
    bad.update(problem_category="未定义的类别", case_stage="未知阶段")
    check = {"answers": [{"number": i, "ids": []} for i in [1, 2]]}
    result = assemble(make_outline(bs), {"cases": [bad]}, check, bs)
    assert result.cases[0].reference_advice == [A]
    assert result.cases[0].problem_category == "其他商业问题"
    assert result.cases[0].case_stage == "不明确"
    bad.update(problem_category="定价与销售", case_stage="从0到1探索")
    valid = assemble(make_outline(bs), {"cases": [bad]}, check, bs)
    assert valid.cases[0].problem_category == "定价与销售"
    assert valid.cases[0].case_stage == "从0到1探索"
