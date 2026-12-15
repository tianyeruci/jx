from __future__ import annotations

import logging
import time
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Iterator
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, load_only, selectinload

from .cache import cache
from .chat_stream import StreamControl, chat_conversation_id, check_chat_event
from .config import get_settings
from .context import build_context, should_summarize
from .courses import (
    create_redirect_token,
    get_snapshot,
    public_catalog_names,
    public_name_fallbacks,
)
from .db import SessionLocal
from .dify import DifyAppClient
from .errors import ServiceError
from .models import (
    BusinessConversation,
    BusinessConversationSegment,
    BusinessMessage,
    BusinessProfile,
    ExternalDeletionTask,
    new_id,
)
from .privacy import load_public_redaction_rules
from .security import dify_user
from .services.style_settings import get_style_prompt
from .sse import SSEEmitter
from .stream_filter import (
    StreamingExactPrefixDeduper,
    StreamingPublicRedactor,
    publicize_internal_references,
    publicize_internal_references_in_value,
    redact_internal_ids,
    redact_internal_ids_in_value,
)
from .timeutil import business_today

logger = logging.getLogger(__name__)

PUBLIC_REFERENCE_PRIVACY_INSTRUCTION = (
    "公开引用不得展示资料中的真实姓名、昵称、笔名、个人账号称呼或原文件名；"
    "只能使用清洗后的“作者”“案例人物A”“匿名参与者”等稳定匿名称谓；"
    "不得输出资料内部 ID、文件名、链接或内部标识占位词。"
)
_BUSINESS_STYLE_CAP = 4000 - len(PUBLIC_REFERENCE_PRIVACY_INSTRUCTION) - len("\n\n")

PROGRESS_ANSWER_NODE_ID = "progress_answer"
QUICK_ANSWER_NODE_ID = "quick_answer"
ANSWER_NODE_PREFIX = "answer_"


def _dify_node_id(item: dict[str, Any]) -> str:
    data = item.get("data")
    if isinstance(data, dict) and data.get("node_id"):
        return str(data["node_id"])
    return str(item.get("node_id") or "")


def _answer_phase_for_node(node_id: str) -> str | None:
    if node_id == PROGRESS_ANSWER_NODE_ID:
        return "progress"
    if node_id == QUICK_ANSWER_NODE_ID or node_id.startswith(ANSWER_NODE_PREFIX):
        return "final"
    return None


def _business_client() -> DifyAppClient:
    settings = get_settings()
    return DifyAppClient(settings.dify_url, settings.dify_business_app_api_key)


def _store_segment(
    session: Session,
    *,
    conversation: BusinessConversation,
    segment_day: date,
    dify_conversation_id: str,
    anonymous_user: str,
    user_message: BusinessMessage,
    assistant_message: BusinessMessage,
) -> BusinessConversationSegment:
    segment = session.scalar(
        select(BusinessConversationSegment).where(
            BusinessConversationSegment.conversation_id == conversation.id,
            BusinessConversationSegment.segment_date == segment_day,
        )
    )
    if segment is None:
        segment = BusinessConversationSegment(
            conversation_id=conversation.id,
            segment_date=segment_day,
            dify_conversation_id=dify_conversation_id,
            dify_user=anonymous_user,
            last_message_at=datetime.now(timezone.utc),
        )
        session.add(segment)
        session.flush()
    else:
        segment.dify_conversation_id = dify_conversation_id
        segment.last_message_at = datetime.now(timezone.utc)
    user_message.segment_id = segment.id
    assistant_message.segment_id = segment.id
    return segment


