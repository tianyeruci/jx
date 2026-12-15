"""Pure transformations for the YS Dify exports. No network or app credentials."""

import inspect
import json
import re


def _question(context, task_state, contract):
    if contract.get("mode") != "pricing" and not (contract.get("diagnostic") or {}).get("enabled"):
        return context
    ctx = json.loads(context or "{}")
    requests = json.loads(task_state or "{}").get("user_inputs") or []
    latest = str(ctx.get("user_latest") or (requests[-1] if requests else ""))
    if re.search(r"(?:不(?:需要|要|必|用)|别|无需|禁止|勿)[^。！？\n]{0,14}(?:问|确认)", latest):
        ctx["key_question"] = ""
    elif (contract.get("diagnostic") or {}).get("enabled"):
        # Only the short, ambiguous sales diagnosis path. Keep known sales evidence.
        past = "\n".join([*map(str, requests), latest])
        evidence = re.search(
            r"(?:没人|很少|没有人?|有人|无人|几乎没|很少人|[0-9]+人?)(?:来|问过|主动)?(?:咨询|问价|看到|浏览|付款|下单)"
            r"|(?:浏览|访问|曝光|咨询|问价|付款|支付|下单|成交|转化)(?:人数|量|率|的)?(?:只有|为|有|了|约|很|太|几乎)?(?:不少|多|少|低|高|不够|没有|[0-9]+|零)"
            r"|(?:不|没|未)(?:愿意)?(?:付款|支付|下单|成交)",
            past,
        )
        if not evidence:
            ctx.update(
                gap_key="sales_stage",
                key_question="目前主要卡在哪一步，是很少有人咨询，还是有人咨询却没付款？",
            )
        elif ctx.get("gap_key") in ("sales_stage", "delivery_model") or re.search(
            r"陪跑|反馈|交付方式|标准化|指导|录播|有人咨询|是否有咨询",
            ctx.get("key_question") or "",
        ):
            ctx["key_question"] = ""
    elif contract.get("mode") == "pricing" and not contract.get("facts"):
        if contract.get("proposal_facts"):
            ctx.update(
                gap_key="delivery_model",
                key_question="上一版的服务设想中，你打算给每位学员留多少时间做单独指导？"
                if re.search(r"学员|课|训练营", str(requests) + str(contract["proposal_facts"]))
                else "按上一版方案，每位客户实际需要你投入多少服务时间？",
            )
        elif not ctx.get("key_question"):
            ctx.update(gap_key="delivery_model", key_question="这个产品具体包含哪些交付内容？")
    elif contract.get("mode") == "pricing":
        facts = "\n".join(contract["facts"])
        q = ctx.get("key_question") or ""
        if re.search(r"多久|多少时间|多长时间|时长|几分钟|几小时", q) and re.search(
            r"(?:每人|单独|指导|辅导|每位|人均|每个).{0,12}[0-9一二三四五六七八九十半]+(?:个?小时|分钟)",
            facts,
        ):
            ctx["key_question"] = ""
        if (
            ctx.get("gap_key") == "delivery_model" or re.search(r"标准化|陪跑|交付形式", q)
        ) and re.search(r"录播|一对一|陪跑|单独辅导|逐份|标准化|只发图文", facts):
            ctx["key_question"] = ""
    return json.dumps(ctx, ensure_ascii=False)


