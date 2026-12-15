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


def test_detail_signup_is_optional_and_never_weakens_registration_checks():
    import re

    from scripts.ys_response_quality import normalize_detail_signup

    source = """def run(a, query, rewritten):
    if True:
        mode, rule = a.get('mode'), a.get('signup_rule', 'none')
        return rule
"""
    updated = normalize_detail_signup(source)
    assert normalize_detail_signup(updated) == updated
    ns = {"re": re}
    exec(updated, ns)
    run = ns["run"]
    empty = {"mode": "detail", "signup_rule": None}
    assert run(empty, "春季交流会什么时候开始？", "查询时间") == "none"
    for query in (
        "能报名吗？",
        "现在还可以参加吗？",
        "报满了吗？",
        "还有余位吗？",
        "活动时间和名额？",
    ):
        assert run(empty, query, "") is None
    assert run(dict(empty, signup_rule=""), "活动时间和内容是什么？", "") == "none"
    assert run(dict(empty, signup_rule=""), "还能参加吗？", "") == ""
    assert run(empty, "还有吗？", "") is None
    assert run(empty, "这个呢？", "报名截止") is None
    assert run(dict(empty, mode="recent_available"), "开放吗？", "") is None
    assert run(dict(empty, signup_rule="strict"), "查看活动", "") == "strict"
    assert run(dict(empty, signup_rule="bad"), "查看活动", "") == "bad"


SUMMARY_STUB = """
import json
def _extract_json(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return {}

def _as_string(value):
    return str(value or "")

def main(raw_result, target_message_id):
    parsed = _extract_json(raw_result)
    updated_summary = _as_string(parsed.get("updated_summary"))
    if not updated_summary:
        updated_summary = _as_string(raw_result)
    return updated_summary
"""


def summary_node(result="updated_summary"):
    from scripts.ys_response_quality import guard_summary

    nodes = {
        "llm": {"prompt_template": [{"role": "system", "text": "只输出 JSON"}]},
        "summary_normalize": {
            "code": SUMMARY_STUB.replace("return updated_summary", "return " + result)
        },
    }
    guard_summary(nodes)
    before = json.dumps(nodes)
    guard_summary(nodes)
    assert json.dumps(nodes) == before
    ns = {}
    exec(nodes["summary_normalize"]["code"], ns)
    return ns["main"]


@pytest.mark.parametrize(
    "text",
    [
        '{"updated_summary":"出现了""引号","target_message_id":"m1"}',
        '{"updated_summary":"有效内容","target_message_id":"other"}',
        '{"updated_summary":"有效内容"}',
        '{"updated_summary":"  ","target_message_id":"m1"}',
        '{"updated_summary":["列表"],"target_message_id":"m1"}',
        '{"updated_summary":"旧","updated_summary":"新","target_message_id":"m1"}',
        "[]",
    ],
)
def test_summary_does_not_advance_on_invalid_data(text):
    normalize = summary_node()
    with pytest.raises(ValueError, match="invalid summary"):
        normalize(text, "m1")


def test_summary_accepts_only_current_target():
    assert (
        summary_node()('{"updated_summary":"现有目标","target_message_id":"m1"}', "m1")
        == "现有目标"
    )


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_summary_rejects_non_finite_values(token):
    text = '{"updated_summary":"有效","target_message_id":"m1","extra":[' + token + "]}"
    with pytest.raises(ValueError, match="invalid summary"):
        summary_node()(text, "m1")


@pytest.mark.parametrize(("target", "returned"), [("  ", "  "), (1, True), (True, 1)])
def test_summary_requires_string_cursor(target, returned):
    raw = json.dumps({"updated_summary": "内容", "target_message_id": returned})
    with pytest.raises(ValueError, match="invalid summary"):
        summary_node()(raw, target)