def _persist_business_result(
    *,
    prepared: dict[str, Any],
    final_status: str,
    user_hash: str,
    answer_parts: list[str],
    dify_task_id: str,
    dify_message_id: str,
    first_token_ms: int | None,
    total_ms: int,
    usage_metadata: dict[str, Any],
    resources: list[dict[str, Any]],
    actual_dify_conversation_id: str,
    anonymous_user: str,
) -> tuple[dict[str, Any], bool]:
    # Keep the historic JSON shape readable, but new chats no longer create
    # or update recommendation/route state.
    recommendation: dict[str, Any] = {"recommendation_note": ""}
    enqueue_summary = False
    with SessionLocal() as work_session:
        conversation_db = work_session.get(
            BusinessConversation,
            prepared["conversation_id"],
        )
        user_db = work_session.get(BusinessMessage, prepared["user_message_id"])
        assistant_db = work_session.get(
            BusinessMessage,
            prepared["assistant_message_id"],
        )
        if not conversation_db or not user_db or not assistant_db:
            raise RuntimeError("本地会话或消息在生成期间已不存在")
        assistant_db.content = redact_internal_ids("".join(answer_parts))
        assistant_db.status = final_status
        assistant_db.dify_task_id = dify_task_id or None
        assistant_db.dify_message_id = dify_message_id or None
        assistant_db.first_token_ms = first_token_ms
        assistant_db.total_ms = total_ms
        assistant_db.token_usage = int(usage_metadata.get("total_tokens") or 0)
        assistant_db.retriever_resources = resources
        assistant_db.recommendation = recommendation
        conversation_db.last_active_at = datetime.now(timezone.utc)
        if actual_dify_conversation_id:
            _store_segment(
                work_session,
                conversation=conversation_db,
                segment_day=prepared["segment_day"],
                dify_conversation_id=actual_dify_conversation_id,
                anonymous_user=anonymous_user,
                user_message=user_db,
                assistant_message=assistant_db,
            )
        if final_status == "completed":
            enqueue_summary = should_summarize(
                build_context(
                    work_session,
                    conversation_db,
                    user_hash,
                )
            )
        work_session.commit()
    return recommendation, enqueue_summary


def _business_chat_inputs(
    session: Session,
    *,
    user_hash: str,
    conversation_id: str,
    user_message_id: str,
    segment_day: date,
) -> tuple[dict[str, str], str]:
    # Use the current summary cursor and exclude this turn's already persisted user row.
    conversation = session.get(BusinessConversation, conversation_id)
    if conversation is None or conversation.user_hash != user_hash:
        raise ServiceError("CONVERSATION_NOT_FOUND", "历史对话不存在", 404, False)
    context = build_context(session, conversation, user_hash, exclude_message_id=user_message_id)
    # The published Start field includes the mandatory privacy instruction.
    configured_style = get_style_prompt(session, "business_answer").strip()[:_BUSINESS_STYLE_CAP]
    context.inputs.update(
        {
            "business_output_style": "\n\n".join(
                value
                for value in (
                    configured_style,
                    PUBLIC_REFERENCE_PRIVACY_INSTRUCTION,
                )
                if value
            ),
        }
    )
    segment = session.scalar(
        select(BusinessConversationSegment).where(
            BusinessConversationSegment.conversation_id == conversation.id,
            BusinessConversationSegment.segment_date == segment_day,
        )
    )
    return context.inputs, segment.dify_conversation_id if segment else ""


