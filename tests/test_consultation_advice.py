import pytest
from pydantic import ValidationError

from knowledge_cleaner.consultation_advice import (
    AdviceSelection,
    advice_messages,
    make_review_fallback,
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