def test_summary_leaves_evidence_for_service_validation():
    from types import SimpleNamespace

    from ai_management.workers.tasks.summary import _merge_profile_payload

    evidence = {
        "field": "business_goal",
        "value": "增加复购",
        "evidence_quote": "我的经营目标是增加复购",
        "source_message_id": "m1",
    }
    parsed = {
        "updated_summary": "经营目标",
        "target_message_id": "m2",
        "confirmed_profile_updates": [evidence, dict(evidence, source_message_id="m2")],
    }
    normalize = summary_node("parsed")
    payload = normalize(json.dumps(parsed), "m2")
    assert parsed == payload
    profile = SimpleNamespace(confirmed={}, candidates=[])
    messages = [
        SimpleNamespace(id="m1", role="user", content=evidence["evidence_quote"]),
        SimpleNamespace(id="m2", role="assistant", content=evidence["evidence_quote"]),
    ]
    _merge_profile_payload(profile, payload, messages)
    assert profile.confirmed == {"business_goal": "增加复购"}
    assert len(profile.candidates) == 1
    assert profile.candidates[0]["confirmation_rejected"] is True


@pytest.mark.parametrize(
    ("query", "recall"),
    [
        ("你还记得我的业务目标以及上次活动的名字吗？", True),
        ("能否回顾一下我之前说的预算和安排？", True),
        ("还记得我之前的计划吗？", True),
        ("你记得上周活动的报名时间吗？", False),
        ("回顾我的经营计划，帮我查一下本周能参加的活动", False),
        ("我记得平台有活动，哪天举办？", False),
        ("请基于《记得我的计划》给我写一篇短文", False),
        ("你还记得我的目标吗？顺便查一下真实案例", False),
        ("你还记得我吗？帮我制定计划", False),
        ("你还记得我上次说过的活动什么时候开始吗？", False),
        ("你还记得我的目标吗？本周还有可报的活动吗？", False),
        ("你还记得我提过的活动在哪举办吗？", False),
        ("你还记得我的经营目标吗？这场活动还有名额吗？", False),
        ("你还记得我的目标吗？那场活动的名称和地点是什么？", False),
        ("你还记得我的目标吗？上次活动名称是什么？", True),
        ("你还记得我的预算吗？帮我分析定价", False),
    ],
)
def test_recall_routing_keeps_new_requests_separate(query, recall):
    from scripts.ys_response_quality import distinguish_personal_recall

    stub = """import re
def main(raw, bound=False):
    control = {'bind_task':bound}
    planner_query = raw
    return planner_query
"""
    guarded = distinguish_personal_recall(stub)
    assert distinguish_personal_recall(guarded) == guarded
    ns = {}
    exec(guarded, ns)
    result = ns["main"](query)
    assert result.startswith(query)
    assert ("primary_intent=general" in result) is recall
    if not recall:
        assert result == query
    assert ns["main"](query, True) == query


@pytest.mark.parametrize(
    ("text", "recall"),
    [
        ("你记得我提过的活动名吗？", True),
        ("还记得我的计划吗？上次活动名是什么？", True),
        ("你还记得我的经营目标和上次活动名称吗？", True),
        ("你还记得我的经营目标吗？活动名额还有吗？", False),
        ("活动名额还剩多少？", False),
        ("帮我写一份活动方案", False),
    ],
)
def test_recall_answer_guidance_is_scoped(text, recall):
    from scripts.ys_response_quality import distinguish_personal_recall, guide_recall_answer

    delivery = """def main(ctx, diagnostic=False):
    guidance=""
    if diagnostic:
        guidance="销售诊断"
    return guidance
"""
    planner = """import re
def main(raw):
    control = {"bind_task":False}
    planner_query = raw
    return planner_query
"""
    ns = {}
    exec(distinguish_personal_recall(planner), ns)
    assert (ns["main"](text) != text) == recall
    code = guide_recall_answer(delivery)
    assert guide_recall_answer(code) == code
    exec(code, ns)
    assert ("business_goal" in ns["main"]({"user_latest": text})) == recall
    assert ns["main"]({"user_latest": text}, True) == "销售诊断"
    assert ns["main"]({}) == ""


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("你还记得我的长期经营目标和刚才的活动名称吗？不知道就说不知道。", True),
        ("你还记得我的业务目标吗？", True),
        ("请问你记得我之前的经营目标和上次活动名吗", True),
        ("你记得我的经营目标和预算吗？", False),
        ("你记得我的目标用户是谁吗？", False),
        ("你记得我的目标和活动名额吗？", False),
        ("你记得我的目标吗？帮我写文案", False),
        ("你还记得我的同事的目标吗？", False),
        ("你还记得我们的目标吗？", False),
        ("你还记得我的业务目标以及上次活动的名字吗？", True),
        ("你还记得我的目标吗？上次活动名称是什么？", True),
        ("我想更改我的经营目标", False),
    ],
)
def test_first_turn_recall_uses_only_requested_confirmed_goal(text, expected):
    from scripts.ys_response_quality import first_turn_goal

    profile = '{"business_goal":"增加复购","budget_constraints":"其他资料"}'
    reply = first_turn_goal(text, profile, "", "")
    assert ("增加复购" in reply) == expected
    assert "其他资料" not in reply
    if expected and "活动" in text:
        assert "不知道" in reply
    assert not first_turn_goal(text, profile, "已有摘要", "")
    assert not first_turn_goal(text, profile, "", "已有历史")


