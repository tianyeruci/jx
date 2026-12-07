import pytest
from pydantic import ValidationError

from knowledge_cleaner.consultation_advice import (
    AdviceSelection,
    advice_messages,
    make_review_fallback,
    missed_directive_blocks,
    verify_advice_selection,
)

DOC = {
    "b0001": "前四个用户的价值是帮助梳理课程交付。",
    "b0002": "顾问建议把公众号广告位放在文末。",
    "b0003": "顾问不建议马上扩大广告投放。",
}


@pytest.mark.parametrize("bad", [
    {"status": "present", "ids": []},
    {"status": "absent", "ids": ["b0002:1"]},
    {"status": "present", "ids": [12]},
    {"status": "present", "ids": ["b0002:1", "b0002:1"]},
    {"status": "absent", "ids": [], "quote": "自行补写"},
])
def test_schema_checks_the_small_reply_without_inventing_missing_advice(bad):
    with pytest.raises(ValidationError):
        AdviceSelection.model_validate(bad)


def test_number_returns_exact_original_and_keeps_negation():
    messages = advice_messages(DOC)
    assert "b0003:1" in messages[1]["content"]
    review = verify_advice_selection({"status": "present", "ids": ["b0003:1"]}, DOC)
    assert review.status == "ready"
    assert review.quotes == (("b0003", "顾问不建议马上扩大广告投放。"),)


def test_known_background_and_unknown_id_are_not_returned_as_advice():
    review = verify_advice_selection(
        {"status": "present", "ids": ["b0001:1", "b0002:1", "non-existent"]}, DOC,
    )
    assert review.status == "repair"
    assert review.quotes == (("b0002", DOC["b0002"]),)
    assert len(review.issues) == 2


def test_contradictory_empty_is_repair_but_actual_no_advice_is_allowed():
    assert verify_advice_selection({"status": "absent", "ids": []}, DOC).status == "repair"
    assert verify_advice_selection({"status": "absent", "ids": []}, {
        "b0001": "这次只记录完成情况，没有讨论任何建议。",
    }).status == "no_advice"
    assert verify_advice_selection({"status": "uncertain", "ids": []}, {}).status == "repair"


def test_fallback_keeps_only_allowed_source_and_cannot_publish():
    result = make_review_fallback(
        {**DOC, "b0004": "某受保护身份"}, selected_blocks=("b0002", "b0004"),
        protected=("某受保护身份",),
    )
    assert result == {
        "status": "review_required", "publishable": False,
        "source_excerpts": [{"block": "b0002", "text": DOC["b0002"]}],
    }



def test_ocr_split_target_inherits_an_explicit_proposed_growth_plan():
    text = (
        "建议制定具体增长指标：微信好友目标：从2000提升至3000人公众号粉丝目标："
        "从1000增长至2000人九块九社群成员目标：年底达到200人"
    )
    blocks = {"b0001": text}
    from knowledge_cleaner.consultation_rag import consultation_source_spans

    spans = consultation_source_spans(blocks)
    tail = next(key for key, (_, value) in spans.items() if value == "年底达到200人")
    review = verify_advice_selection({"status": "present", "ids": [tail]}, blocks)
    assert review.status == "ready"
    assert review.quotes == (("b0001", text),)


def test_scoped_example_preserves_source_instead_of_becoming_standalone_advice():
    text = (
        "服务产品建议明确对应赠品策略与限时优惠策略，如："
        "今日下单赠送课程/PPT/群陪跑服务限定期限内报名享原价减免、群专属福利"
    )
    blocks = {"b0001": text}
    review = verify_advice_selection({"status": "present", "ids": ["b0001:2"]}, blocks)
    assert review.status == "ready"
    assert review.quotes == (("b0001", text),)


def test_no_context_inheritance_from_history_or_other_block():
    historical = {"b0001": "此前已制定具体增长指标与公众号粉丝目标：从1000增长至2000人"}
    stopped = {"b0001": "建议制定具体增长指标和公众号粉丝目标：上月达到200人"}
    cross_block = {"b0001": "建议制定具体增长指标和公众号粉丝目标：", "b0002": "年底达到200人"}
    for blocks, key in ((historical, "b0001:2"), (stopped, "b0001:2"), (cross_block, "b0002:1")):
        review = verify_advice_selection({"status": "present", "ids": [key]}, blocks)
        assert review.status == "repair"
        assert not review.quotes


def test_missing_clear_directive_only_rechecks_its_source_block():
    blocks = {
        "b0001": "每篇公众号文末务必添加广告位。",
        "b0002": "业务已有基础，建议逐步构建产品闭环。",
        "b0003": "此前的顾问建议提高课程价格，当时没有执行。",
        "b0004": "本次没有给出任何建议。",
    }
    assert missed_directive_blocks(blocks, (("b0001", blocks["b0001"]),)) == ("b0002",)
    assert not missed_directive_blocks(blocks, (("b0001", blocks["b0001"]), ("b0002", blocks["b0002"])))