def prepare_business_chat(
    session: Session,
    *,
    user_id: str,
    user_hash: str,
    query: str,
    conversation_id: str | None,
    request_id: str,
    user_display_name: str = "",
    control: StreamControl | None = None,
) -> Iterator[bytes]:
    settings = get_settings()
    query = query.strip()
    if not query:
        raise ServiceError("VALIDATION_ERROR", "问题不能为空", 422, False)
    if len(query) > settings.max_query_chars:
        raise ServiceError(
            "VALIDATION_ERROR",
            f"单次问题不能超过 {settings.max_query_chars} 个字符",
            422,
            False,
        )
    redaction_rules = load_public_redaction_rules(session)
    query, dify_query = redaction_rules.business_queries(query, max_chars=settings.max_query_chars)

    from .services.tool_conversations import user_ownership_lock_key

    ownership_lock = cache.lock(user_ownership_lock_key(user_hash), ttl=600)
    ownership_state = ownership_lock.__enter__()
    if not ownership_state.acquired:
        ownership_lock.__exit__(None, None, None)
        raise ServiceError("CONFLICT", "用户数据正在清理，请稍后重试", 409, True)

    lock_context = None
    try:
        # Only ownership and identity are needed before the initial commit.
        # Leave the summary, confirmed fields and candidates for context building.
        profile_fields = load_only(BusinessProfile.user_id, BusinessProfile.display_name)
        if conversation_id:
            owned = session.execute(
                select(BusinessConversation, BusinessProfile)
                .outerjoin(
                    BusinessProfile, BusinessProfile.user_hash == BusinessConversation.user_hash
                )
                .options(load_only(BusinessConversation.id), profile_fields)
                .where(
                    BusinessConversation.id == conversation_id,
                    BusinessConversation.user_hash == user_hash,
                )
            ).one_or_none()
            if owned is None:
                raise ServiceError("CONVERSATION_NOT_FOUND", "历史对话不存在", 404, False)
            conversation, profile = owned
        else:
            profile = session.get(BusinessProfile, user_hash, options=[profile_fields])
            conversation = BusinessConversation(
                id=new_id(),
                user_hash=user_hash,
                title=query[:40] or "新对话",
                last_active_at=datetime.now(timezone.utc),
            )
            session.add(conversation)
        if profile is None:
            profile = BusinessProfile(
                user_hash=user_hash,
                user_id=user_id,
                display_name=user_display_name,
            )
            session.add(profile)
        else:
            if profile.user_id != user_id:
                profile.user_id = user_id
            if user_display_name and profile.display_name != user_display_name:
                profile.display_name = user_display_name

        lock_context = cache.lock(f"ai:conversation-lock:{conversation.id}", ttl=600)
        acquired = lock_context.__enter__()
        if not acquired:
            lock_context.__exit__(None, None, None)
            lock_context = None
            raise ServiceError("CONVERSATION_BUSY", "当前对话正在生成回答，请稍后再试", 409, True)

        user_message = BusinessMessage(
            conversation_id=conversation.id,
            role="user",
            content=query,
            status="completed",
        )
        assistant_message = BusinessMessage(
            conversation_id=conversation.id,
            role="assistant",
            content="",
            status="pending",
        )
        if conversation_id:
            conversation.last_active_at = datetime.now(timezone.utc)
        session.add_all([user_message, assistant_message])
        session.flush()
        anonymous_user = dify_user(user_id)
        prepared = {
            # The stream can cross midnight. Keep the whole turn in its initial segment.
            "segment_day": business_today(),
            "conversation_id": conversation.id,
            "user_message_id": user_message.id,
            "assistant_message_id": assistant_message.id,
        }
        session.commit()
    except Exception:
        session.rollback()
        if lock_context is not None:
            lock_context.__exit__(None, None, None)
        ownership_lock.__exit__(None, None, None)
        raise
    # The ownership gate covers selection, stream-lock acquisition and the
    # first durable local transaction.  The stream lock remains held through
    # the SSE lifecycle and is released in the stream's finalizer below.
    ownership_lock.__exit__(None, None, None)

    def stream() -> Iterator[bytes]:
        emit = SSEEmitter(request_id)
        started = time.monotonic()
        first_token_ms: int | None = None
        answer_parts: list[str] = []
        dify_task_id = ""
        dify_message_id = ""
        actual_dify_conversation_id = ""
        resources: list[dict[str, Any]] = []
        usage_metadata: dict[str, Any] = {}
        final_status = "completed"
        error_to_emit: ServiceError | None = None
        enqueue_summary = False
        task_announced = False
        final_redactor = StreamingPublicRedactor(redaction_rules.replacements)
        final_prefix_deduper: StreamingExactPrefixDeduper | None = None
        answer_phase = "unknown"
        progress_finished = False
        progress_answer_emitted = False
        progress_answer_parts: list[str] = []
        terminal_received = False

        def final_deduper() -> StreamingExactPrefixDeduper:
            nonlocal final_prefix_deduper
            if final_prefix_deduper is None:
                final_prefix_deduper = StreamingExactPrefixDeduper("".join(progress_answer_parts))
            return final_prefix_deduper

        def switch_answer_phase(phase: str) -> list[bytes]:
            nonlocal answer_phase
            if phase == answer_phase:
                return []
            events: list[bytes] = []
            if phase == "progress":
                answer_phase = phase
                events.append(
                    emit(
                        "status",
                        {
                            "code": "progress_answer_started",
                            "message": "已开始返回即时提示",
                        },
                    )
                )
            elif phase == "final":
                was_progress = answer_phase == "progress"
                answer_phase = phase
                if was_progress:
                    events.append(
                        emit(
                            "status",
                            {
                                "code": "final_answer_started",
                                "message": "已开始返回最终答案",
                            },
                        )
                    )
            return events

        try:
            yield emit(
                "request_started",
                {
                    "request_id": request_id,
                    "conversation_id": prepared["conversation_id"],
                    "message_id": prepared["assistant_message_id"],
                },
            )
            yield emit("status", {"code": "retrieving", "message": "正在检索相关资料…"})
            if control and control.cancelled:
                final_status = "stopped"
                return
            with SessionLocal() as work_session:
                inputs, actual_dify_conversation_id = _business_chat_inputs(
                    work_session,
                    user_hash=user_hash,
                    conversation_id=prepared["conversation_id"],
                    user_message_id=prepared["user_message_id"],
                    segment_day=prepared["segment_day"],
                )
                assistant = work_session.get(BusinessMessage, prepared["assistant_message_id"])
                if assistant is None or assistant.status != "pending":
                    raise ServiceError("CONFLICT", "当前回答状态已变更", 409, True)
                assistant.status = "streaming"
                work_session.commit()
            if control and control.cancelled:
                final_status = "stopped"
                return
            client = _business_client()
            original_binding = actual_dify_conversation_id
            for item in client.stream_chat(
                query=dify_query,
                user=anonymous_user,
                conversation_id=actual_dify_conversation_id,
                inputs=inputs,
            ):
                event_name = str(item.get("event") or "")
                node_id = _dify_node_id(item)
                node_phase = _answer_phase_for_node(node_id)
                data = item.get("data") or {}
                if not isinstance(data, dict):
                    raise ServiceError(
                        "DIFY_RESPONSE_INVALID", "Dify 对话返回了无效数据", 502, True
                    )
                dify_task_id = dify_task_id or str(item.get("task_id") or data.get("task_id") or "")
                dify_message_id = str(item.get("message_id") or dify_message_id)
                try:
                    actual_dify_conversation_id = chat_conversation_id(
                        actual_dify_conversation_id, item, data, limit=64
                    )
                except ServiceError:
                    # Failure history is persisted too. Do not attach an ambiguous ID.
                    actual_dify_conversation_id = original_binding
                    raise
                if dify_task_id and not task_announced and control:
                    control.register(lambda: client.stop_chat(dify_task_id, anonymous_user))
                if control and control.cancelled:
                    final_status = "stopped"
                    return
                status = check_chat_event(event_name, item, data)
                if status == "stopped":
                    raise ServiceError("DIFY_UNAVAILABLE", "Dify 生成已停止", 502, True)
                if dify_task_id and not task_announced:
                    cache.set_json(
                        f"ai:business-task:{dify_task_id}",
                        {
                            "user_hash": user_hash,
                            "dify_user": anonymous_user,
                            "kind": "business",
                            "transport": "sse",
                        },
                        ttl=600,
                    )
                    task_announced = True
                    yield emit(
                        "status",
                        {
                            "code": "task_started",
                            "message": "已开始生成",
                            "task_id": dify_task_id,
                        },
                    )

                if event_name in {"node_started", "workflow_node_started"} and node_phase:
                    for event in switch_answer_phase(node_phase):
                        yield event

                if event_name in {"message", "agent_message"}:
                    if node_phase:
                        for event in switch_answer_phase(node_phase):
                            yield event
                    elif answer_phase == "progress" and progress_finished:
                        for event in switch_answer_phase("final"):
                            yield event
                    elif answer_phase == "unknown":
                        # Older Dify versions may omit node start events for a
                        # simple one-answer path. Keep that path compatible.
                        answer_phase = "final"
                    raw_delta = str(item.get("answer") or "")
                    if raw_delta:
                        if first_token_ms is None:
                            first_token_ms = int((time.monotonic() - started) * 1000)
                        if answer_phase == "progress":
                            # The progress node is a fixed, service-controlled
                            # Answer node. Sanitize each chunk directly so its
                            # short text is not held by the streaming redactor
                            # tail and can reach the client immediately.
                            delta = publicize_internal_references(
                                redact_internal_ids(
                                    redaction_rules.sanitize_text(
                                        raw_delta,
                                        remove_urls=True,
                                    )
                                ),
                                {},
                            )
                        else:
                            delta = final_redactor.feed(raw_delta)
                        if delta:
                            if answer_phase == "final":
                                delta = final_deduper().feed(delta)
                                if delta:
                                    answer_parts.append(delta)
                                    yield emit("answer_delta", {"delta": delta})
                            elif answer_phase == "progress":
                                progress_answer_parts.append(delta)
                            if delta and answer_phase == "progress":
                                yield emit("answer_delta", {"delta": delta})
                # Dify 1.13.x emits ``node_finished`` for Chatflow node
                # completion (older clients used ``workflow_node_finished``).
                # Both forms are accepted because deployed Dify versions use
                # different completion event names for the retained progress
                # Answer node.
                elif event_name in {"workflow_node_finished", "node_finished"}:
                    if node_id == PROGRESS_ANSWER_NODE_ID:
                        progress_finished = True
                        # A few older Dify builds expose the node completion
                        # event but omit node_started. This still lets the
                        # following answer message be classified correctly.
                        for event in switch_answer_phase("progress"):
                            yield event
                        progress_output = (item.get("data") or {}).get("outputs") or {}
                        raw_progress = progress_output.get("answer")
                        if (
                            not progress_answer_emitted
                            and isinstance(raw_progress, str)
                            and raw_progress
                        ):
                            progress_answer_emitted = True
                            if first_token_ms is None:
                                first_token_ms = int((time.monotonic() - started) * 1000)
                            delta = publicize_internal_references(
                                redact_internal_ids(
                                    redaction_rules.sanitize_text(raw_progress, remove_urls=True)
                                ),
                                {},
                            )
                            if delta:
                                progress_answer_parts.append(delta)
                                yield emit("answer_delta", {"delta": delta})
                    elif node_phase == "final":
                        for event in switch_answer_phase("final"):
                            yield event
                elif event_name == "message_end":
                    terminal_received = True
                    metadata = item.get("metadata") or {}
                    raw_resources = metadata.get("retriever_resources") or []
                    if isinstance(raw_resources, list):
                        resources = [
                            redact_internal_ids_in_value(
                                redaction_rules.sanitize_value(value, remove_urls=True)
                            )
                            for value in raw_resources
                            if isinstance(value, dict)
                        ]
                    usage = metadata.get("usage") or {}
                    if isinstance(usage, dict):
                        usage_metadata = usage
                    break
            if control and control.cancelled:
                final_status = "stopped"
                return
            if not terminal_received:
                raise ServiceError(
                    "DIFY_RESPONSE_INVALID",
                    "Dify 对话流未返回成功终态",
                    502,
                    True,
                )
            final_delta = final_redactor.finish()
            final_delta = redact_internal_ids(final_delta)
            final_delta = final_deduper().feed(final_delta)
            final_delta += final_deduper().finish()
            if final_delta:
                answer_parts.append(final_delta)
                yield emit("answer_delta", {"delta": final_delta})
            if not any(part.strip() for part in answer_parts):
                raise ServiceError("DIFY_RESPONSE_INVALID", "Dify 未返回有效回答", 502, True)
        except GeneratorExit:
            final_status = "stopped"
            if control:
                control.disconnect()
            elif dify_task_id:
                try:
                    _business_client().stop_chat(dify_task_id, anonymous_user)
                except Exception:
                    logger.warning("failed to stop Dify task after client disconnect")
            raise
        except ServiceError as exc:
            if control and exc.code == "DIFY_TIMEOUT":
                control.stop()
            final_status = "failed"
            error_to_emit = exc
        except Exception:
            logger.exception("business chat stream failed", extra={"request_id": request_id})
            final_status = "failed"
            error_to_emit = ServiceError(
                "DIFY_UNAVAILABLE",
                "AI服务暂时不可用，请稍后重试",
                502,
                True,
            )
        finally:
            if control:
                control.complete()
                if control.cancelled:
                    final_status, error_to_emit = "stopped", None
            stop_key = f"ai:business-task-stopped:{dify_task_id}:{user_hash}"
            if dify_task_id and cache.get_json(stop_key):
                final_status = "stopped"
                error_to_emit = None
                cache.delete(stop_key)
            if dify_task_id:
                cache.delete(f"ai:business-task:{dify_task_id}")
            total_ms = int((time.monotonic() - started) * 1000)
            recommendation: dict[str, Any] = {}
            try:
                recommendation, enqueue_summary = _persist_business_result(
                    prepared=prepared,
                    final_status=final_status,
                    user_hash=user_hash,
                    answer_parts=answer_parts,
                    dify_task_id=dify_task_id,
                    dify_message_id=dify_message_id,
                    first_token_ms=first_token_ms,
                    total_ms=total_ms,
                    usage_metadata=usage_metadata,
                    resources=resources,
                    actual_dify_conversation_id=actual_dify_conversation_id,
                    anonymous_user=anonymous_user,
                )
                # The threshold is only known after the final assistant result
                # has been persisted.  Queue after that transaction commits so
                # the worker never observes an incomplete conversation.
                if enqueue_summary and final_status == "completed":
                    try:
                        from .tasks import summarize_conversation

                        summarize_conversation.delay(prepared["conversation_id"])
                    except Exception:
                        logger.exception("failed to enqueue summary task")
            except Exception:
                logger.exception(
                    "failed to persist business chat result",
                    extra={"request_id": request_id},
                )
                final_status = "failed"
                error_to_emit = ServiceError(
                    "DIFY_UNAVAILABLE",
                    "回答已生成但保存失败，请稍后重试",
                    503,
                    True,
                )
            finally:
                logger.info(
                    "business_chat_completed request_id=%s user_hash=%s "
                    "local_conversation_id=%s dify_conversation_id=%s "
                    "dify_message_id=%s task_id=%s first_token_ms=%s total_ms=%s "
                    "token_usage=%s retrieval_count=%s status=%s",
                    request_id,
                    user_hash,
                    prepared["conversation_id"],
                    actual_dify_conversation_id,
                    dify_message_id,
                    dify_task_id,
                    first_token_ms,
                    total_ms,
                    usage_metadata.get("total_tokens"),
                    len(resources),
                    final_status,
                )
                lock_context.__exit__(None, None, None)

        if resources:
            yield emit("retriever_resources", {"resources": resources})
        if error_to_emit:
            yield emit(
                "error",
                {
                    "code": error_to_emit.code,
                    "message": error_to_emit.message,
                    "request_id": request_id,
                    "retryable": error_to_emit.retryable,
                },
            )
            return
        yield emit(
            "message_end",
            {
                "request_id": request_id,
                "conversation_id": prepared["conversation_id"],
                "message_id": prepared["assistant_message_id"],
                "dify_message_id": dify_message_id or None,
                "task_id": dify_task_id or None,
                "status": final_status,
                "first_token_ms": first_token_ms,
                "total_ms": int((time.monotonic() - started) * 1000),
                "token_usage": usage_metadata,
            },
        )

    return stream()


