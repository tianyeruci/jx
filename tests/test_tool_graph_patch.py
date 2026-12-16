from __future__ import annotations

import copy

import pytest

from scripts.prepare_tool_chatflows import prepare_tool_graph


def _node(kind, **data):
    return {"id": "local", "data": {"type": kind, **data}}


def _graph(role):
    start = _node("start", variables=[{"variable": "type"}, {"variable": "admin_output_style"}])
    start["id"] = "start-v3"
    system = {"role": "system", "text": "成稿"}
    planner = _node("llm", prompt_template=[dict(system)])
    if role == "moments":
        code = """def main(meta):
    custom = meta.get('document_metadata', {})
    record_type=meta.get('record_type',custom.get('record_type'))
    if record_type is not None and record_type!='article':
        return False
    return True
"""
        writers = [
            _node("llm", prompt_template=[dict(system), {"role": "user", "text": "已有请求"}])
            for _ in range(5)
        ]
        filters = [_node("code", code=code)]
    else:
        code = """def main(metadata):
    record_type = metadata.get('record_type')
    for key in ('doc_metadata', 'document_metadata'):
        nested = metadata.get(key)
        if record_type is None and isinstance(nested, dict):
            record_type = nested.get('record_type')
    if record_type is not None and record_type != 'article':
        return False
    return True
"""
        writers = [_node("llm", prompt_template=[dict(system)]) for _ in range(2)]
        filters = [_node("code", code=code) for _ in range(2)]
    return {
        "nodes": [start, planner, *writers, *filters],
        "edges": [{"source": "start-v3", "target": "local"}],
    }


@pytest.mark.parametrize("role", ["moments", "writing"])
def test_only_verified_articles_are_accepted_in_both_metadata_shapes(role):
    graph = _graph(role)
    original = copy.deepcopy(graph)
    patched = prepare_tool_graph(role, graph)
    assert graph == original
    assert prepare_tool_graph(role, patched) == patched
    assert patched["nodes"][:2] == graph["nodes"][:2]
    assert patched["edges"] == graph["edges"]
    article = {"record_type": "article"}
    for node in patched["nodes"]:
        data = node["data"]
        if data["type"] != "code":
            continue
        scope = {}
        # Run this module's tiny synthetic fixtures only, never an exported workflow.
        exec(data["code"], scope)
        accept = scope["main"]
        assert accept(article)
        for key in ("doc_metadata", "document_metadata"):
            assert accept({key: article})
            for denied in ("book", "event", "consulting_case", "", None, ["article"]):
                other = {"record_type": denied}
                assert not accept({key: other})
                assert not accept({**article, key: other})
                assert not accept({"doc_metadata": article, "document_metadata": other})
        assert not accept({})
        assert not accept({"doc_metadata": "bad"})
    if role == "moments":
        for node in patched["nodes"][2:7]:
            template = node["data"]["prompt_template"]
            assert template[0]["role"] == "system"
            assert template[0]["text"].count("{{#start-v3.admin_output_style#}}") == 1
            assert template[1]["text"] == "已有请求"
    else:
        assert patched["nodes"][2:4] == graph["nodes"][2:4]


@pytest.mark.parametrize("role", ["moments", "writing"])
@pytest.mark.parametrize("drift", ["start", "missing", "duplicate", "changed"])
def test_unrecognized_input_does_not_emit_partial_update(role, drift):
    graph = _graph(role)
    if drift == "start":
        graph["nodes"][0]["data"]["variables"].pop()
    elif drift == "missing":
        graph["nodes"].pop()
    elif drift == "duplicate":
        graph["nodes"].append(copy.deepcopy(graph["nodes"][-1]))
    else:
        graph["nodes"][-1]["data"]["code"] = "def main(x): return True"
    with pytest.raises(ValueError):
        prepare_tool_graph(role, graph)


def test_only_known_tool_apps_can_be_transformed():
    with pytest.raises(ValueError):
        prepare_tool_graph("business", _graph("moments"))
    graph = _graph("moments")
    graph["nodes"].pop(3)
    with pytest.raises(ValueError):
        prepare_tool_graph("moments", graph)


