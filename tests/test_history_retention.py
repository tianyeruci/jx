"""FR-CONV-006/007/008: only verified summary coverage permits expiry."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from ai_management.cache import cache
from ai_management.dify import DifyAppClient
from ai_management.models import (
    BusinessConversation,
    BusinessConversationSegment,
    BusinessMessage,
    BusinessProfile,
    ExternalDeletionTask,
)
from ai_management.workers.tasks import maintenance, summary


def sample(factory, *, active=True, state="completed", covered=False):
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=12)
    with factory() as db:
        row = BusinessConversation(
            user_hash="test-retention",
            title="测试",
            last_active_at=now if active else old,
            summary="历史要点",
        )
        db.add(row)
        db.flush()
        message = BusinessMessage(
            conversation_id=row.id, role="user", content="学习技能", status=state, created_at=old
        )
        segment = BusinessConversationSegment(
            conversation_id=row.id,
            segment_date=old.date(),
            dify_user="anonymous",
            dify_conversation_id="external-history",
            last_message_at=old,
        )
        db.add_all([message, segment])
        db.flush()
        if covered:
            row.summary_through_message_id = message.id
        db.commit()
        return row.id, message.id, segment.id


def assert_protected(factory, ids, *, gap=True):
    with factory() as db:
        row = db.get(BusinessConversation, ids[0])
        assert row and row.summary == "历史要点"
        if gap:
            assert row.summary_gap
        assert db.get(BusinessMessage, ids[1]) is not None
        assert db.get(BusinessConversationSegment, ids[2]) is not None
        assert db.scalar(select(ExternalDeletionTask)) is None


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize(
    "mode", ["failure", "stale", "raises", "conversation_locked", "summary_locked"]
)
def test_failed_summary_protects_both_message_and_remote_segment(
    service_db, monkeypatch, active, mode
):
    ids = sample(service_db, active=active)
    task = Mock(
        return_value=mode == "stale", side_effect=ValueError() if mode == "raises" else None
    )
    monkeypatch.setattr(maintenance, "_summarize_sync", task)
    if mode.endswith("_locked"):
        lock = "ai:" + mode.split("_")[0] + "-lock:" + ids[0]
        with cache.lock(lock) as acquired:
            assert acquired
            maintenance._cleanup_history()
        task.assert_not_called()
        assert_protected(service_db, ids, gap=False)
    else:
        maintenance._cleanup_history()
        assert_protected(service_db, ids)
        assert task.call_count == 1


@pytest.mark.parametrize("active", [True, False])
def test_confirmed_rows_can_be_pruned_once(service_db, monkeypatch, active):
    ids = sample(service_db, active=active, covered=True)
    monkeypatch.setattr(maintenance, "_summarize_sync", Mock(return_value=True))
    maintenance._cleanup_history()
    maintenance._cleanup_history()
    with service_db() as db:
        assert bool(db.get(BusinessConversation, ids[0])) == active
        assert not db.get(BusinessMessage, ids[1])
        assert not db.get(BusinessConversationSegment, ids[2])
        assert [x.external_id for x in db.scalars(select(ExternalDeletionTask))] == [
            "external-history"
        ]


@pytest.mark.parametrize("state", ["pending", "streaming", "failed"])
def test_unsupported_message_status_does_not_imply_coverage(service_db, monkeypatch, state):
    ids = sample(service_db, active=False, state=state)
    monkeypatch.setattr(maintenance, "_summarize_sync", Mock(return_value=True))
    maintenance._cleanup_history()
    assert_protected(service_db, ids)


@pytest.mark.parametrize("variant", ["blank", "wrong_target", "failed_workflow"])
def test_invalid_summary_never_advances_cursor_or_profile(service_db, monkeypatch, variant):
    ids = sample(service_db)
    payload = {
        "updated_summary": "  " if variant == "blank" else "新的摘要",
        "target_message_id": "different" if variant == "wrong_target" else ids[1],
        "confirmed_profile_updates": [
            dict(
                field="business_goal",
                value="学习技能",
                evidence_quote="学习技能",
                source_message_id=ids[1],
            )
        ],
    }
    result = {
        "data": {
            "status": "failed" if variant == "failed_workflow" else "succeeded",
            "outputs": {"result": payload},
        }
    }
    monkeypatch.setattr(DifyAppClient, "run_workflow", lambda *a, **kw: result)
    with pytest.raises(ValueError):
        summary._summarize_sync(ids[0])
    assert_protected(service_db, ids, gap=False)
    with service_db() as db:
        assert db.get(BusinessConversation, ids[0]).summary_through_message_id is None
        assert db.scalar(select(BusinessProfile)) is None


@pytest.mark.parametrize(
    "quote,value",
    [
        ("今天好", "其他城市"),
        (" ", "计划"),
        ("目标是 500 元", "50"),
        ("学习技能", ["学习技能", "其他城市"]),
    ],
)
def test_profile_quote_cannot_authorize_a_different_value(quote, value):
    profile = BusinessProfile(user_hash="u")
    msg = BusinessMessage(id="m", role="user", content="今天好 目标是 500 元，计划学习技能。")
    change = dict(field="business_goal", value=value, evidence_quote=quote, source_message_id="m")
    summary._merge_profile_payload(profile, {"confirmed_profile_updates": [change]}, [msg])
    assert not profile.confirmed and profile.candidates[-1]["confirmation_rejected"]


def test_expiry_rechecks_when_a_conversation_becomes_active(service_db, monkeypatch):
    ids = sample(service_db, active=False)

    def simulate_resume(cid):
        with service_db() as db:
            row = db.get(BusinessConversation, cid)
            row.last_active_at = datetime.now(timezone.utc)
            row.summary_through_message_id = ids[1]
            db.add(
                BusinessMessage(
                    conversation_id=cid, role="user", content="最近", status="completed"
                )
            )
            db.commit()
        return True

    monkeypatch.setattr(maintenance, "_summarize_sync", simulate_resume)
    maintenance._cleanup_history()
    with service_db() as db:
        assert db.get(BusinessConversation, ids[0]) is not None
        assert [r.content for r in db.scalars(select(BusinessMessage))] == ["最近"]


@pytest.mark.parametrize(
    "field,source,quote,value,confirmed",
    [
        ("budget_constraints", "我的预算是50.75元。", "50", 50, False),
        ("budget_constraints", "我的预算是50.75元。", "我的预算是50.75元", 75, False),
        ("budget_constraints", "预算是5,000元。", "5,000", 5, False),
        ("budget_constraints", "我的预算是50万元。", "预算是50万元", 50, False),
        ("budget_constraints", "我每周有50分钟。", "50分钟", "50分钟", False),
        ("budget_constraints", "我每周有50分钟。", "50", 50, False),
        ("budget_constraints", "我的预算是500元，每周有50分钟。", "50分钟", 50, False),
        ("budget_constraints", "我每周用50分钟，预算是500元。", "预算是500元", "500元", True),
        ("budget_constraints", "我的预算是5,000元。", "5,000元", "5,000元", True),
        ("budget_constraints", "我的预算是50.75元。", "50.75元", "50.75元", True),
        ("budget_constraints", "预算是500。", "预算是500", 500, True),
        ("business_goal", "我的目标不是做营销。", "做营销", "做营销", False),
        ("business_goal", "我不想做营销。", "我不想做营销", "做营销", False),
        ("business_goal", "客户的目标是创业。", "目标是创业", "创业", False),
        ("business_goal", "朋友说我的目标是创业。", "我的目标是创业", "创业", False),
        ("business_goal", "如果我的目标是创业，该怎么选？", "目标是创业", "创业", False),
        ("business_goal", "我的目标是创业吗？", "创业", "创业", False),
        ("business_goal", "我准备找工作，客户的目标是创业。", "创业", "创业", False),
        ("business_goal", "我还没确定目标。我的商业目标是拓客，先记下来。", "拓客", "拓客", True),
        ("business_goal", "我的目标是学习AI工具。", "我的目标是学习AI工具", "学习AI工具", True),
        ("business_goal", "我的目标是每天阅读50分钟。", "阅读50分钟", "阅读50分钟", True),
        ("focus_directions", "我关注营销和写作。", "营销和写作", ["营销", "写作"], True),
        (
            "focus_directions",
            "我关注写作，不关注营销。",
            "写作，不关注营销",
            ["写作", "营销"],
            False,
        ),
        ("time_constraints", "我每天可用1小时。", "1小时", "1小时", True),
        ("experience_stage", "我是初学者。", "初学者", "初学者", True),
        ("learning_status", "我正在学习写作。", "正在学习写作", "正在学习写作", True),
        ("budget_constraints", "我的预算是20万至30万元。", "20万", "20万", False),
        ("budget_constraints", "我的预算是500元。", "预算是500元", "500元", True),
        ("business_goal", "我的目标是做营销，但不想创业。", "创业", "创业", False),
        ("business_goal", "如果有时间，我想做营销。", "做营销", "做营销", False),
        ("budget_constraints", "我的预算是100到500元。", "100到500元", "100到500元", True),
        ("budget_constraints", "我的预算不超过800元。", "不超过800元", "不超过800元", True),
        ("budget_constraints", "我的预算不超过800元。", "800元", "800元", False),
        ("budget_constraints", "我每周能用1小时。", "1小时", "1小时", False),
        ("time_constraints", "我每周花500元。", "500元", "500元", False),
        ("business_goal", "我的目标是做运营还是写作？", "目标是做运营", "做运营", False),
        ("business_goal", "我的目标是帮助客户获客。", "帮助客户获客", "帮助客户获客", True),
        ("business_goal", "同事说，目标是创业。", "目标是创业", "创业", False),
        ("business_goal", "同事说，我的目标是创业。", "目标是创业", "创业", False),
        ("business_goal", "客户表示，我想做烘焙。", "我想做烘焙", "做烘焙", False),
        ("budget_constraints", "她告诉我，本人的预算是500元。", "500元", "500元", False),
        ("time_constraints", "对方回复, 我每周有1小时。", "1小时", "1小时", False),
        ("business_goal", "朋友说，最近半年，我的商业目标是拓客。", "拓客", "拓客", False),
        ("focus_directions", "同事写道，我关注营销。", "营销", "营销", False),
        ("business_goal", "请给我一条建议。请用这句标语 我的目标是创业。", "创业", "创业", False),
        ("business_goal", "请帮我写一段文案，我的目标是创业。", "创业", "创业", False),
        ("business_goal", "请改写这句话，我的目标是创业。", "创业", "创业", False),
        ("business_goal", "请给我一条建议。 我的商业目标是创业，先记住。", "创业", "创业", True),
        ("business_goal", "同事说，目标是转行。我的目标是创业。", "创业", "创业", True),
        ("business_goal", "和朋友聊完，我的目标是创业。", "创业", "创业", True),
        ("business_goal", "我告诉客户，我的目标是拓客。", "拓客", "拓客", True),
        ("business_goal", "客户反馈很好，我的目标是拓客。", "拓客", "拓客", True),
        ("business_goal", "请帮我规划，我的目标是创业。", "创业", "创业", True),
        ("business_goal", "我想做烘焙。", "做烘焙", "做烘焙", True),
        ("confirmed_routes", "我确认选择路线甲。", "路线甲", "路线甲", True),
    ],
)
def test_confirmation_needs_user_context_and_matching_units(field, source, quote, value, confirmed):
    profile = BusinessProfile(user_hash="u")
    msg = BusinessMessage(id="m", role="user", content=source)
    change = dict(field=field, value=value, evidence_quote=quote, source_message_id="m")
    summary._merge_profile_payload(profile, {"confirmed_profile_updates": [change]}, [msg])
    if confirmed:
        assert profile.confirmed == {field: value} and profile.candidates == []
    else:
        assert profile.confirmed == {}
        assert (
            len(profile.candidates) == 1 and profile.candidates[0]["confirmation_rejected"] is True
        )


@pytest.mark.parametrize(
    "lead,expected",
    [
        ("请照写这句话", False),
        ("请照抄", False),
        ("请原样抄写", False),
        ("请你逐字写下", False),
        ("请帮我照着写", False),
        ("帮忙仿写", False),
        ("代我复述", False),
        ("照写下面这段", False),
        ("请 照 写", False),
        ("请把这句话原封不动写下来", False),
        ("我昨天写完报告", True),
        ("写作是我的爱好", True),
        ("我的工作是代写文案", True),
        ("请帮我分析", True),
        ("我跟朋友说", True),
    ],
)
def test_profile_distinguishes_copy_requests_from_self_reports(lead, expected):
    msg = BusinessMessage(id="m", role="user", content=f"{lead}，我的商业目标是拓客。")
    profile = BusinessProfile(user_hash="u")
    change = dict(field="business_goal", value="拓客", source_message_id="m", evidence_quote="拓客")
    summary._merge_profile_payload(profile, {"confirmed_profile_updates": [change]}, [msg])
    assert profile.confirmed == ({"business_goal": "拓客"} if expected else {})
    assert len(profile.candidates) == int(not expected)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize(
    "prefix,ending,accepted",
    [
        ("请照写这句话：", "", False),
        ("同事说：", "", False),
        ("朋友昨天告诉我，", "", False),
        ("如果资金允许，", "", False),
        ("我向同事说：", "", True),
        ("此前同事说过自己的计划。", "", True),
        ("", "，但已放弃", False),
        ("", "，\n但已放弃", False),
        ("", "，\r\n但我取消了", False),
        ("", "，但我已经取消了", False),
        ("", "，但这不是我的计划", False),
        ("", "，不过现在不再考虑", False),
        ("", "，但预算不足", True),
        ("", "，不用推荐课程", True),
        ("", "，同事放弃了其他目标", True),
    ],
)
def test_profile_checks_context_around_a_short_quote(prefix, ending, accepted, newline):
    text = f"{prefix}{newline}我的商业目标是拓客{ending}。"
    msg = BusinessMessage(id="m", role="user", content=text)
    change = dict(field="business_goal", value="拓客", source_message_id="m", evidence_quote="拓客")
    profile = BusinessProfile(user_hash="u")
    summary._merge_profile_payload(profile, {"confirmed_profile_updates": [change]}, [msg])
    assert profile.confirmed == ({"business_goal": "拓客"} if accepted else {})
    assert len(profile.candidates) == int(not accepted)


@pytest.mark.parametrize("whole_clause", [False, True])
@pytest.mark.parametrize(
    "lead,expected",
    [
        ("我对同事说", True),
        ("我向客户表示", True),
        ("我跟朋友说", True),
        ("我对她说", True),
        ("同事昨天说", False),
        ("朋友曾说", False),
        ("她刚刚说", False),
        ("客户刚才表示", False),
        ("同事 说", False),
        ("朋友 告诉我", False),
        ("我昨天向客户表示", True),
        ("本人 刚才 跟朋友说", True),
        ("同事昨天跟我说", False),
        ("我对同事说，客户随后又说", False),
        ("同事说，目标是转行。本人对她说", True),
        ("我对同事说，同事昨天说", False),
    ],
)
def test_profile_respects_who_spoke(lead, expected, whole_clause):
    clause = "我的商业目标是拓客"
    source = BusinessMessage(id="m", role="user", content=f"{lead}，{clause}。")
    item = dict(
        field="business_goal",
        value="拓客",
        source_message_id=source.id,
        evidence_quote=clause if whole_clause else "拓客",
    )
    profile = BusinessProfile(user_hash="u")
    summary._merge_profile_payload(profile, {"confirmed_profile_updates": [item]}, [source])
    assert profile.confirmed == ({"business_goal": "拓客"} if expected else {})
    assert len(profile.candidates) == int(not expected)


def test_unverified_profile_does_not_enter_a_new_chat(service_db, monkeypatch):
    import json

    from ai_management.context import build_context

    with service_db() as session:
        before = BusinessConversation(user_hash="test-owner")
        after = BusinessConversation(user_hash="test-owner")
        other = BusinessConversation(user_hash="test-other")
        session.add_all([before, after, other])
        session.flush()
        msg = BusinessMessage(
            conversation_id=before.id,
            role="user",
            content="客户的目标是创业。我的预算是50.75元。我关注写作。",
            status="completed",
        )
        session.add(msg)
        session.commit()
        uid, first, second, unrelated = msg.id, before.id, after.id, other.id
        assert (
            json.loads(build_context(session, after, after.user_hash).inputs["profile_json"]) == {}
        )
    updates = [
        dict(
            source_message_id=uid, field="business_goal", value="创业", evidence_quote="目标是创业"
        ),
        dict(source_message_id=uid, field="budget_constraints", value=50, evidence_quote="50"),
        dict(
            source_message_id=uid,
            field="focus_directions",
            value=["写作"],
            evidence_quote="关注写作",
        ),
    ]
    payload = dict(
        updated_summary="摘要就绪", target_message_id=uid, confirmed_profile_updates=updates
    )
    monkeypatch.setattr(
        DifyAppClient,
        "run_workflow",
        lambda *a, **kw: {"data": {"status": "succeeded", "outputs": {"result": payload}}},
    )
    assert summary._summarize_sync(first)
    with service_db() as session:
        profile = session.get(BusinessProfile, "test-owner")
        assert profile.confirmed == {"focus_directions": ["写作"]}
        assert len(profile.candidates) == 2
        for cid, expected in ((second, profile.confirmed), (unrelated, {})):
            row = session.get(BusinessConversation, cid)
            ctx = build_context(session, row, row.user_hash)
            assert json.loads(ctx.inputs["profile_json"]) == expected
            assert not ctx.inputs["conversation_summary"] and not ctx.inputs["recent_history_text"]


@pytest.mark.parametrize(
    "field,source,claim,valid",
    [
        ("budget_constraints", "预算为500元到800元。", 500, False),
        ("budget_constraints", "预算为500元到800元。", "500元", False),
        ("budget_constraints", "预算为500元到800元。", "800元", False),
        ("budget_constraints", "预算为500元到800元。", "500元到800元", True),
        ("time_constraints", "我每天有1小时到2小时。", 1, False),
        ("time_constraints", "我每天有1小时到2小时。", "2小时", False),
        ("time_constraints", "我每天有1小时到2小时。", "1小时到2小时", True),
        ("budget_constraints", "我的预算至少500元。", "500元", False),
        ("budget_constraints", "我的预算至少500元。", "至少500元", True),
        ("budget_constraints", "我的预算至多 500 元。", 500, False),
        ("budget_constraints", "我的预算至多 500 元。", "至多 500 元", True),
        ("time_constraints", "我每周可以投入2小时以上。", "2小时", False),
        ("time_constraints", "我每周可以投入2小时以上。", "2小时以上", True),
        ("time_constraints", "我每周可以投入1小时30分钟。", "1小时", False),
        ("time_constraints", "我每周可以投入1小时30分钟。", "1小时30分钟", True),
        ("budget_constraints", "预算是500元左右。", "500元", False),
        ("budget_constraints", "预算是500元左右。", "500元左右", True),
        ("budget_constraints", "预算是十万元。", "万元", False),
        ("budget_constraints", "预算是十万元。", "十万元", True),
        ("budget_constraints", "预算是三万到五万元。", "三万", False),
        ("budget_constraints", "预算是三万到五万元。", "三万到五万元", True),
        ("business_goal", "我的目标是创业吗", "创业", False),
        ("business_goal", "我的目标是创业吗。", "创业", False),
        ("business_goal", "我的目标是创业。", "创业", True),
        (
            "business_goal",
            "我的目标是做营销，但这不是我的计划。",
            "做营销，但这不是我的计划",
            False,
        ),
        (
            "business_goal",
            "我的目标是做营销。朋友的目标是创业。",
            "做营销。朋友的目标是创业",
            False,
        ),
        ("business_goal", "我的目标是做营销。朋友的目标是创业。", "做营销", True),
    ],
)
def test_profile_preserves_complete_claim(field, source, claim, valid):
    profile = BusinessProfile(user_hash="u")
    msg = BusinessMessage(id="m", role="user", content=source)
    item = dict(field=field, source_message_id=msg.id, value=claim, evidence_quote=str(claim))
    summary._merge_profile_payload(profile, {"confirmed_profile_updates": [item]}, [msg])
    assert profile.confirmed == ({field: claim} if valid else {})
    assert len(profile.candidates) == int(not valid)
