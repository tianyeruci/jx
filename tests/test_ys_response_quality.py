"""Synthetic edge cases for the YS Dify response transforms."""

import json

import pytest

from scripts.ys_response_quality import _comparison, _question, _replace, improve


def ask(rule, inputs, original=""):
    raw = _question(
        json.dumps({"key_question": original}),
        json.dumps({"user_inputs": inputs}),
        rule,
    )
    return json.loads(raw)["key_question"]


def test_sales_stage_before_service_details():
    rule = {"diagnostic": {"enabled": True}}
    assert "咨询" in ask(rule, ["服务设计", "销量低"], "是否陪跑？")
    assert ask(rule, ["咨询不少，没人付款", "销量低"], "报价后发生了什么？") == "报价后发生了什么？"
    assert not ask(rule, ["有咨询但没人付款"], "是否陪跑？")
    assert "没付款" in ask(rule, ["销售咨询服务怎么设计", "卖不动"], "是否陪跑？")
    assert not ask(rule, ["销量低，不用再问"], "介绍一下产品？")


@pytest.mark.parametrize("prices", [["58", "1,200"], ["1,200", "58"]])
def test_pricing_order_and_unconfirmed_service(prices):
    contract = {"mode": "pricing", "proposal_facts": ["逐份点评练习"]}
    result, steps = _comparison(prices, contract, -1, False, -1)
    assert "先试1,200元" in result and "58元" in result
    assert len(steps) == 3 and "如果" in result
    assert ask(contract, ["选择报价"]).count("？") == 1
    contract["proposal_facts"] = ["不提供单独点评"]
    assert "先试1,200元" not in _comparison(prices, contract, -1, False, -1)[0]


@pytest.mark.parametrize(
    "line", ["未提供逐份点评", "点评需另行付费", "暂未确定是否陪跑", "提供点评需额外收费"]
)
def test_unknown_service_boundary(line):
    text, _ = _comparison(["90", "500"], {"proposal_facts": [line]}, 1, True, 0)
    assert "先试500元" not in text


def test_confirmed_and_unknown_facts_do_not_mix():
    rule = {"mode": "pricing", "facts": ["只发图文。"]}
    assert not ask(rule, ["只发图文。", "选哪档"])
    text, _ = _comparison(["80", "300"], rule, 0, True, 0)
    assert "只发图文" in text and "80元" in text and "300元" in text
    assert "只发图文" not in _comparison(["80", "300"], rule, 0, False, 4)[0]
    assert ask({"mode": "pricing"}, ["选哪档"]).count("？") == 1


def test_fail_closed_for_unknown_graph():
    with pytest.raises(ValueError):
        improve("summary_profile", {})
    with pytest.raises(ValueError):
        _replace("old old", "old", "new")


def test_known_guidance_time_and_no_questions():
    rule = {"mode": "pricing", "facts": ["每人单独辅导30分钟"]}
    assert not ask(rule, ["选哪档"], "每位客户要花多少时间？")
    assert ask(rule, ["选哪档"], "面向谁？") == "面向谁？"
    assert not ask({"mode": "pricing"}, ["不用再向我提任何问题"])


def test_pricing_uses_actual_service_boundary():
    rule = {"mode": "pricing", "proposal_facts": ["线上练习，服务限于指导与作业反馈。"]}
    text, _ = _comparison(["200", "850"], rule, 0, True, 0)
    assert "作业反馈" in text and "逐份" in text and "集中" in text
    assert "单独" in ask(rule, ["如何给训练营定价"])


def test_book_does_not_imply_prior_reading():
    from scripts.ys_response_quality import SOCIAL

    assert "重读" in SOCIAL and "假设" in SOCIAL


@pytest.mark.parametrize(
    "line",
    [
        "现场施工指导",
        "企业管理咨询和线上答疑",
        "仅录播课程，不设作业和答疑",
        "每周集中点评共性问题",
    ],
)
def test_no_unverified_personal_feedback(line):
    text, _ = _comparison(["90", "500"], {"proposal_facts": [line]}, 1, True, 0)
    assert "先试500元" not in text and "作业反馈" not in text


def test_personal_and_collective_steps():
    rule = {"proposal_facts": ["练习时导师按人逐一点评动作", "最后一周集中讨论共性问题"]}
    assert "先试580元" in _comparison(["88", "580"], rule, -1, False, -1)[0]
    rule["proposal_facts"] = ["集中点评学员的共性问题，暂不考虑逐一点评"]
    assert "先试580元" not in _comparison(["88", "580"], rule, -1, False, -1)[0]


def test_sales_no_records():
    from scripts.ys_response_quality import _sales_step

    assert "没有" in _sales_step("导出两周的咨询记录")
    assert "名单" not in _sales_step("导出付款名单")
    assert _sales_step("没有记录就先记。") == "没有记录就先记。"


def test_causal_word_and_copy_anchor():
    from scripts.ys_response_quality import PLAN, _copy, _qualify

    source = "有咨询没付款，说明页可能缺少服务范围"
    assert _qualify(source) == source
    assert "可能意味着" in _qualify("咨询少，说明入口不清晰")
    assert "实际付费人数" in PLAN and "不能用咨询人数" in PLAN
    sample = """    if keep:
    if bare:
    return {
        "request": "本轮要求
只写一个吸引人的新开头，保持原意"""
    assert "或许" in _copy(sample, False)