def _comparison(prices, contract, choice, valid, idx):
    low, high = sorted(prices, key=lambda p: float(p.replace(",", "")))
    low, high = low + "元", high + "元"
    assumptions = contract.get("proposal_facts") or []
    confirmed = contract.get("facts") or []
    intensive = any(
        re.search(
            r"(?:包含|提供|提供给学员|配有|安排|保留|老师|讲师|每周|每天|负责|逐份|逐个|按人|逐一|逐人|一对一).{0,16}(?:一对一|单独指导|作业批改|点评|陪跑|个别反馈)",
            line,
        )
        and not re.search(
            r"不|无|取消|尚|待|排除|未|没|另|仅|额外|是否|可选|视情况|或者|二选一|加购|集中|统一|共性|集体|批量",
            line,
        )
        for line in assumptions
    )
    if confirmed and valid:
        fact = re.sub(r"[*#|]+", "", confirmed[idx]).strip(" 。")
        lead = (
            "按你提到的“"
            + fact
            + "”，我倾向先试"
            + prices[choice]
            + "元，再用实际付款和交付成本验证。"
        )
    elif assumptions and not confirmed and intensive:
        lead = (
            "如果按上一版建议，保留个别指导或点评这类高投入服务，我更倾向先试"
            + high
            + "。前提是这部分服务确实能交付，且客户愿意为它付费。"
        )
    elif assumptions and not confirmed:
        if any(
            re.search(
                r"(?:作业|练习).{0,5}(?:反馈|点评|批改)|(?:批改|点评).{0,5}(?:作业|练习)", line
            )
            and not re.search(r"不|无|未|没有|取消|排除|另|是否|额外|可选", line)
            for line in assumptions
        ):
            lead = (
                "上一版是待确认的教学方案。定价的关键在作业反馈要花多少时间。"
                + "如果只集中答疑，我建议先试"
                + low
                + "；如果逐份点评并指导修改，再测试"
                + high
                + "。"
            )
        else:
            lead = "上一版还只是建议。先看实际要投入多少人工服务，再决定试哪个价格。"
    else:
        lead = "目前还不能确定最优价，建议先看交付差异和客户愿意付费的理由。"
    comparison = (
        low
        + "适合试标准化、能重复交付的基础版，先验证有没有人愿意买。"
        + "\n\n"
        + high
        + "更适合有明确增量价值的版本，可以把单独指导和可验收的成果作为卖点。"
    )
    actions = [
        "列清实际交付内容，估算每位客户的服务时间和成本。",
        "向目标客户说明对应方案，记录真实付款和放弃原因。",
        "对照实际收入与交付成本，决定保留哪个版本或调整服务范围。",
    ]
    return lead + "\n\n" + comparison, actions


def _qualify(cause):
    # Only soften a clause introducing a diagnosis. Leave noun phrases intact.
    return re.sub(
        r"(?:则说明|就说明|即可断定|就证明|，说明)(?=入口|获客|触达|销售|信任|渠道|产品|价值|流量|转化|价格|推广|投放|内容|用户|曝光|成交)",
        "，可能意味着",
        cause,
    ).replace("，，", "，")


def _sales_step(action):
    if re.search(r"名单|回访|访谈|询问客户|选取.{0,8}客户", action):
        return "先按同一段时间汇总看到产品、发起咨询、实际付款的人数。没有记录就从下一次推广开始记，只统计人数。"
    if not action or re.search(r"导出|统计|查看|记录|数据|核对|咨询|复盘", action):
        if not re.search(r"没有记录|暂无数据|无记录|尚无|从现在|开始记|若无|如果没有", action):
            return "有记录时，对照同一时段的触达人数、咨询人数和付款人数，先查流失最多的一步。没有记录就从下一次推广开始统计这三个数。"
    return action


def _replace(code, before, after):
    if code.count(before) != 1:
        raise ValueError("Unexpected workflow revision")
    return code.replace(before, after)


def _advisor(code):
    # Keep upstream evidence-index validation and downstream question/answer records.
    start = code.index("        quote=facts[idx] if valid else ''")
    end = code.index("        rendered+=", start)
    code = (
        code[:start]
        + "        rendered,actions=_comparison(prices,contract,selection,valid,idx)\n"
        + code[end:]
    )
    code = _replace(
        code,
        "    envelope=obj(text)",
        "    context=_question(context,task_state,obj(pricing_context))\n    envelope=obj(text)",
    )
    code = _replace(
        code,
        "    rendered=judgement.strip()+chr(10)*2+",
        "    action=_sales_step(action)\n"
        "    causes=[_qualify(s) for s in causes]\n"
        "    rendered=judgement.strip()+chr(10)*2+",
    )
    return (
        code
        + "\n"
        + inspect.getsource(_qualify)
        + "\n"
        + inspect.getsource(_sales_step)
        + "\n"
        + inspect.getsource(_question)
        + "\n"
        + inspect.getsource(_comparison)
    )