def _decode_cursor(cursor: str | None) -> tuple[datetime, str] | None:
    if not cursor:
        return None
    try:
        raw = urlsafe_b64decode(cursor.encode("ascii") + b"=" * (-len(cursor) % 4))
        payload = __import__("json").loads(raw)
        return datetime.fromisoformat(payload["created_at"]), str(payload["id"])
    except Exception as exc:
        raise ServiceError("VALIDATION_ERROR", "分页游标无效", 422, False) from exc


def _encode_cursor(created_at: datetime, row_id: str) -> str:
    raw = (
        __import__("json")
        .dumps({"created_at": created_at.isoformat(), "id": row_id}, separators=(",", ":"))
        .encode("utf-8")
    )
    return urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def list_user_conversations(
    session: Session, user_hash: str, *, cursor: str | None = None, limit: int = 20
) -> dict[str, Any]:
    statement = select(BusinessConversation).where(BusinessConversation.user_hash == user_hash)
    boundary = _decode_cursor(cursor)
    if boundary:
        created_at, row_id = boundary
        statement = statement.where(
            (BusinessConversation.created_at < created_at)
            | ((BusinessConversation.created_at == created_at) & (BusinessConversation.id < row_id))
        )
    rows = list(
        session.scalars(
            statement.order_by(
                BusinessConversation.created_at.desc(), BusinessConversation.id.desc()
            ).limit(limit + 1)
        )
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    catalog_names = public_catalog_names(get_snapshot(session))
    redaction_rules = load_public_redaction_rules(session)
    items = [
        {
            "conversation_id": row.id,
            "title": publicize_internal_references(
                redaction_rules.sanitize_text(row.title),
                catalog_names,
            ),
            "last_active_at": row.last_active_at,
            "created_at": row.created_at,
        }
        for row in rows
    ]
    return {
        "items": items,
        "next_cursor": _encode_cursor(rows[-1].created_at, rows[-1].id)
        if has_more and rows
        else None,
    }


def list_conversation_messages(
    session: Session,
    user_hash: str,
    conversation_id: str,
    *,
    cursor: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    conversation = session.scalar(
        select(BusinessConversation).where(
            BusinessConversation.id == conversation_id,
            BusinessConversation.user_hash == user_hash,
        )
    )
    if conversation is None:
        raise ServiceError("CONVERSATION_NOT_FOUND", "历史对话不存在", 404, False)
    statement = select(BusinessMessage).where(BusinessMessage.conversation_id == conversation_id)
    boundary = _decode_cursor(cursor)
    if boundary:
        created_at, row_id = boundary
        statement = statement.where(
            (BusinessMessage.created_at > created_at)
            | ((BusinessMessage.created_at == created_at) & (BusinessMessage.id > row_id))
        )
    messages = list(
        session.scalars(
            statement.order_by(BusinessMessage.created_at.asc(), BusinessMessage.id.asc()).limit(
                limit + 1
            )
        )
    )
    has_more = len(messages) > limit
    messages = messages[:limit]
    snapshot = get_snapshot(session)
    catalog_names = public_catalog_names(snapshot)
    redaction_rules = load_public_redaction_rules(session)

    def _current_recommendation(value: dict[str, Any] | None) -> dict[str, Any]:
        """Never return expired or now-disabled signed course links from history."""
        recommendation = dict(value or {})
        cards: list[dict[str, Any]] = []
        for stored_card in recommendation.get("course_cards") or []:
            if not isinstance(stored_card, dict):
                continue
            course_id = str(stored_card.get("course_id") or "")
            course = (snapshot.get("courses") or {}).get(course_id)
            if not isinstance(course, dict):
                continue
            card = {key: item for key, item in course.items() if key != "official_url"}
            card["redirect_url"] = (
                f"{get_settings().public_base_url.rstrip('/')}/r/"
                f"{create_redirect_token(course_id, user_hash)}"
            )
            cards.append(card)
        if "course_cards" in recommendation:
            recommendation["course_cards"] = cards
        fallbacks = public_name_fallbacks(snapshot, recommendation=recommendation)
        recommendation["recommendation_note"] = ""
        if "expert_insight" in recommendation:
            recommendation["expert_insight"] = publicize_internal_references(
                str(recommendation["expert_insight"] or ""),
                catalog_names,
                fallbacks,
            )
        return recommendation

    items = [
        {
            "message_id": row.id,
            "role": row.role,
            "content": publicize_internal_references(
                redaction_rules.sanitize_text(
                    row.content,
                    remove_urls=True,
                ),
                catalog_names,
                public_name_fallbacks(snapshot, recommendation=row.recommendation),
            ),
            "status": row.status,
            "recommendation": redaction_rules.sanitize_value(
                _current_recommendation(row.recommendation)
            ),
            "retriever_resources": publicize_internal_references_in_value(
                redaction_rules.sanitize_value(
                    row.retriever_resources,
                    remove_urls=True,
                ),
                catalog_names,
                public_name_fallbacks(snapshot, recommendation=row.recommendation),
            ),
            "created_at": row.created_at,
        }
        for row in messages
    ]
    return {
        "items": items,
        "next_cursor": _encode_cursor(messages[-1].created_at, messages[-1].id)
        if has_more and messages
        else None,
    }


def delete_user_conversation(
    session: Session, *, user_hash: str, conversation_id: str
) -> list[tuple[str, str]]:
    lock = cache.lock(f"ai:conversation-lock:{conversation_id}", ttl=600)
    with lock as lock_state:
        if not lock_state.acquired:
            raise ServiceError("CONVERSATION_BUSY", "当前对话正在生成回答，请稍后再试", 409, True)
        conversation = session.scalar(
            select(BusinessConversation)
            .where(
                BusinessConversation.id == conversation_id,
                BusinessConversation.user_hash == user_hash,
            )
            .options(selectinload(BusinessConversation.segments))
        )
        if conversation is None:
            raise ServiceError("CONVERSATION_NOT_FOUND", "历史对话不存在", 404, False)
        targets = [
            (segment.dify_conversation_id, segment.dify_user)
            for segment in conversation.segments
            if segment.dify_conversation_id
        ]
        for dify_conversation_id, anonymous_user in targets:
            exists = session.scalar(
                select(ExternalDeletionTask).where(
                    ExternalDeletionTask.kind == "dify_conversation",
                    ExternalDeletionTask.external_id == dify_conversation_id,
                )
            )
            if exists is None:
                session.add(
                    ExternalDeletionTask(
                        kind="dify_conversation",
                        external_id=dify_conversation_id,
                        payload={"user": anonymous_user},
                    )
                )
        session.delete(conversation)
        session.commit()
    if targets:
        from .workers.tasks.maintenance import delete_dify_business_conversation

        for external_id, _ in targets:
            try:
                delete_dify_business_conversation.delay(external_id)
            except Exception:
                logger.exception("failed to dispatch durable business conversation deletion")
    return targets