@pytest.mark.parametrize(
    "profile",
    [
        None,
        "[]",
        '{"business_goal":["提升复购"]}',
        '{"business_goal":"待定\\n其他"}',
        '{"business_goal":"https://example.org"}',
        '{"business_goal":"<b>不展示</b>"}',
        '{"business_goal":"电话13800000000"}',
    ],
)
def test_missing_or_untrusted_goal_is_not_echoed(profile):
    from scripts.ys_response_quality import first_turn_goal

    assert not first_turn_goal("你还记得我的目标吗？", profile, "", "")


@pytest.mark.parametrize(("n", "shift"), [(117, "+13"), (140, "-10")])
def test_repair_requests_three_lengths_without_changing_acceptance(n, shift):
    from scripts.ys_response_quality import specify_repair_lengths

    stub = """import re
def main(n, rule):
    body = "段" * n
    issues = []
    if "low" in rule and not rule["low"] <= n <= rule["high"]:
        issues.append(f"实测{n}字，要求{rule['low']}至{rule['high']}字")
    return issues
"""
    code = specify_repair_lengths(stub)
    assert specify_repair_lengths(code) == code
    ns = {}
    exec(code, ns)
    req = ns["main"](n, {"low": 125, "high": 135})
    assert "三份" in req[-1] and "130" in req[-1] and shift in req[-1]
    assert all(str(i) in req[-1] for i in (125, 135))
    split = stub.replace(
        'body = "段" * n', 'body = "段" * 31 + chr(10) + "乙" * 62 + chr(10) + "丙" * 42'
    )
    exec(specify_repair_lengths(split), ns)
    plan = ns["main"](135, {"low": 116, "high": 126})
    assert "126字稿各段约29/58/39字" in plan[1]
    assert "121字稿各段约28/55/38字" in plan[1]
    assert "116字稿各段约27/53/36字" in plan[1]
    short = ns["main"](100, {"low": 116, "high": 126, "source_length": 173})
    assert "七份" not in "".join(short)
    assert "+21" in short[-1] and "补回" in short[-1]
    probe = ns["main"](135, {"low": 116, "high": 126, "source_length": 173})
    assert "七份" in probe[-1] and probe[-1].count("相对初稿") == 7
    assert "三份" not in "".join(probe)
    assert "96字稿各段约" in probe[-2]
    assert "实测的初稿" in "".join(probe)
    assert probe[-1].index("121字") < probe[-1].index("106字") < probe[-1].index("126字")
    exec(code, ns)
    assert not ns["main"](125, {"low": 125, "high": 135})
    assert not ns["main"](135, {"low": 125, "high": 135})
    assert ns["main"](119, {"low": 125, "high": 125}) == ["实测119字，要求125至125字"]
    assert len(ns["main"](100, {"low": 125, "high": 135, "exact": 129})) == 1


def test_repair_prompt_prefers_each_drafts_own_target():
    from scripts.ys_response_quality import EDIT, repair_target_prompt

    text = repair_target_prompt(EDIT)
    assert "各自目标" in text
    assert "单稿" in text
    assert repair_target_prompt(text) == text
    with pytest.raises(ValueError):
        repair_target_prompt("未知提示")


