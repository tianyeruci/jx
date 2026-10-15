from __future__ import annotations

import secrets
import threading
import time
import uuid
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base

_uuid7_lock = threading.Lock()
_uuid7_last_ms = -1
_uuid7_random = 0


def new_id() -> str:
    """Return a lexicographically sortable, monotonic UUIDv7 string.

    Ordering by ``(created_at, id)`` must preserve insertion order even when a
    database driver gives all rows in one batch the same timestamp.
    """
    global _uuid7_last_ms, _uuid7_random
    now_ms = time.time_ns() // 1_000_000
    with _uuid7_lock:
        if now_ms > _uuid7_last_ms:
            _uuid7_last_ms = now_ms
            _uuid7_random = secrets.randbits(74)
        else:
            _uuid7_random = (_uuid7_random + 1) & ((1 << 74) - 1)
            if _uuid7_random == 0:
                _uuid7_last_ms += 1
        random_bits = _uuid7_random
        timestamp_ms = _uuid7_last_ms
    value = (timestamp_ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76
    value |= ((random_bits >> 62) & 0xFFF) << 64
    value |= 0b10 << 62
    value |= random_bits & ((1 << 62) - 1)
    return str(uuid.UUID(int=value))


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class BusinessProfile(Base, TimestampMixin):
    __tablename__ = "business_profile"

    user_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Keep the internal hash for existing relationships, while retaining the
    # administrator-visible source identifier for audit views.
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True, index=True)
    confirmed: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    candidates: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    display_name: Mapped[str] = mapped_column(String(120), default="", index=True)


class BusinessConversation(Base, TimestampMixin):
    __tablename__ = "business_conversation"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_hash: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(120), default="新对话")
    summary: Mapped[str] = mapped_column(Text, default="")
    summary_through_message_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    summary_gap: Mapped[bool] = mapped_column(Boolean, default=False)
    last_active_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )

    messages: Mapped[list["BusinessMessage"]] = relationship(
        back_populates="conversation", cascade="all, delete-orphan"
    )
    segments: Mapped[list["BusinessConversationSegment"]] = relationship(
        back_populates="conversation", cascade="all, delete-orphan"
    )