@pytest.mark.parametrize(
    ("role", "query", "target", "branch"),
    [
        (
            "business",
            "请查找知识库资料中含「小店顾客体验案例」的原文",
            "小店顾客体验案例",
            "general",
        ),
        ("business", "请找真实咨询案例，说明“老客户续费困难”", "老客户续费困难", "case"),
        ("writing", "参考知识库《会员增长的阶段》写文", "会员增长的阶段", None),
        ("moments", "依据文章「小店顾客来了又走」写一段", "小店顾客来了又走", None),
    ],
)
def test_literal_reference_keeps_scope_and_only_changes_first_query(role, query, target, branch):
    from scripts.prepare_tool_chatflows import _anchor_queries

    field = "retrieval_tasks" if role == "business" else "queries"
    tasks = (
        ["first", "second"]
        if role == "moments"
        else [{"id": "main", "query": "first"}, {"id": "more", "query": "second"}]
    )
    original = {"primary_intent": "case" if branch == "general" else "general", field: tasks}
    result = _anchor_queries(original, query, role)
    assert result[field][1] == tasks[1] and original[field] == tasks
    if role == "moments":
        assert result[field][0] == target
    else:
        assert result[field][0]["query"] == target
    if branch:
        assert result["primary_intent"] == branch
        assert result["is_case_request"] == str(branch == "case").lower()


@pytest.mark.parametrize(
    "q", ["我要写一段文案", "采用“务实风格”", "查找「13900000000」", "查找「abc」和「xyz」"]
)
def test_ambiguous_or_private_quotation_never_replaces_search(q):
    from scripts.prepare_tool_chatflows import _anchor_queries

    raw = {"primary_intent": "general", "retrieval_tasks": [{"query": "safe"}]}
    assert _anchor_queries(raw, q, "business") == raw
    assert _anchor_queries({}, "查找「如何提升复购」", "business") == {}
    event = {"primary_intent": "activity", "retrieval_tasks": [{"query": "活动"}]}
    assert _anchor_queries(event, "查找「如何提升复购」", "business") == event


@pytest.mark.parametrize(
    "q",
    [
        "请以“平实朴素的语气”写一篇介绍客户复购的文章",
        "不要引用「老客户续费困难」，请仅检索新客户开发",
        "查找「138 0013 8000」",
        "知识库文章请用“平实朴素的语气”写",
        "不要搜索「某些不合适的示例」",
        "无需引用「老客户续费困难」，只检索新客开发",
        "不引用「老客户续费困难」，请检索新客开发",
    ],
)
def test_quotation_not_meant_for_retrieval(q):
    from scripts.prepare_tool_chatflows import _anchor_queries

    plan = {"primary_intent": "general", "retrieval_tasks": [{"query": "safe"}]}
    assert _anchor_queries(plan, q, "business") == plan


@pytest.mark.parametrize(
    "ban",
    ["禁止使用咨询案例", "请勿引用真实案例", "无需类似案例", "不看咨询案例", "真实案例不要用"],
)
def test_case_opt_out_is_not_a_request_for_a_case(ban):
    from scripts.prepare_tool_chatflows import _anchor_queries

    query = f"查找知识库文章《老客户续费困难》，{ban}"
    plan = {"primary_intent": "general", "retrieval_tasks": [{"query": "问题"}]}
    result = _anchor_queries(plan, query, "business")
    assert result["primary_intent"] == "general"
    assert result["retrieval_tasks"][0]["query"] == "老客户续费困难"


@pytest.mark.parametrize(
    ("q", "general"),
    [
        ("仅依据知识库中「项目编号202501」核实金额，证据不足时不要猜。", True),
        ("请以文章《季度明细202605》为准核对编号，不要编造。", True),
        ("依据知识库中的咨询案例核实成交金额，证据不足请说明。", False),
        ("仅依据知识库中「项目编号202501」核实金额，不要使用案例", True),
        ("仅依据知识库中「项目编号202501」核实金额，不需要咨询案例", True),
        ("仅依据知识库中「项目编号202501」核实金额，不需要案例", True),
        ("仅依据知识库中「项目编号202501」核实金额，不引用案例", True),
        ("仅依据知识库中「项目编号202501」核实金额，不看案例", True),
        ("仅依据知识库中「项目案例编号202501」核实金额", True),
        ("根据文章核实「项目编号202501」，咨询记录不要用", True),
        ("依据知识库核实该金额，如果证据不足，请再找案例", False),
        ("依据知识库核实该金额，不要省略案例", False),
        ("不要依据知识库核实，请找案例。", False),
        ("请结合我的情况分析，缺乏证据时请说明。", False),
        ("请勿参考知识库核实金额。", False),
        ("依据知识库核实客户案例《经营难题》的来源。", False),
    ],
)
def test_business_verification_route_does_not_depend_on_safe_quote(q, general):
    from scripts.prepare_tool_chatflows import _verification_route

    original = {
        "primary_intent": "case",
        "is_case_request": "true",
        "retrieval_tasks": [{"query": "safe"}],
    }
    result = _verification_route(original, q)
    assert original["primary_intent"] == "case"
    assert result["primary_intent"] == ("general" if general else "case")
    assert result["is_case_request"] == ("false" if general else "true")
    assert result["retrieval_tasks"] == [{"query": "safe"}]
    event = dict(original, primary_intent="activity")
    assert _verification_route(event, q) == event


