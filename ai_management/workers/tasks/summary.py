from __future__ import annotations

import json
import re
from typing import Any

from ...cache import cache
from ...config import get_settings
from ...context import messages_after_summary
from ...db import SessionLocal
from ...dify import DifyAppClient, extract_json_object
from ...models import BusinessConversation, BusinessMessage, BusinessProfile
from ...services.observability.events import record_event
from ..celery_app import celery_app

settings = get_settings()
# Prefer a candidate to converting a guessed field or someone else's words to a fact.
# Match direct statements in the original message, not a model-selected substring.
_PROFILE_CUES = {
    "business_goal": r"(?:商业|业务|经营|创业|职业|学习)?目标|我(?:们)?(?:想|希望|准备|打算|计划|决定|要)",
    "focus_directions": r"(?:关注|感兴趣|专注|聚焦|主攻|研究|方向|重点)",
    "experience_stage": r"(?:经验|阶段|从业|入行|新手|初学|是(?:一名|个)?(?:新手|初学|零基础|入门))",
    "learning_status": r"(?:学习|正在学|学过|已(?:经)?学|在学|学到|刚开始学)",
    "time_constraints": r"(?:时间|可用时间|可投入|每[天日周月]|工作日|周末)",
    "budget_constraints": r"(?:预算|可用资金|可投入资金|资金上限|费用上限)",
    "confirmed_routes": r"(?:确认选择|已(?:经)?选择|确定选择|选择了|确认路线|学习路线是)",
}
CONFIRMED_PROFILE_FIELDS = set(_PROFILE_CUES)
# In "I told a colleague", the colleague is the listener. A later attribution
# in the same sentence can still introduce somebody else's words.
_REPORT_TIME = r"(?:(?:[昨今前]天|刚才|刚刚?|曾经?|之前|随后|最近|当时|也|还|又)){0,2}"
_REPORT = re.compile(
    rf"(?P<owner>(?:我(?:们)?|本人){_REPORT_TIME}[对向跟])?"
    rf"(?:客户|同事|朋友|对方|别人|老板|学员|他|她){_REPORT_TIME}(?:[对向跟]我们?)?"
    r"(?:说|表示|回复|写道|告诉我|提到|认为)"
)


def _summary_payload(response: dict[str, Any]) -> dict[str, Any] | None:
    data = response.get("data") or {}
    outputs = data.get("outputs") or response.get("outputs") or {}
    for candidate in (
        outputs.get("result"),
        outputs.get("summary_profile_json"),
        outputs,
    ):
        parsed = extract_json_object(candidate)
        if parsed:
            return parsed
    return None


def _complete_constraint(field: str, before: str, text: str, after: str) -> bool:
    """A partial quantity or missing qualifier could turn a range into a fixed amount."""
    numbers = r"[\d零〇一二两三四五六七八九十百千万亿半]"
    qualifiers = (
        r"至少|至多|最[多少]|上限|下限|超过|高于|低于|少于|以上|以下|左右|约|大概|近似|[±<>≤≥%％]"
    )
    if re.search(numbers + "|" + qualifiers, before + "\n" + after):
        return False
    if re.match(r"\s*(?:元|块|美元|人民币|小时|分钟|天|周|月)", after):
        return False
    wrong_unit = (
        r"(?:元|块|美元|人民币)" if field == "time_constraints" else r"(?:小时|分钟|天|周|月)"
    )
    return not re.search(numbers + r"\s*" + wrong_unit, text + after)


# A first-person clause after a copy instruction is supplied text, even if
# the summarizer returns only the value as its evidence.
_COPY_REQUEST = re.compile(
    r"(?:^|[，,：:]|请你?|帮我|帮忙|为我|替我|代我)"
    r"(?:帮我|帮忙|替我|为我)?"
    r"(?:(?:把|将)[^，,：:。！？]{1,24}?(?:原样|原封不动|逐字|照原文)|原样|逐字|照原文)?"
    r"(?:照着写|照写|照抄|抄写|代写|改写|仿写|复述|誊写|写(?!作|完|过|了))"
)


