from __future__ import annotations

import re
from datetime import timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..cache import cache
from ..errors import ServiceError
from ..models import ExternalDeletionTask, ToolConversation, ToolMessage
from ..security import user_hash
from ..timeutil import BUSINESS_TIMEZONE, business_today

KINDS = {"moments": {"sales", "seeding", "polish"}, "writing": {"polish", "expand"}}
GUIDES = {
    "moments": "把你今天想卖的产品、活动或者素材发给我，我直接帮你写。",
    "writing": "把你的主题、经历、素材或者零散想法发给我，我帮你整理成一篇完整文章。",
}
RESET_PHRASES = {
    "新对话",
    "开启新对话",
    "开始新对话",
    "新建对话",
    "重新开始对话",
    "重新开启对话",
    "重开对话",
}


def user_ownership_lock_key(user_hash_value: str) -> str:
    return f"ai:user-ownership:{user_hash_value}"


def conversation_lock_key(user_id: str, kind: str) -> str:
    return f"ai:tool-conversation:{user_hash(user_id)}:{validate_kind(kind)}"


def validate_kind(kind: str) -> str:
    if kind not in KINDS:
        raise ServiceError("VALIDATION_ERROR", "未知的工具类型", 404, False)
    return kind


def validate_type(kind: str, value: str) -> str:
    validate_kind(kind)
    if value not in KINDS[kind]:
        raise ServiceError("VALIDATION_ERROR", "工具创作类型不合法", 422, False)
    return value


def _queue_external_deletion(
    session: Session, *, kind: str, external_id: str, payload: dict
) -> None:
    """Register one precise remote deletion without creating duplicate tasks."""
    if not external_id:
        return
    exists = session.scalar(
        select(ExternalDeletionTask).where(
            ExternalDeletionTask.kind == kind,
            ExternalDeletionTask.external_id == external_id,
        )
    )
    if exists is None:
        session.add(
            ExternalDeletionTask(
                kind=kind,
                external_id=external_id,
                payload=payload,
            )
        )


def _current_unlocked(session: Session, user_id: str, kind: str) -> ToolConversation | None:
    row = session.scalar(
        select(ToolConversation).where(
            ToolConversation.user_hash == user_hash(user_id),
            ToolConversation.kind == validate_kind(kind),
            ToolConversation.status == "active",
        )
    )
    if row is None or row.last_active_at is None:
        return row
    last_active = row.last_active_at
    if last_active.tzinfo is None:
        last_active = last_active.replace(tzinfo=timezone.utc)
    if last_active.astimezone(BUSINESS_TIMEZONE).date() >= business_today():
        return row
    if row.dify_conversation_id:
        _queue_external_deletion(
            session,
            kind="dify_tool_conversation",
            external_id=row.dify_conversation_id,
            payload={"kind": kind, "user": f"u_{row.user_hash[:40]}"},
        )
    session.delete(row)
    session.commit()
    return None


def public(row: ToolConversation | None) -> dict:
    if not row:
        return {
            "conversation_id": None,
            "kind": None,
            "type": None,
            "output_format": None,
            "guide": None,
        }
    return {
        "conversation_id": row.id,
        "kind": row.kind,
        "type": row.tool_type,
        "output_format": row.output_format,
        "guide": GUIDES[row.kind],
    }


def current(session: Session, user_id: str, kind: str) -> dict:
    with cache.lock(user_ownership_lock_key(user_hash(user_id)), ttl=600) as ownership:
        if not ownership.acquired:
            raise ServiceError("CONFLICT", "用户数据正在清理，请稍后重试", 409, True)
        with cache.lock(conversation_lock_key(user_id, kind), ttl=600) as stream:
            if not stream.acquired:
                raise ServiceError("CONFLICT", "当前会话正在生成，请稍后重试", 409, True)
            return public(_current_unlocked(session, user_id, kind))