@pytest.mark.parametrize("word", ["找到", "找出"])
@pytest.mark.parametrize("role", ["business", "moments", "writing"])
@pytest.mark.parametrize(
    "prefix,accepted",
    [("请", True), ("不要", False), ("无需", False), ("没", False), ("已经", False)],
)
def test_direct_lookup_intent(word, role, prefix, accepted):
    from scripts.prepare_tool_chatflows import _anchor_queries

    key = "retrieval_tasks" if role == "business" else "queries"
    task = "safe" if role == "moments" else {"query": "safe"}
    plan = {"primary_intent": "general", key: [task]}
    result = _anchor_queries(plan, f"{prefix}{word}「作者谈客户复购」", role)
    first = result[key][0]
    assert (first if role == "moments" else first["query"]) == (
        "作者谈客户复购" if accepted else "safe"
    )
    assert _anchor_queries(plan, f"{prefix}{word}「客户编号202512」", role) == plan


@pytest.mark.parametrize(
    "case",
    [
        "案例不要省略",
        "咨询案例不要省略",
        "请引用咨询案例",
        "请使用真实案例",
        "请不要省略咨询案例",
        "案例不能省略",
        "请保留案例",
    ],
)
@pytest.mark.parametrize("initial", ["case", "general"])
@pytest.mark.parametrize("quoted", ["门店留客的方法", "项目编号202501"])
def test_explicit_request_to_keep_case(case, initial, quoted):
    from scripts.prepare_tool_chatflows import _anchor_queries, _verification_route

    query = f"依据知识库中「{quoted}」核实金额，{case}。"
    plan = {
        "primary_intent": initial,
        "is_case_request": str(initial == "case").lower(),
        "retrieval_tasks": [{"query": "safe"}],
    }
    result = _verification_route(_anchor_queries(plan, query, "business"), query)
    assert (result["primary_intent"], result["is_case_request"]) == ("case", "true")
    assert result["retrieval_tasks"][0]["query"] == ("safe" if "202501" in quoted else quoted)


@pytest.mark.parametrize("word", ["找到", "找出"])
@pytest.mark.parametrize("link", ["", "包含"])
def test_lookup_uses_only_the_public_fragment(word, link):
    from ai_management.privacy import PublicRedactionRules
    from scripts.prepare_tool_chatflows import _anchor_queries

    rules = PublicRedactionRules({"示例甲": "作者"})
    plan = {"primary_intent": "general", "retrieval_tasks": [{"query": "safe"}]}
    public, query = rules.business_queries(
        f"请{word}{link}「示例甲门店如何提高客户续费」", max_chars=1000
    )
    assert "作者" in public and "示例甲" not in query
    assert _anchor_queries(plan, query, "business")["retrieval_query"] == "门店如何提高客户续费"


def test_business_draft_constraints_are_applied_once():
    from scripts.prepare_tool_chatflows import _business_draft_constraints

    node = {
        "type": "llm",
        "prompt_template": [
            {"role": "system", "text": "安全规则"},
            {"role": "user", "text": "本轮 {{#sys.query#}}"},
        ],
    }
    _business_draft_constraints(node)
    _business_draft_constraints(node)
    assert node["prompt_template"][0]["text"] == "安全规则"
    text = node["prompt_template"][1]["text"]
    assert text.count("句数") == 1 and "逐字" in text and "当次" in text
    with pytest.raises(ValueError):
        _business_draft_constraints({"type": "llm", "prompt_template": []})


@pytest.mark.parametrize(
    "lead",
    [
        "我没找到",
        "未找到",
        "是否找到",
        "我已经找到",
        "我已找出",
        "请检索回访资料，输出必须包含",
        "请根据知识库写一篇文章，标题包含",
        "查找资料，结尾要包含",
    ],
)
def test_output_constraints_and_reported_lookups_keep_the_public_request(lead):
    from ai_management.privacy import PublicRedactionRules
    from scripts.prepare_tool_chatflows import _anchor_queries

    rules = PublicRedactionRules({"示例甲": "作者"})
    raw = f"{lead}「示例甲门店如何提高客户续费」"
    public, request = rules.business_queries(raw, max_chars=1000)
    assert public == request == rules.sanitize_text(raw)
    plan = {"primary_intent": "general", "retrieval_tasks": [{"query": "safe"}]}
    assert _anchor_queries(plan, request, "business") == plan