def _quote_supports_value(field: str, source: str, quote: str, value: Any) -> bool:
    """Check claim boundaries before promoting a confirmed field (FR-CONV-008)."""
    if isinstance(value, list):
        return bool(value) and all(
            _quote_supports_value(field, source, quote, cell) for cell in value
        )
    if type(value) not in (str, int, float):
        return False
    text = str(value).strip()
    if not text or quote.count(text) != 1 or source.count(quote) != 1:
        return False
    offset = source.index(quote) + quote.index(text)
    left, right = source[:offset], source[offset + len(text) :]
    # The quote itself can be clipped inside an amount, scale, unit or range.
    if text[0].isdigit() and re.search(r"\d[.,，．]?$", left):
        return False
    if text[-1].isdigit() and re.match(r"(?:\d|[.,，．]\d|\s*[十百千万亿%％])", right):
        return False
    end = r"[。！？!?；;\n]"
    if re.search(end, text.rstrip("。！!")):
        return False
    prefix = re.split(end, left)[-1]
    suffix = re.split(end, right, maxsplit=1)[0]
    # Newlines may format a quotation introduced on the preceding line.
    # Keep line-local field matching, but check attribution up to punctuation.
    lead = re.split(r"[。！？!?；;]", left)[-1]
    sentence = (lead + text + suffix).strip()
    if (
        right[len(suffix) :].startswith(("?", "？"))
        or sentence.rstrip("。！!").endswith(("吗", "么", "呢"))
        or re.search(r"如果|假设|假如|可能|也许|比如|例如|举例|转述", sentence)
    ):
        return False
    comma = r"(?<!\d)[,，]|[,，](?!\d)"
    before = re.split(comma, prefix)[-1]
    after = re.split(comma, suffix, maxsplit=1)[0]
    clause = (before + text + after).strip()
    # A comma can introduce reported speech or requested copy, even when the
    # model quotes only the first-person clause after it.
    context = re.sub(r"\s+", "", lead)
    if any(not part["owner"] for part in _REPORT.finditer(context)):
        return False
    if _COPY_REQUEST.search(context):
        return False
    if not clause.startswith(("我", "本人")) and re.search(
        r"客户|同事|朋友|对方|别人|他说|她说", prefix
    ):
        return False
    # A clipped evidence quote must not hide a subsequent withdrawal.
    if re.search(
        r"[,，\n]\s*(?:但(?:是)?|不过|然而|其实|可惜|后来|可)?"
        r"(?:我(?:们)?|本人|这个目标|这一目标|该目标|现在|目前|已经|已|又|早就|暂时|后来|决定|打算){0,6}"
        r"(?:放弃|取消|撤回|作废|不再|不算数|还没确定|尚未确定|[这那](?:个)?并?不是我)",
        re.split(r"[。！？!?；;]", right, maxsplit=1)[0],
    ):
        return False
    # A stated upper/lower bound is only a fact when the bound is preserved.
    assertion = clause
    if field in {"time_constraints", "budget_constraints"}:
        assertion = clause.replace(text, re.sub(r"不(?:超过|低于|少于|高于)", "", text), 1)
        if not _complete_constraint(field, before, text, after):
            return False
    if re.search(r"不|没|并非|尚未|取消|放弃|未确定|暂时|或许", assertion):
        return False
    return bool(
        re.match(
            r"(?:(?:我(?:们)?|本人)的?)?(?:目前|现在|当前|长期|主要|最|正在|明确)?(?:"
            + _PROFILE_CUES[field]
            + ")",
            clause,
        )
    )


def _merge_profile_payload(
    profile: BusinessProfile,
    payload: dict[str, Any],
    messages: list[BusinessMessage],
) -> None:
    user_messages = {item.id: item.content for item in messages if item.role == "user"}
    confirmed = dict(profile.confirmed or {})
    candidates = list(profile.candidates or [])
    proposed_confirmed = payload.get("confirmed_profile_updates") or []

    if isinstance(proposed_confirmed, dict):
        proposed_confirmed = [
            {
                "field": field,
                "value": value,
                "evidence_quote": "",
                "source_message_id": "",
                "reason": "missing_evidence",
            }
            for field, value in proposed_confirmed.items()
        ]
    if isinstance(proposed_confirmed, list):
        for item in proposed_confirmed:
            if not isinstance(item, dict):
                continue
            field = str(item.get("field") or "")
            source_id = str(item.get("source_message_id") or "")
            evidence = str(item.get("evidence_quote") or "").strip()
            value = item.get("value")
            source_text = user_messages.get(source_id, "")
            if (
                field in CONFIRMED_PROFILE_FIELDS
                and evidence
                and evidence in source_text
                and _quote_supports_value(field, source_text, evidence, value)
            ):
                if field not in confirmed or confirmed[field] == value:
                    confirmed[field] = value
                    continue
                candidates.append({**item, "conflicts_with_confirmed": True})
            else:
                candidates.append({**item, "confirmation_rejected": True})

    proposed_candidates = payload.get("candidate_profile_updates") or []
    if isinstance(proposed_candidates, list):
        candidates.extend(item for item in proposed_candidates if isinstance(item, dict))
    route_candidates = payload.get("route_progress_candidates") or []
    if isinstance(route_candidates, list):
        candidates.extend(
            {"candidate_type": "route_progress", **item}
            for item in route_candidates
            if isinstance(item, dict)
        )
    profile.confirmed = confirmed
    profile.candidates = candidates[-100:]