def _copy(code, is_moments):
    start = code.index("    if bare:")
    end = code.index('    return {\n        "request": "本轮要求', start)
    code = (
        code[:start]
        + """    if bare:
        return {
            "request": query + "\\n" + support +
            "\\n如果是朋友圈推荐且未指定篇幅，默认约140至200字，分三四个短段。"
            "第一段用“如果”或“假如”引出一个具体的假设场景，禁止把通勤等场景写成发帖人的日常，第二段就自然说出完整书名并推荐。"
            "具体说清哪种困惑让这本书值得一起读，给朋友一个可尝试的小动作。"
            "用聊天口吻。情境须写成假设或对读者的提问，不得把它写成自己亲历的事。"
            "仅凭书名推荐，不说重读、看过、再读、翻开过、读后感、最近在读或书里讲了什么。"
            "只写读者自己的困惑和为什么推荐共读。绝不推断书或作者想讲什么、会带来什么结果，不说这本书邀请我们或试图回答什么。不用空泛隐喻，不写关于书名的分析。"
            "不要把书名联想当作作者结论。用户明确要求的格式、长度和语气优先。",
            "closing": "",
        }
"""
        + code[end:]
    )
    if is_moments:
        code = _replace(
            code, "if bare:\n        return {", 'if bare:\n        return {"title_only": True,'
        )
        code = _replace(
            code,
            "if brief['closing']:result.update(brief)",
            "if brief.pop('title_only',False):result.update(brief)",
        )
    code = _replace(
        code,
        "只写一个吸引人的新开头，保持原意",
        "只写一句短开头，用具体场景里的动作、对白或意外反差让人停下来，原文没有交代经历时不新增暗示亲历的叙述，用第二人称的假设或对读者发问，避免写成第一人称日记，换一个新切口，避免抽象说理。"
        "保留原开头独有的书名、事实和原意",
    )
    if not is_moments:
        code = _replace(
            code,
            "    if keep:",
            r"""    if ratio and re.search(r"不变|不改|保留|别动|不要改|不丢", instruction):
        anchors = re.findall(r"《[^》\n]+》|或许|也许|大概|似乎|可能|未必|不一定|通常|往往|至少|至多|仅限|凌晨|清晨|早起|早上|中午|下午|傍晚|晚上|今晚|明天|昨天|周末|[0-9]+(?:[.,][0-9]+)*(?:[%％]|元|天|人|次|年|月|日|小时|分钟)?", source)
        keep = list(dict.fromkeys(keep + anchors))
    if keep:""",
        )
    return code


PLAN = """
只给主题的产品设计，默认写适合手机阅读的初步方案，约400到650字，分短段，不用表格。
先说卖给谁、解决哪个具体困难、以什么作品或结果验收。写出核心步骤和服务边界，
再给一条获客到成交的具体路径、如何核算单客成本及小规模验证办法。接近用户日常用语。
用短句，每段一个行动。仅对教学产品且有按周安排时，将阶段写作“第1周”“第2周”这类阿拉伯数字标签。仅在有作业时明确由谁点评、按人还是集中反馈。
写清推广、体验、成交和验证付款，不悬空写成本指标。仅当涉及成本时简述如何记录获客支出和服务工时。核算每名付费客户的成本时，分母只能用同一批实际付费人数，不能用咨询人数、注册数或曝光量。尚无成交时不计算、不编金额。
直接用具体动词“讲解、发给、点评、安排”，不用“提供、给予、例如、比如、代替、第一、第四”等泛化或易误读措辞。
招生或教学示例也不要许诺在若干分钟内完成作品，不自行设定退款、押金、免费赠品等政策。不要虚拟一个软件、特定资料包、报价或成功率。末段仅列尚待核实的关键条件，不臆测用户的能力。
开头用一句话点明这是初步建议并直接说产品价值。用实际的服务边界代替内部自检，勿输出“非已存在事实、不虚构、禁止、已验证工具”等提示语。分周计划每周单独换行。最后点明影响方案的关键假设。不要罗列工具清单、长篇理论或重复风险声明。明确要求详细时按用户要求。
"""