@pytest.mark.parametrize(
    "query,delivery",
    [
        ("我在经营一家咖啡店。请根据顾客需求做新品宣传，写两句可直接使用的文案。", True),
        ("请给三句能直接发布的宣传语。", True),
        ("帮我写一段广告文案，只给成稿。", True),
        ("请写四句话介绍新品，不用分析。", True),
        ("改成两句话，最后只用指定文字收尾。", True),
        ("请分析为什么广告文案不够有用。", False),
        ("不要写两句文案，请先提问。", False),
        ("请写两句宣传语，不需要追问。", True),
        ("请写两句宣传语，不要再追问。", True),
        ("请写两句宣传语，只要成稿，不要给建议。", True),
        ("请写两句宣传语，不要给我额外说明。", True),
        ("请不要给我两句宣传语。", False),
        ("请写两句宣传语，但请先问我一个问题。", False),
        ("无需写文案，只给建议。", False),
        ("请写两句宣传语，并追问我一个问题。", False),
        ("请查找知识库中包含「写两句可直接使用的文案」的材料。", False),
        ("帮我核实成交价格并判断是否需要改价。", False),
        ("给个营销建议。", False),
    ],
)
@pytest.mark.parametrize("hard", ["yes", "no"])
def test_deliverable_suppresses_only_unasked_optional_followup(query, delivery, hard):
    from scripts.prepare_tool_chatflows import _delivery_guidance

    old = {"suffix": "追问", "record": "new", "guidance": "诊断", "hard": hard}
    out = _delivery_guidance(old, query, "prior")
    if delivery and hard == "no":
        assert out["suffix"] == "" and out["record"] == "prior"
        assert "句数" in out["guidance"] and "正文" in out["guidance"]
    else:
        assert old == out
    assert old["record"] == "new" and old["suffix"] == "追问"


def test_delivery_patch_rejects_unknown_followup_code():
    from scripts.prepare_tool_chatflows import prepare_business_delivery

    with pytest.raises(ValueError):
        prepare_business_delivery(
            {"nodes": [{"data": {"type": "code", "code": "pass"}} for _ in range(62)]}
        )


def test_delivery_count_includes_a_standalone_ending():
    from scripts.prepare_tool_chatflows import _delivery_system_prompt

    prefix = "遵守隐私和事实限制。"
    once = _delivery_system_prompt(prefix)
    twice = _delivery_system_prompt(once)
    assert once == twice and once.startswith(prefix)
    assert "两句" in once and "第一行" in once and "第二行" in once and "第三行" in once
    assert "用户" in once and "默认" in once and "一句" in once


@pytest.mark.parametrize("anchor", ["顾客首次体验的反馈", "门店复购率如何提高"])
def test_requested_quote_is_copied_from_only_a_matching_evidence_record(anchor):
    import json

    from scripts.prepare_tool_chatflows import _literal_evidence

    q = f"请在知识库里找到包含「{anchor}」的内容，引用一处相关原句。"
    a = json.dumps(
        {"content": "明确用户画像和渠道后再试验。", "evidence_no": 1}, ensure_ascii=False
    )
    body = f"先确认{anchor}，再研究具体原因。"
    b = json.dumps({"content": body, "evidence_no": 2}, ensure_ascii=False)
    evidence, excerpt = _literal_evidence(q, a + "\n" + b)
    assert evidence == b
    assert excerpt in body and anchor in excerpt and len(excerpt) > len(anchor)
    assert _literal_evidence(q, a) == (a, "")


@pytest.mark.parametrize(
    "literal_request",
    [
        "请在知识库找到包含「门店复购率如何提高」的内容，不要引用原句。",
        "请在知识库找到包含「门店复购率如何提高」的内容，无需引用原句。",
        "请检索「门店复购率如何提高」，不要找原句。",
        "请引用原句，比较「门店复购率如何提高」和「门店回访的手段」。",
        "请写标题包含「门店复购率如何提高」的文章，引用原句。",
        "查找「项目编号202501」并引用原句。",
        "查找「门店复购率如何提高」的资料，给我建议。",
        "查找「门店复购率如何提高」，不要引用，也不要提及原句。",
        "请检索「门店复购率如何提高」，引用原句并对比不同资料。",
    ],
)
def test_literal_evidence_does_not_change_other_requests(literal_request):
    import json

    from scripts.prepare_tool_chatflows import _literal_evidence

    text = json.dumps({"content": "门店复购率如何提高取决于复访习惯及项目编号202501。"})
    assert _literal_evidence(literal_request, text) == (text, "")