def _summarize_sync(conversation_id: str) -> bool:
    with SessionLocal() as session:
        conversation = session.get(BusinessConversation, conversation_id)
        if conversation is None:
            return False
        old_summary = conversation.summary
        old_cursor = conversation.summary_through_message_id
        messages = messages_after_summary(
            session,
            conversation,
            limit=settings.summary_batch_max_messages,
        )
        if not messages:
            return True
        batch: list[BusinessMessage] = []
        batch_chars = 0
        for message in messages:
            message_chars = len(message.content)
            if batch and batch_chars + message_chars > settings.summary_batch_max_chars:
                break
            batch.append(message)
            batch_chars += message_chars
        messages = batch
        target_message_id = messages[-1].id
        serialized_messages = [
            {
                "message_id": item.id,
                "role": item.role,
                "content": item.content,
                "created_at": item.created_at.isoformat(),
            }
            for item in messages
        ]
        user_key = conversation.user_hash

    client = DifyAppClient(
        settings.dify_url,
        settings.dify_summary_profile_app_api_key,
    )
    response = client.run_workflow(
        inputs={
            "old_summary": old_summary,
            "messages_json": json.dumps(serialized_messages, ensure_ascii=False),
            "target_message_id": target_message_id,
        },
        user=f"summary_{user_key[:40]}",
    )
    payload = _summary_payload(response)
    if (
        not payload
        or not isinstance(payload.get("updated_summary"), str)
        or not payload["updated_summary"].strip()
        or payload.get("target_message_id", target_message_id) != target_message_id
        or any(
            str(status).lower() not in {"completed", "succeeded", "success"}
            for status in (response.get("status"), (response.get("data") or {}).get("status"))
            if status is not None
        )
    ):
        raise ValueError("摘要画像 Workflow 输出格式无效")

    with SessionLocal() as session:
        conversation = session.get(BusinessConversation, conversation_id, with_for_update=True)
        if conversation is None:
            return False
        if (
            conversation.summary != old_summary
            or conversation.summary_through_message_id != old_cursor
        ):
            return False
        conversation.summary = payload["updated_summary"].strip()
        conversation.summary_through_message_id = target_message_id
        conversation.summary_gap = False

        profile = session.get(BusinessProfile, user_key, with_for_update=True)
        if profile is None:
            profile = BusinessProfile(user_hash=user_key)
            session.add(profile)
        _merge_profile_payload(profile, payload, messages)
        session.commit()
        cache.delete(f"ai:summary:{conversation_id}")
        cache.delete(f"ai:profile:{user_key}")
    return True


@celery_app.task(
    name="ai_management.summarize_conversation",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 2},
)
def summarize_conversation(conversation_id: str) -> bool:
    # A duplicate Celery delivery must not concurrently call the summarization
    # workflow for the same conversation.  The optimistic cursor check below is
    # retained as a second guard for a worker restart after the lock expires.
    with cache.lock(f"ai:summary-lock:{conversation_id}", ttl=900) as acquired:
        if not acquired:
            record_event(
                level="INFO",
                category="task",
                component="summary_worker",
                event_code="SUMMARY_SKIPPED_LOCKED",
                status="skipped",
                message="会话已有摘要任务执行中",
                resource_type="conversation",
                resource_id=conversation_id,
            )
            return False
        try:
            result = _summarize_sync(conversation_id)
        except Exception as exc:
            record_event(
                level="ERROR",
                category="task",
                component="summary_worker",
                event_code="SUMMARY_FAILED",
                status="failed",
                message="会话摘要任务失败",
                resource_type="conversation",
                resource_id=conversation_id,
                details={"error_type": type(exc).__name__},
            )
            raise
    record_event(
        level="INFO" if result else "WARNING",
        category="task",
        component="summary_worker",
        event_code="SUMMARY_COMPLETED" if result else "SUMMARY_SKIPPED",
        status="succeeded" if result else "skipped",
        message="会话摘要任务完成" if result else "会话摘要任务未推进游标",
        resource_type="conversation",
        resource_id=conversation_id,
    )
    return result


__all__ = [
    "CONFIRMED_PROFILE_FIELDS",
    "_merge_profile_payload",
    "_summarize_sync",
    "_summary_payload",
    "summarize_conversation",
]