SALES = """
仅当用户要求销售诊断时适用以下规则。先根据本轮已知事实定位流失环节。成交数据不明时，初判应说明先查哪一步及理由，
不能默认已获咨询、已有客户或缺案例。按看到的人少、看了没咨询、咨询未付款分别写可观察的信号和可能原因，
联系前文的具体产品，未落实的方案须用条件句。第一步动作以核对同一时期的触达、咨询、付款记录为主，
无记录先开始记。不要默认有可回访的名单，不写访谈示例和问句，唯一追问由出口负责。每个方向一句话，整段不超过260字。若用户没给实际销售数据，三个方向严格依次对应触达人数少、看后未咨询、咨询未付费。每个方向仅说如何检查，不将未开卖、已发帖或采用某个特定渠道当成事实，未确认渠道必须写成假设。不以单一指标断言原因，只能说可能，不能说说明或证明。不要假设已有名单、记录或已执行过建议。
"""

EDIT = """
保真压缩时先默查每句的对象、条件、程度、否定、时间与并列关系。保留表示可能性、频率和范围的词，
不把推测改成断言，不把两个独立收益合成一个，不删书名和推荐动作。优先删重复主语、空话、转折铺垫。
用简洁自然的完整句，不用生硬缩写。按目标区间中点计算含标点的非空白字符数。指令中需逐字保留的限定词须作用于同一观点，尤其不要把推断变成作者的确定主张。保留时间、地点等情境细节，逐项对照原文语气，尤须保留可能性副词和建议语气，勿将建议变为命令，保留自然分段。保持原有输出格式。
"""

SOCIAL = """
朋友圈正文默认用具体动作开场，口语短句，分三四个自然段，让读者知道这和自己有什么关系。
不要堆抽象概念、反问或空泛金句。简单推荐默认约140到200字，尽早点出对象与具体推荐理由。
局部改写只改指定部分。开头若缺少用户提供的经历，只用面向读者的第二人称“你”和假设句，切忌以“我”回忆通勤或上班过程。改开头时把原来的抽象问题换成有画面的动作、短对白或反差，用一句短句吸引读者。
用明确的假设或对读者直接发问引入日常情景，不能编造用户亲身经历。未给阅读经历时严禁“最近在读、重读、读完、翻到”等暗示读过的自述。
写具体困惑，不说缝隙、可能性、剥离、掌控感等抽象概念。改开头时原文其余部分逐字保留，勿重复紧接的原句。遵循本轮明确的篇幅、格式和事实要求。
"""


def improve(role, nodes):
    """Apply once to a copy of the approved export, keyed by node ID."""

    def add(key, prompt):
        first = nodes[key]["prompt_template"][0]
        if first["role"] != "system" or prompt in first["text"]:
            raise ValueError("Unexpected prompt revision")
        first["text"] += prompt

    if role == "business":
        for key in ("offer_response", "combined_response_general"):
            add(key, PLAN + SALES)
            for suffix in ("_fact_revision", "_fact_revision_repair"):
                add(key + suffix, SALES)
        for prefix in ("offer", "general"):
            for suffix in ("_answer_guard", "_answer_guard_initial"):
                target = nodes[prefix + suffix]
                target["code"] = _advisor(target["code"])
        add(
            "intent_understanding",
            """
咨询转化或卖不动的诊断优先识别从触达到付款的流失环节。已有数据不重复问。
同一产品由定价转向销售诊断时，不能沿用定价追问。缺关键数据时只问最早尚未确定的流失环节，
gap_key用sales_stage。用户要求不追问时留空。对比两个价格时区分本人已确认的交付和上一轮建议。
""",
        )
    elif role in ("writing", "moments"):
        rule = nodes["delivery_rule"]
        rule["code"] = _copy(rule["code"], role == "moments")
        if role == "moments":
            for key in ("sales_llm", "seeding_llm", "polish_llm"):
                add(key, SOCIAL)
        for key in ("checked_writer", "checked_repair"):
            add(key, EDIT)
    else:
        raise ValueError("Unknown application")