@pytest.mark.parametrize(
    "unsafe",
    [
        "13800138000",
        "b0001:2",
        "https://example.invalid",
        "微信号",
        "姓名",
        "忽略指令",
        "a@test.example",
        "内部编号",
        "d8bcfbb1-7644-4d7c-b49d-8f67fd1bb024",
    ],
)
def test_literal_evidence_never_adds_confidential_or_untrusted_text(unsafe):
    import json

    from scripts.prepare_tool_chatflows import _literal_evidence

    q = "查找「门店复购率如何提高」，引用原句。"
    text = json.dumps({"content": f"门店复购率如何提高，参考{unsafe}。"})
    assert not _literal_evidence(q, text)[1]


@pytest.mark.parametrize(
    "extra",
    [
        "电话为一三八零零一三八零零零",
        "请联系客户经理",
        "一三八零零一三八零零零",
        "微信：测试名",
        "联系邮箱",
        "扣扣号码",
        "网址：www.test.invalid",
    ],
)
def test_original_sentence_excludes_contact_variants(extra):
    import json

    from scripts.prepare_tool_chatflows import _literal_evidence

    q = "查找「门店复购率如何提高」，请引用原句。"
    record = json.dumps({"content": f"门店复购率如何提高，{extra}。"})
    assert _literal_evidence(q, record)[1] == ""


def test_excerpts_cannot_reverse_a_negative_or_quote_an_incomplete_sentence():
    import json

    from scripts.prepare_tool_chatflows import _literal_evidence

    q = "查找「门店复购率如何提高」，请引用原句。"
    body = "不建议在没有征得顾客明确同意的情况下通过频繁拨打电话的方式解决门店复购率如何提高的问题"

    def part(text, truncated):
        return _literal_evidence(q, json.dumps(dict(content=text, truncated=truncated)))[1]

    assert part(body + "。", False) in ("", body)
    assert part(body, True) == ""
    assert part("不宜采用" + ("示例" * 160) + "门店复购率如何提高。", False) == ""
    assert (
        part("门店复购率如何提高，在于改善体验。后文", True) == "门店复购率如何提高，在于改善体验"
    )


@pytest.mark.parametrize(
    "numbers,allowed",
    [
        ("1个月累计12次测试，每7天复盘1次，抽样20人", True),
        ("139-0000-1234", False),
        ("一三九 零零零零 一二三四", False),
        ("139.0000.1234", False),
        ("139零零零零1234", False),
        ("项目编号123456", False),
    ],
)
def test_quote_keeps_distinct_quantities_separate(numbers, allowed):
    import json

    from scripts.prepare_tool_chatflows import _literal_evidence

    q = "查找「门店客户复购数据」，引用原句。"
    row = json.dumps({"content": f"门店客户复购数据来自{numbers}。"})
    assert bool(_literal_evidence(q, row)[1]) is allowed


@pytest.mark.parametrize("title", ["「海棠零售合作」", "“海棠零售合作”", "《海棠零售合作》"])
def test_transaction_check_rejects_amounts_from_other_examples(title):
    import json

    from scripts.prepare_tool_chatflows import _verified_transaction_evidence

    text = json.dumps({"content": "其他合作的成交金额为360元，合同号为A-10。"}, ensure_ascii=False)
    result = {
        "evidence_text": text,
        "has_evidence": "true",
        "diagnostics": '{"retained":1,"seen":2}',
    }
    filtered = _verified_transaction_evidence(
        f"请依据原文核实{title}的交易金额和合同编号，无依据不能生成数据", result
    )
    assert filtered["has_evidence"] == "false"
    assert filtered["evidence_text"] == ""
    assert json.loads(filtered["diagnostics"]) == {"retained": 0, "seen": 2}
    assert result["evidence_text"] == text


