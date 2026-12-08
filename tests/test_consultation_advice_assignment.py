from knowledge_cleaner.consultation_advice_assignment import (
    Assignment,
    IssueRule,
    attach_only,
    check_assignment,
)
from knowledge_cleaner.consultation_rag import _materialize_evidence_refs

Q1 = "公众号文章怎么加广告位？"
Q2 = "朋友圈每天发什么？"
Q3 = "如何设置赠品？"
ORIG = {
    "case2": "# 旧稿\n\n## 核心问题\n内容转化弱\n\n## 常见相似案例问法\n"
             f"- {Q1}\n- {Q2}\n",
    "case3": f"# 旧稿3\n\n## 常见相似案例问法\n- {Q3}\n",
}
RULES = {
    "article": IssueRule("case2", Q1, ("公众号", "文末", "广告位"), ("朋友圈",)),
    "moments": IssueRule("case2", Q2, ("朋友圈", "每天", "产品"), ("公众号",)),
    "offer": IssueRule("case3", Q3, ("赠品", "优惠"), ()),
}
SOURCE = {
    "b0011": "每篇公众号文末务必添加广告位，例如添加微信。朋友圈建议每天发一次产品内容。",
    "b0014": "建议明确赠品策略及限时优惠策略和具体内容，如：今日下单赠送课程资料包。",
}


def test_reversing_same_case_advice_is_not_accepted():
    wrong = [Assignment("article", "b0011:2"), Assignment("moments", "b0011:1")]
    output, unresolved = attach_only(ORIG, RULES, wrong, SOURCE)
    assert output == ORIG
    assert list(unresolved) == wrong


def test_valid_issue_associations_leave_original_text_unchanged():
    right = [Assignment("article", "b0011:1"), Assignment("moments", "b0011:2")]
    output, unresolved = attach_only(ORIG, RULES, right, SOURCE)
    assert not unresolved
    assert list(output) == list(ORIG)
    before, rest = output["case2"].split("## 建议\n")
    new, old_tail = rest.split("## 常见相似案例问法\n")
    assert before + "## 常见相似案例问法\n" + old_tail == ORIG["case2"]
    assert Q1 in new and Q2 in new
    assert output["case3"] == ORIG["case3"]


def test_explicit_example_is_checked_with_intact_lead_in():
    assert check_assignment(RULES["offer"], "b0014:2", SOURCE) == (
        "b0014", SOURCE["b0014"],
    )
    response = _materialize_evidence_refs(
        {"cases": [{"evidence_refs": [{"kind": "advice", "span_id": "b0014:2"}]}]}, SOURCE,
    )
    assert response["cases"][0]["evidence"][0]["quote"] == SOURCE["b0014"]


def test_unbound_and_unknown_source_are_held():
    bad = [Assignment("case-not-in-baseline", "b0011:1"), Assignment("article", "fake")]
    output, unresolved = attach_only(ORIG, RULES, bad, SOURCE)
    assert output == ORIG and list(unresolved) == bad


def test_scoped_label_routes_an_ocr_fragment_without_absorbing_other_channel():
    blocks = {
        "b0001": (
            "每篇公众号文末务必添加广告位（例如添加微信、进社群）朋友圈展示节奏建议为："
            "每天展示一次产品内容或用户反馈每周更新频次可参考："
            "三次引流内容。"
        ),
    }
    rules = {
        "article": IssueRule("case2", Q1, ("公众号", "文末", "广告位"), ("朋友圈",),
                             trim_at=r"朋友圈展示节奏建议为[：:]"),
        "moments": IssueRule("case2", Q2, ("朋友圈", "每天", "产品"), ("公众号",),
                             lead_context=r"朋友圈展示节奏建议为[：:]",
                             trim_at=r"每周更新频次可参考[：:]"),
    }
    right = [Assignment("article", "b0001:1"), Assignment("moments", "b0001:2")]
    after, rejected = attach_only(ORIG, rules, right, blocks)
    assert not rejected
    assert "每天展示一次产品内容或用户反馈" in after["case2"]
    assert "每周更新频次" not in after["case2"]
    swapped = [Assignment("article", "b0001:2"), Assignment("moments", "b0001:1")]
    after, rejected = attach_only(ORIG, rules, swapped, blocks)
    assert after == ORIG and list(rejected) == swapped