def _create_locked(
    session: Session, user_id: str, kind: str, tool_type: str, output_format: str = "article"
) -> dict:
    validate_type(kind, tool_type)
    if kind == "moments" and output_format != "article":
        raise ServiceError("VALIDATION_ERROR", "朋友圈不支持该输出格式", 422, False)
    with cache.lock(conversation_lock_key(user_id, kind), ttl=600) as lock_state:
        if not lock_state.acquired:
            raise ServiceError("CONFLICT", "当前会话正在生成，请稍后重试", 409, True)
        row = _current_unlocked(session, user_id, kind)
        if row:
            if row.tool_type != tool_type or row.output_format != output_format:
                raise ServiceError("CONFLICT", "当前会话类型不可修改，请先开启新会话", 409, False)
            return public(row)
        row = ToolConversation(
            user_hash=user_hash(user_id),
            kind=kind,
            tool_type=tool_type,
            output_format=output_format,
        )
        session.add(row)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            row = _current_unlocked(session, user_id, kind)
            if row is None:
                raise
            if row.tool_type != tool_type or row.output_format != output_format:
                raise ServiceError("CONFLICT", "当前会话类型不可修改，请先开启新会话", 409, False)
        return public(row)


def create(
    session: Session, user_id: str, kind: str, tool_type: str, output_format: str = "article"
) -> dict:
    with cache.lock(user_ownership_lock_key(user_hash(user_id)), ttl=600) as lock_state:
        if not lock_state.acquired:
            raise ServiceError("CONFLICT", "用户数据正在清理，请稍后重试", 409, True)
        return _create_locked(session, user_id, kind, tool_type, output_format)


def owned(session: Session, user_id: str, kind: str, conversation_id: str) -> ToolConversation:
    with cache.lock(user_ownership_lock_key(user_hash(user_id)), ttl=600) as ownership:
        if not ownership.acquired:
            raise ServiceError("CONFLICT", "用户数据正在清理，请稍后重试", 409, True)
        with cache.lock(conversation_lock_key(user_id, kind), ttl=600) as stream:
            if not stream.acquired:
                raise ServiceError("CONFLICT", "当前会话正在生成，请稍后重试", 409, True)
            row = _current_unlocked(session, user_id, kind)
            if row is None or row.id != conversation_id:
                raise ServiceError("NOT_FOUND", "会话不存在或无权访问", 404, False)
            return row


def _reset_locked(
    session: Session, user_id: str, kind: str, conversation_id: str | None = None
) -> dict:
    validate_kind(kind)
    with cache.lock(conversation_lock_key(user_id, kind), ttl=600) as lock_state:
        if not lock_state.acquired:
            raise ServiceError("CONFLICT", "当前会话正在生成，请稍后重试", 409, True)
        row = _current_unlocked(session, user_id, kind)
        if conversation_id and (row is None or row.id != conversation_id):
            raise ServiceError("NOT_FOUND", "会话不存在或无权访问", 404, False)
        if row:
            row.status = "closed"
            session.query(ToolMessage).filter(ToolMessage.conversation_id == row.id).delete()
            # The unique `(user_hash, kind)` key means the replacement session
            # cannot be inserted while the old row remains. Queue the exact
            # remote ID before removing the local mapping.
            if row.dify_conversation_id:
                _queue_external_deletion(
                    session,
                    kind="dify_tool_conversation",
                    external_id=row.dify_conversation_id,
                    payload={"kind": kind, "user": f"u_{row.user_hash[:40]}"},
                )
            session.delete(row)
            session.commit()
        return {
            "message": "已开启新会话",
            "conversation_id": None,
            "kind": kind,
            "type": None,
            "output_format": None,
            "guide": None,
        }


def reset(session: Session, user_id: str, kind: str, conversation_id: str | None = None) -> dict:
    with cache.lock(user_ownership_lock_key(user_hash(user_id)), ttl=600) as lock_state:
        if not lock_state.acquired:
            raise ServiceError("CONFLICT", "用户数据正在清理，请稍后重试", 409, True)
        return _reset_locked(session, user_id, kind, conversation_id)


def is_reset_intent(value: str) -> bool:
    normalized = re.sub(r"[\s。！？!?；;，,、]+$", "", value.strip())
    return normalized in RESET_PHRASES