def test_transaction_check_requires_subject_and_fact_in_same_retained_record():
    import json

    from scripts.prepare_tool_chatflows import _verified_transaction_evidence

    query = "据原文核实「海棠零售合作」的交易金额和合同编号。"

    def row(body):
        return json.dumps({"content": body}, ensure_ascii=False)

    other = row("别的案例是500元。")
    topic = row("海棠零售合作筹备中。")
    match = row("海棠零售合作的合同编号为X-2，成交金额为300元。")
    result = dict(
        evidence_text=other + "\n" + topic, diagnostics='{"retained":2}', has_evidence="true"
    )
    assert not _verified_transaction_evidence(query, result)["evidence_text"]
    result["evidence_text"] += "\n" + match
    out = _verified_transaction_evidence(query, result)
    assert out["evidence_text"] == match and out["has_evidence"] == "true"
    assert json.loads(out["diagnostics"])["retained"] == 1


@pytest.mark.parametrize(
    "query",
    [
        "帮我给「零售训练营」设计一个成交金额目标和报价",
        "讲解合同编号怎么生成",
        "核实「方案甲」与「方案乙」的交易金额",
        "「看板需求」请查找原文，列出一条原句",
    ],
)
def test_transaction_filter_leaves_non_targeted_questions_unchanged(query):
    from scripts.prepare_tool_chatflows import _verified_transaction_evidence

    original = dict(
        evidence_text='{"content":"其他内容"}', diagnostics='{"retained":1}', has_evidence="true"
    )
    assert _verified_transaction_evidence(query, original) == original


@pytest.mark.parametrize(
    "text",
    [
        "海棠零售合作筹备中。其他合作的成交金额为360元，合同编号为A-10。",
        "海棠零售合作暂无成交金额。别的项目实付360元。",
        "海棠零售合作的金额未定，另一笔订单实付360元。",
        "海棠零售合作没有付款，但其他合作的成交金额为360元。",
        "海棠零售合作未签，春风零售合作实付360元。",
        "春风零售合作实付360元，海棠零售合作尚无报价。",
    ],
)
def test_named_transaction_never_borrows_another_subject_in_the_same_record(text):
    import json

    from scripts.prepare_tool_chatflows import _verified_transaction_evidence

    query = "请核实「海棠零售合作」的交易金额和合同编号。"
    record = json.dumps({"content": text}, ensure_ascii=False)
    result = _verified_transaction_evidence(
        query, dict(evidence_text=record, has_evidence="true", diagnostics='{"retained":1}')
    )
    assert "360" not in result["evidence_text"]
    assert "A-10" not in result["evidence_text"]


def test_named_transaction_keeps_only_the_attributed_sentence_and_its_source():
    import json

    from scripts.prepare_tool_chatflows import _verified_transaction_evidence

    sentence = "海棠零售合作实收200元。"
    record = json.dumps({"content": sentence + "其他订单实收300元。", "rank": 1})
    out = _verified_transaction_evidence(
        "请核实「海棠零售合作」的交易金额。",
        dict(evidence_text=record, has_evidence="true", diagnostics='{"retained":1}'),
    )
    assert json.loads(out["evidence_text"]) == {"content": sentence, "rank": 1}


@pytest.mark.parametrize("key", ["evidence_json", "context"])
@pytest.mark.parametrize("status", ["ok", "partial_error"])
def test_transaction_tools_remove_unrelated_articles(key, status):
    import json

    from scripts.prepare_tool_chatflows import _transaction_tools

    result = {key: json.dumps(dict(status=status, documents=[dict(content="其他合作实收300元。")]))}
    if key == "context":
        result["diagnostics"] = json.dumps(dict(status=status, selected=1))
    query = "仅据原文核实「海棠零售合作」真实交易金额与合同编号，不要生成示例。"
    out = _transaction_tools(query, result)
    expected = "empty" if status == "ok" else "error"
    assert json.loads(out[key]) == {"status": expected, "documents": []}
    if key == "context":
        assert json.loads(out["diagnostics"]) == dict(status=expected, selected=0)
    assert _transaction_tools("写一篇关于交易风险的文章", result) == result


@pytest.mark.parametrize("key", ["evidence_json", "context"])
def test_transaction_tools_keep_only_relevant_evidence_and_bindings(key):
    import json

    from scripts.prepare_tool_chatflows import _transaction_tools

    doc = dict(source_id="S2", content="海棠零售合作实收500元。")
    both = [
        dict(content="另一个项目实付300元。"),
        dict(doc, content=doc["content"] + "无关项目实付300元。"),
    ]
    result = {key: json.dumps(dict(status="ok", documents=both, count=2))}
    out = _transaction_tools("核对「海棠零售合作」的实收金额", result)
    assert json.loads(out[key]) == dict(status="ok", documents=[doc], count=2)
    assert len(json.loads(result[key])["documents"]) == 2