class BusinessConversationSegment(Base, TimestampMixin):
    __tablename__ = "business_conversation_segment"
    __table_args__ = (
        UniqueConstraint("conversation_id", "segment_date", name="uq_conversation_segment_date"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("business_conversation.id", ondelete="CASCADE"), index=True
    )
    segment_date: Mapped[date] = mapped_column(Date, index=True)
    dify_conversation_id: Mapped[str] = mapped_column(String(64), index=True)
    dify_user: Mapped[str] = mapped_column(String(64))
    last_message_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    conversation: Mapped[BusinessConversation] = relationship(back_populates="segments")


class BusinessMessage(Base, TimestampMixin):
    __tablename__ = "business_message"
    __table_args__ = (
        Index(
            "ix_business_message_context_cursor",
            "conversation_id",
            "status",
            "created_at",
            "id",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("business_conversation.id", ondelete="CASCADE"), index=True
    )
    segment_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("business_conversation_segment.id", ondelete="SET NULL"),
        nullable=True,
    )
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    dify_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    dify_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    token_usage: Mapped[int] = mapped_column(Integer, default=0)
    first_token_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    recommendation: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    retriever_resources: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    feedback: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    conversation: Mapped[BusinessConversation] = relationship(back_populates="messages")


class LearningRouteProgress(Base, TimestampMixin):
    __tablename__ = "learning_route_progress"
    __table_args__ = (UniqueConstraint("user_hash", "route_id", name="uq_user_route_progress"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_hash: Mapped[str] = mapped_column(String(64), index=True)
    route_id: Mapped[str] = mapped_column(String(100), index=True)
    current_stage_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="pending_route")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Course(Base, TimestampMixin):
    __tablename__ = "course"

    course_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    direction: Mapped[str] = mapped_column(String(100), index=True)
    description: Mapped[str] = mapped_column(Text)
    official_url: Mapped[str] = mapped_column(Text)
    stage: Mapped[str] = mapped_column(String(100), default="", index=True)
    source_platform: Mapped[str] = mapped_column(String(100), default="小鹅通", index=True)
    series_name: Mapped[str | None] = mapped_column(String(200), nullable=True, index=True)
    published_at: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    # This timestamp is assigned only when the stable course ID first enters
    # the authority database.  It must not move when an administrator edits a
    # course, otherwise "latest" would silently mean "last edited".
    first_imported_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    prerequisite_course_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    review_status: Mapped[str] = mapped_column(String(32), default="approved", index=True)
    optional_data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    source_file: Mapped[str] = mapped_column(String(300), default="")
    dify_document_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class CourseCollection(Base, TimestampMixin):
    """Internal, deterministic grouping of related course cards.

    Collections are deliberately not part of the public API.  They provide a
    stable authority for matching a user's collection query without making the
    Dify knowledge base depend on an additional document type.
    """

    __tablename__ = "course_collection"

    collection_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    raw_title: Mapped[str] = mapped_column(String(300), default="")
    declared_lessons: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    entry_course_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    review_status: Mapped[str] = mapped_column(String(32), default="approved", index=True)
    source_file: Mapped[str] = mapped_column(String(300), default="")
    warnings: Mapped[list[str]] = mapped_column(JSON, default=list)

    members: Mapped[list["CourseCollectionMember"]] = relationship(
        back_populates="collection", cascade="all, delete-orphan"
    )


class CourseCollectionMember(Base, TimestampMixin):
    """Ordered membership; ``is_entry`` marks a linked collection landing card."""

    __tablename__ = "course_collection_member"
    __table_args__ = (
        UniqueConstraint("collection_id", "course_id", name="uq_course_collection_course"),
        UniqueConstraint("collection_id", "order_rank", name="uq_course_collection_order"),
        Index("ix_course_collection_member_course", "course_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    collection_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("course_collection.collection_id", ondelete="CASCADE"), index=True
    )
    course_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("course.course_id", ondelete="CASCADE"), index=True
    )
    order_rank: Mapped[int] = mapped_column(Integer)
    is_entry: Mapped[bool] = mapped_column(Boolean, default=False)

    collection: Mapped[CourseCollection] = relationship(back_populates="members")


class LearningRoute(Base, TimestampMixin):
    __tablename__ = "learning_route"

    route_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    direction: Mapped[str] = mapped_column(String(100), index=True)
    target: Mapped[str] = mapped_column(Text)
    stages: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    review_status: Mapped[str] = mapped_column(String(32), default="approved", index=True)
    source_file: Mapped[str] = mapped_column(String(300), default="")
    dify_document_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class CourseDirection(Base, TimestampMixin):
    __tablename__ = "course_direction"

    code: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    aliases: Mapped[list[str]] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    review_status: Mapped[str] = mapped_column(String(32), default="approved", index=True)
    approved_by: Mapped[str] = mapped_column(String(100), default="admin")


class CourseClickDaily(Base, TimestampMixin):
    __tablename__ = "course_click_daily"
    __table_args__ = (UniqueConstraint("course_id", "click_date", name="uq_course_click_date"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    course_id: Mapped[str] = mapped_column(String(100), index=True)
    click_date: Mapped[date] = mapped_column(Date, index=True)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    unique_users: Mapped[int] = mapped_column(Integer, default=0)


class CleaningBatch(Base, TimestampMixin):
    __tablename__ = "cleaning_batch"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    strategy_code: Mapped[str] = mapped_column(String(100))
    knowledge_base_code: Mapped[str] = mapped_column(String(100))
    upload_mode: Mapped[str] = mapped_column(String(16), default="cleaned")
    status: Mapped[str] = mapped_column(String(32), default="processing", index=True)
    common_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    build_version: Mapped[str] = mapped_column(String(100), default="development")
    spec_revision: Mapped[str] = mapped_column(String(64), default="cleaning-v2")

    files: Mapped[list["CleaningFile"]] = relationship(
        back_populates="batch", cascade="all, delete-orphan"
    )
    model_tasks: Mapped[list["ModelCleaningTask"]] = relationship(
        back_populates="batch", cascade="all, delete-orphan"
    )


class CleaningFile(Base, TimestampMixin):
    __tablename__ = "cleaning_file"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    batch_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cleaning_batch.id", ondelete="CASCADE"), index=True
    )
    original_filename: Mapped[str] = mapped_column(String(500))
    storage_filename: Mapped[str] = mapped_column(String(100))
    extension: Mapped[str] = mapped_column(String(20))
    source_sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    stage: Mapped[str] = mapped_column(String(32), default="upload")
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    replace_document_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    source_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    source_deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Normalized administrative filename used for upload-time duplicate
    # protection.  It is deliberately local-only and never sent to Dify.
    source_name_key: Mapped[str | None] = mapped_column(String(500), nullable=True, index=True)
    # Set only after an explicit source-level delete has completed (or been
    # tombstoned for retry), allowing a deliberate re-upload of the same name.
    dedupe_released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    source_delete_generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    source_delete_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    batch: Mapped[CleaningBatch] = relationship(back_populates="files")
    documents: Mapped[list["CleaningDocument"]] = relationship(
        back_populates="file", cascade="all, delete-orphan"
    )
    publication_shards: Mapped[list["DifyPublicationShard"]] = relationship(
        back_populates="file", cascade="all, delete-orphan"
    )


class CleaningDocument(Base, TimestampMixin):
    __tablename__ = "cleaning_document"
    __table_args__ = (
        UniqueConstraint("file_id", "sequence", name="uq_cleaning_document_file_sequence"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    file_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cleaning_file.id", ondelete="CASCADE"), index=True
    )
    sequence: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(300))
    dify_document_name: Mapped[str] = mapped_column(String(300))
    dify_document_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    dify_batch_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    document_key: Mapped[str] = mapped_column(String(120), default="", index=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    stage: Mapped[str] = mapped_column(String(32), default="pending")
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    content_sha256: Mapped[str] = mapped_column(String(64), default="")
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    chunking_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    audit_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    warnings_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    cleaned_markdown: Mapped[str] = mapped_column(Text, default="")
    review_revision: Mapped[int] = mapped_column(Integer, default=0)
    retryable: Mapped[bool] = mapped_column(Boolean, default=False)
    remote_parent_count: Mapped[int] = mapped_column(Integer, default=0)
    remote_child_count: Mapped[int] = mapped_column(Integer, default=0)
    remote_deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    shard_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("dify_publication_shard.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    shard_parent_index: Mapped[int | None] = mapped_column(Integer, nullable=True)

    file: Mapped[CleaningFile] = relationship(back_populates="documents")
    publication_shard: Mapped["DifyPublicationShard | None"] = relationship(
        back_populates="documents"
    )


class ModelCleaningTask(Base, TimestampMixin):
    __tablename__ = "model_cleaning_task"
    __table_args__ = (
        UniqueConstraint(
            "batch_id",
            "prompt_version",
            "candidate_fingerprint",
            name="uq_model_cleaning_task_fingerprint",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    batch_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cleaning_batch.id", ondelete="CASCADE"), index=True
    )
    mode: Mapped[str] = mapped_column(String(16), index=True)
    model: Mapped[str] = mapped_column(String(100), default="qwen-plus")
    prompt_version: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(40), index=True)
    candidate_fingerprint: Mapped[str] = mapped_column(String(64))
    candidate_count: Mapped[int] = mapped_column(Integer, default=0)
    estimated_input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    estimated_output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    estimated_cost_low: Mapped[str] = mapped_column(String(40), default="0")
    estimated_cost_high: Mapped[str] = mapped_column(String(40), default="0")
    price_version: Mapped[str] = mapped_column(String(100), default="")
    price_effective_date: Mapped[str] = mapped_column(String(32), default="")
    price_valid_until: Mapped[str] = mapped_column(String(32), default="")
    approval_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_batch_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    provider_batch_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    provider_input_file_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    provider_output_file_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    provider_error_file_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    result_counts: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    actual_usage: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    cleanup_status: Mapped[str] = mapped_column(String(32), default="not_started")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    last_error: Mapped[str] = mapped_column(Text, default="")

    batch: Mapped[CleaningBatch] = relationship(back_populates="model_tasks")


class DifyPublicationShard(Base, TimestampMixin):
    __tablename__ = "dify_publication_shard"
    __table_args__ = (
        UniqueConstraint("file_id", "shard_index", name="uq_dify_shard_file_index"),
        UniqueConstraint("file_id", "content_sha256", name="uq_dify_shard_file_content"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    file_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cleaning_file.id", ondelete="CASCADE"), index=True
    )
    shard_index: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(40), default="shard_pending", index=True)
    item_count: Mapped[int] = mapped_column(Integer, default=0)
    content_bytes: Mapped[int] = mapped_column(Integer, default=0)
    content_sha256: Mapped[str] = mapped_column(String(64))
    markdown: Mapped[str] = mapped_column(Text)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    dify_document_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    dify_batch_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    remote_deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    remote_parent_count: Mapped[int] = mapped_column(Integer, default=0)
    remote_child_count: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")

    file: Mapped[CleaningFile] = relationship(back_populates="publication_shards")
    documents: Mapped[list[CleaningDocument]] = relationship(back_populates="publication_shard")


class CleaningOperation(Base, TimestampMixin):
    __tablename__ = "cleaning_operation"
    __table_args__ = (
        UniqueConstraint("operation_key", name="uq_cleaning_operation_key"),
        UniqueConstraint("operation_token", name="uq_cleaning_operation_token"),
        Index("ix_cleaning_operation_owner", "owner_type", "owner_id"),
        Index("ix_cleaning_operation_batch", "batch_id"),
        Index("ix_cleaning_operation_state", "state"),
        Index("ix_cleaning_operation_admission_day", "admission_day"),
        Index("ix_cleaning_operation_acceptance_run", "acceptance_run_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    operation_key: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_token: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    owner_type: Mapped[str] = mapped_column(String(40), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(100), nullable=False)
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_marker: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    provider_resource_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="prepared")
    resolution: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    business_applied_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    reserved_cost_high: Mapped[Any] = mapped_column(Numeric(18, 6), nullable=False, default=0)
    actual_cost: Mapped[Any | None] = mapped_column(Numeric(18, 6), nullable=True)
    cost_state: Mapped[str] = mapped_column(String(16), nullable=False, default="none")
    admission_day: Mapped[date | None] = mapped_column(Date, nullable=True)
    price_model: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    price_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    price_currency: Mapped[str] = mapped_column(String(16), nullable=False, default="CNY")
    input_price_per_million: Mapped[Any | None] = mapped_column(Numeric(18, 8), nullable=True)
    output_price_per_million: Mapped[Any | None] = mapped_column(Numeric(18, 8), nullable=True)
    price_version: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    price_effective_date: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    price_valid_until: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    input_token_ceiling: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_token_ceiling: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    acceptance_run_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    acceptance_run_fingerprint: Mapped[str | None] = mapped_column(String(128), nullable=True)
    acceptance_run_limit: Mapped[Any | None] = mapped_column(Numeric(18, 6), nullable=True)
    reconciliation_evidence_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ExternalDeletionTask(Base, TimestampMixin):
    __tablename__ = "external_deletion_task"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(String(50))
    external_id: Mapped[str] = mapped_column(String(100), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    last_error: Mapped[str] = mapped_column(Text, default="")
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    __table_args__ = (UniqueConstraint("kind", "external_id", name="uq_external_deletion_kind_id"),)


class ToolConversation(Base, TimestampMixin):
    __tablename__ = "tool_conversation"
    __table_args__ = (UniqueConstraint("user_hash", "kind", name="uq_tool_conversation_user_kind"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_hash: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    tool_type: Mapped[str] = mapped_column(String(32))
    output_format: Mapped[str] = mapped_column(String(64), default="article")
    dify_conversation_id: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    last_active_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    messages: Mapped[list["ToolMessage"]] = relationship(
        back_populates="conversation", cascade="all, delete-orphan"
    )


class ToolMessage(Base, TimestampMixin):
    __tablename__ = "tool_message"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tool_conversation.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="completed")
    dify_task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    conversation: Mapped[ToolConversation] = relationship(back_populates="messages")


class SystemEventLog(Base):
    __tablename__ = "system_event_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    level: Mapped[str] = mapped_column(String(16), index=True)
    category: Mapped[str] = mapped_column(String(32), index=True)
    component: Mapped[str] = mapped_column(String(64), index=True)
    event_code: Mapped[str] = mapped_column(String(100), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True)
    request_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    actor_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    resource_type: Mapped[str] = mapped_column(String(64), default="", index=True)
    resource_id: Mapped[str] = mapped_column(String(100), default="", index=True)
    message: Mapped[str] = mapped_column(String(1000), default="")
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    build_version: Mapped[str] = mapped_column(String(100), default="development")


class AdminSetting(Base, TimestampMixin):
    __tablename__ = "admin_setting"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class AIStyleSetting(Base, TimestampMixin):
    __tablename__ = "ai_style_setting"

    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    style_prompt: Mapped[str] = mapped_column(Text, default="")
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[str] = mapped_column(String(64), default="admin")