def _variant_checker():
    from scripts.ys_response_quality import enable_full_draft_search

    code = """import json,re
def check(text, spec):
    rule=json.loads(spec)
    n=len("".join(text.split()))
    ok = rule["low"] <= n <= rule["high"] and all(k in text for k in rule.get("keep", []))
    return {"accepted":text if ok else "", "repair":"no", "issues":""}
def main(text,spec):
    try:
        payload=json.loads(text)
        variants=payload["drafts"]
    except ValueError:
        variants = []
    for candidate in variants[:3] if isinstance(variants, list) else []:
        if isinstance(candidate, str) and candidate.strip():
            result = check(candidate, spec)
            if result["accepted"]:
                return result
    return {"repair": "no", "issues": "本次修复未满足指定条件", "accepted": ""}
"""
    p = "返回一个 JSON 对象，drafts 字段是最多三个可完整交付的正文字符串，不附解释。只有存在长度区间时才给三种紧凑程度，分别向区间上端、中点、下端靠近。"
    nodes = {
        "last_check": {"code": code},
        "checked_repair": {"prompt_template": [{"role": "system", "text": p}]},
    }
    enable_full_draft_search(nodes)
    snapshot = json.dumps(nodes)
    enable_full_draft_search(nodes)
    assert snapshot == json.dumps(nodes)
    assert "七份" in nodes["checked_repair"]["prompt_template"][0]["text"]
    assert "最多三个" not in nodes["checked_repair"]["prompt_template"][0]["text"]
    ns = {}
    exec(nodes["last_check"]["code"], ns)
    return ns["main"]


@pytest.mark.parametrize(
    ("n", "low", "high", "failed"),
    [(173, 116, 126, [144, 140, 131]), (176, 118, 128, [152, 149, 134])],
)
def test_only_complete_in_range_repair_survives(n, low, high, failed):
    checker = _variant_checker()

    def body(count):
        return "推荐《新书》" + "甲" * (count - 7) + "。"

    def pick(variants, **extra):
        rule = dict(source_length=n, low=low, high=high, keep=["《新书》"], **extra)
        return checker(json.dumps({"drafts": variants}), json.dumps(rule))["accepted"]

    misses = list(map(body, failed))
    assert not pick(misses)
    assert not pick([])
    assert not pick(misses + ["甲" * low])
    assert not pick([body(low - 1), body(high + 1)])
    valid = body((low + high) // 2)
    assert pick(misses + [body(low), valid, body(high)]) == valid
    assert not pick(misses + [valid], count=2)
    assert not pick(misses + [valid], exact=low)
    assert not pick(misses + misses + [None, valid])
    assert not pick(misses + ["甲" * low, {"body": valid}])
    assert pick(misses + misses + [valid]) == valid
    assert pick([body(low)]) == body(low)
    assert not pick(misses + [valid[:-1]])
    assert not pick(misses + ["《新书》" + "甲" * (low - 4)])
    assert not pick(misses + ["《新书》" + "甲" * (low - 5) + "。"] * 2, exact=low - 1)


@pytest.mark.parametrize("size", [0, 20, 500, 5000])
def test_other_requests_retain_existing_repair_limit(size):
    checker = _variant_checker()
    rule = json.dumps({"source_length": size, "low": 116, "high": 126})
    assert not checker(json.dumps({"drafts": [""] * 3 + ["甲" * 120 + "。"]}), rule)["accepted"]


@pytest.mark.parametrize(("n", "uses_seven"), [(79, False), (80, True), (400, True), (401, False)])
def test_short_repair_scope_at_both_boundaries(n, uses_seven):
    from scripts.ys_response_quality import specify_repair_lengths

    low, high = (67 * n + 99) // 100, 73 * n // 100
    stub = """import re
def main(body, rule):
    n=len(body)
    issues=[]
    if "low" in rule and not rule["low"] <= n <= rule["high"]:
        issues.append(f"实测{n}字，要求{rule['low']}至{rule['high']}字")
    return issues
"""
    ns = {}
    exec(specify_repair_lengths(stub), ns)
    rule = {"source_length": n, "low": low, "high": high}
    issues = "".join(ns["main"]("甲" * n, rule))
    assert ("七份" in issues) == uses_seven
    drafts = ["甲" * n] * 3 + ["甲" * (low - 1) + "。"]
    result = _variant_checker()(json.dumps({"drafts": drafts}), json.dumps(rule))
    assert bool(result["accepted"]) == uses_seven
