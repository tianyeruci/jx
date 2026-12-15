from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import String, cast, delete, select, update

from knowledge_cleaner.dify import DifyKnowledgeClient

from ...cache import cache
from ...cleaning import active_batch_model_task, maintain_conversion_markdown_artifacts
from ...cleaning_operations import mark_business_applied
from ...config import get_settings
from ...context import messages_after_summary
from ...db import SessionLocal
from ...dify import DifyAppClient
from ...model_cleaning import (
    BailianClient,
    get_provider_batch_ids,
)
from ...models import (
    BusinessConversation,
    BusinessConversationSegment,
    BusinessMessage,
    CleaningBatch,
    CleaningDocument,
    CleaningFile,
    CleaningOperation,
    Course,
    CourseClickDaily,
    DifyPublicationShard,
    ExternalDeletionTask,
    ModelCleaningTask,
    SystemEventLog,
    ToolConversation,
    ToolMessage,
)
from ...services.admin_settings import get_history_retention_days
from ...services.bailian_cleanup import (
    capture_cancelled_receipts,
    cleanup_batch_ids,
    clear_successful_bailian_file_tasks,
    ensure_bailian_cleanup_tasks,
    pending_batch_receipts,
    unresolved_batch_receipts,
)
from ...services.observability.events import record_event, safe_exception_message
from ..celery_app import celery_app
from .cleaning import (
    _finish_batch,
    _refresh_file_state,
    _remove_or_disable_document,
    process_cleaning_file,
)
from .ocr import process_ocr_cleaning_file
from .summary import _summarize_sync

logger = logging.getLogger(__name__)
settings = get_settings()
_EXTERNAL_DELETION_BATCH_LIMIT = 200
_EXTERNAL_DELETION_FETCH_LIMIT = 1000
_EXTERNAL_DELETION_PER_KIND_QUOTA = 50
_EXTERNAL_DELETION_MAX_AUTO_ATTEMPTS = 3


def _cleanup_model_review_artifacts() -> dict[str, int]:
    from .model_cleaning import _review_artifact_lock_key

    root = settings.audit_root.resolve() / "model-review"
    if root.is_symlink() or not root.is_dir():
        return {"deleted": 0, "bytes": 0}
    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.model_review_retention_days)
    with SessionLocal() as session:
        active = set(
            session.scalars(
                select(CleaningDocument.id).where(CleaningDocument.status == "review_required")
            )
        )
    candidates = []
    total = deleted = 0
    for path in root.glob("*.json"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            if stat.st_size > 16 * 1024 * 1024:
                logger.warning("oversize model review artifact retained")
                continue
            data = json.loads(path.read_bytes())
            entries = data.get("entries") if isinstance(data, dict) else None
            if (
                not isinstance(entries, list)
                or not entries
                or not all(
                    isinstance(entry, dict)
                    and isinstance(entry.get("document_id"), str)
                    and entry["document_id"]
                    for entry in entries
                )
            ):
                continue
            total += stat.st_size
            if not any(entry["document_id"] in active for entry in entries):
                candidates.append((stat.st_mtime_ns, path, stat))
        except (OSError, ValueError, RecursionError):
            logger.warning("invalid or inaccessible model review artifact retained")
    for _, path, previous in sorted(candidates):
        if previous.st_mtime >= cutoff.timestamp() and total <= settings.model_review_max_bytes:
            break
        try:
            # The writer can atomically replace a file while the cleanup job scans the folder.
            with cache.lock(_review_artifact_lock_key(path), ttl=120) as acquired:
                if not acquired or path.is_symlink():
                    continue
                current = path.stat()
                if (previous.st_ino, previous.st_mtime_ns, previous.st_size) != (
                    current.st_ino,
                    current.st_mtime_ns,
                    current.st_size,
                ):
                    continue
                path.unlink()
                total -= previous.st_size
                deleted += 1
        except OSError:
            logger.warning("model review artifact quota cleanup skipped")
    return {"deleted": deleted, "bytes": total}


@celery_app.task(name="ai_management.cleanup_tool_conversations")
def _cleanup_tool_conversations() -> dict[str, int]:
    """Remove closed moments/writing sessions and their exact Dify records.

    This task is deliberately separate from the business history retention
    task.  A failed remote delete is retained as an exact retry item while the
    local session is still removed, so a second midnight run is idempotent.
    """
    deleted = 0
    queued = 0
    with SessionLocal() as session:
        rows = session.scalars(
            select(ToolConversation).where(ToolConversation.status == "closed").limit(200)
        ).all()
        for row in rows:
            if row.dify_conversation_id:
                try:
                    key = (
                        settings.dify_moments_app_api_key
                        if row.kind == "moments"
                        else settings.dify_writing_app_api_key
                    )
                    DifyAppClient(settings.dify_url, key).delete_conversation(
                        row.dify_conversation_id, f"u_{row.user_hash[:40]}"
                    )
                except Exception as exc:
                    exists = session.scalar(
                        select(ExternalDeletionTask).where(
                            ExternalDeletionTask.kind == "dify_tool_conversation",
                            ExternalDeletionTask.external_id == row.dify_conversation_id,
                        )
                    )
                    if exists is None:
                        session.add(
                            ExternalDeletionTask(
                                kind="dify_tool_conversation",
                                external_id=row.dify_conversation_id,
                                payload={"kind": row.kind, "user": f"u_{row.user_hash[:40]}"},
                                last_error=str(exc)[:1000],
                            )
                        )
                        queued += 1
            session.delete(row)
            deleted += 1
        # Keep the latest active session mapping for continuity, but never
        # retain local message正文 across the midnight boundary.
        active_rows = session.scalars(
            select(ToolConversation).where(ToolConversation.status == "active").limit(200)
        ).all()
        for row in active_rows:
            session.query(ToolMessage).filter(ToolMessage.conversation_id == row.id).delete()
        # Reset requests remove the local mapping immediately and leave an
        # exact external-deletion item.  Process those tool-only items in the
        # same midnight window so Dify memory follows the local retention
        # boundary instead of waiting for the business 02:00 maintenance.
        pending = session.scalars(
            select(ExternalDeletionTask).where(
                ExternalDeletionTask.kind == "dify_tool_conversation"
            )
        ).all()
        for task in pending:
            payload = task.payload or {}
            tool_kind = str(payload.get("kind") or "")
            if tool_kind not in {"moments", "writing"}:
                task.last_error = "工具会话删除任务缺少合法 kind"
                continue
            key = (
                settings.dify_moments_app_api_key
                if tool_kind == "moments"
                else settings.dify_writing_app_api_key
            )
            try:
                DifyAppClient(settings.dify_url, key).delete_conversation(
                    task.external_id, str(payload.get("user") or "")
                )
            except Exception as exc:
                task.last_error = str(exc)[:1000]
                continue
            session.delete(task)
        session.commit()
    return {"deleted": deleted, "queued": queued}


def _model_task_cleanup_file_ids(task: ModelCleaningTask) -> set[str]:
    file_ids = {
        str(file_id)
        for file_id in (
            *(task.provider_input_file_ids or []),
            *(task.provider_output_file_ids or []),
            *(task.provider_error_file_ids or []),
        )
        if file_id
    }
    terminal_batches = (task.result_counts or {}).get("provider_terminal_batches", {})
    if isinstance(terminal_batches, dict):
        for status in terminal_batches.values():
            if not isinstance(status, dict):
                continue
            for field in ("output_file_id", "error_file_id"):
                if status.get(field):
                    file_ids.add(str(status[field]))
    return file_ids


def _has_provider_refs():
    # JSON (not JSONB) has no equality operator in PostgreSQL.
    return (
        ModelCleaningTask.provider_batch_id.is_not(None)
        | cast(ModelCleaningTask.provider_batch_ids, String).not_in(("[]", "null"))
        | cast(ModelCleaningTask.provider_input_file_ids, String).not_in(("[]", "null"))
        | cast(ModelCleaningTask.provider_output_file_ids, String).not_in(("[]", "null"))
        | cast(ModelCleaningTask.provider_error_file_ids, String).not_in(("[]", "null"))
        | cast(ModelCleaningTask.result_counts["provider_terminal_batches"], String).not_in(
            ("{}", "null")
        )
    )


def _cleanup_permitted():
    owner = ModelCleaningTask
    return (
        (
            owner.status.in_(("completed", "cancelled", "failed"))
            | ((owner.status == "awaiting_approval") & (owner.cleanup_status == "pending_retry"))
        )
        & ((owner.lease_token.is_(None)) | (owner.lease_expires_at <= datetime.now(timezone.utc)))
        & (owner.cleanup_status != "manual_intervention_required")
        & ~unresolved_batch_receipts(owner)
    )


def _cleanup_owner(session, item: ExternalDeletionTask) -> tuple[bool, ModelCleaningTask | None]:
    if item.kind not in ("bailian_batch", "bailian_file"):
        return True, None
    owner_id = (item.payload or {}).get("model_task_id")
    if not owner_id:
        return True, None
    row = session.scalar(
        select(ModelCleaningTask)
        .where(ModelCleaningTask.id == owner_id, _cleanup_permitted())
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if row is None:
        # A locked, validating or still submitting owner is not an orphan.
        return session.scalar(
            select(ModelCleaningTask.id).where(ModelCleaningTask.id == owner_id)
        ) is None, None
    # The eligibility query excluded live leases and this row is locked.
    # Retire an expired admin claim so the settled owner can age out.
    if row.status == "cancelled" and row.lease_expires_at is not None:
        row.lease_token = None
        row.lease_expires_at = None
    return True, row


def _remaining_provider_batches(session, owner, item, file_ids: set[str]) -> bool:
    """A shared input must survive until every owning batch has become terminal."""
    remaining = sorted(set(cleanup_batch_ids(owner)) - {item.external_id})
    owner.provider_batch_ids = remaining
    owner.provider_batch_id = remaining[0] if remaining else None
    if not remaining:
        return False
    ensure_bailian_cleanup_tasks(
        session,
        owner,
        provider_batch_ids=remaining,
        provider_file_ids=file_ids,
        include_file_tasks=False,
    )
    return True


def _settle_provider_cleanup(session, owner: ModelCleaningTask) -> None:
    session.flush()
    pending = session.scalar(
        select(ExternalDeletionTask.id)
        .where(
            ExternalDeletionTask.kind.in_(("bailian_batch", "bailian_file")),
            ExternalDeletionTask.payload["model_task_id"].as_string() == owner.id,
        )
        .limit(1)
    )
    owner.cleanup_status = "pending_retry" if pending or cleanup_batch_ids(owner) else "completed"
    if owner.cleanup_status == "completed":
        owner.provider_input_file_ids = []
        owner.provider_output_file_ids = []
        owner.provider_error_file_ids = []


def _reconcile_model_cleanup_work(session) -> None:
    """Rebuild missing exact Bailian cleanup work after a local crash."""

    tasks = list(
        session.scalars(
            select(ModelCleaningTask)
            .where(
                _cleanup_permitted(),
                (
                    ((ModelCleaningTask.cleanup_status != "completed") & _has_provider_refs())
                    | (
                        (ModelCleaningTask.status == "cancelled")
                        & (ModelCleaningTask.mode == "batch")
                        & pending_batch_receipts(ModelCleaningTask).exists()
                    )
                ),
            )
            .order_by(ModelCleaningTask.updated_at, ModelCleaningTask.id)
            .limit(_EXTERNAL_DELETION_FETCH_LIMIT)
            .with_for_update(skip_locked=True)
        )
    )
    for task in tasks:
        new_receipts = (
            task.status == "cancelled"
            and task.mode == "batch"
            and session.scalar(select(pending_batch_receipts(task).exists()))
        )
        if new_receipts and not capture_cancelled_receipts(session, task):
            continue
        provider_batch_ids = cleanup_batch_ids(task)
        file_ids = _model_task_cleanup_file_ids(task)
        if not provider_batch_ids and not file_ids:
            continue
        if (
            not new_receipts
            and not provider_batch_ids
            and session.scalar(
                select(ExternalDeletionTask.id)
                .where(
                    ExternalDeletionTask.kind.in_(("bailian_file", "bailian_batch")),
                    ExternalDeletionTask.payload["model_task_id"].as_string() == task.id,
                )
                .limit(1)
            )
        ):
            # A terminal batch has handed its exact remaining resources to the retry queue.
            continue
        ensure_bailian_cleanup_tasks(
            session,
            task,
            provider_batch_ids=provider_batch_ids,
            provider_file_ids=file_ids,
            include_file_tasks=not provider_batch_ids,
            last_error="维护任务从本地状态重建供应商清理工作",
        )


def _select_fair_external_deletion_tasks(session) -> list[ExternalDeletionTask]:
    candidates = list(
        session.scalars(
            select(ExternalDeletionTask)
            .where(
                ExternalDeletionTask.next_attempt_at <= datetime.now(timezone.utc),
                ~ExternalDeletionTask.kind.in_(("bailian_batch", "bailian_file"))
                | ~select(ModelCleaningTask.id)
                .where(
                    ModelCleaningTask.id
                    == ExternalDeletionTask.payload["model_task_id"].as_string(),
                    ~_cleanup_permitted(),
                )
                .exists(),
            )
            .order_by(
                ExternalDeletionTask.next_attempt_at,
                ExternalDeletionTask.id,
            )
            .limit(_EXTERNAL_DELETION_FETCH_LIMIT)
        )
    )
    by_kind: dict[str, list[ExternalDeletionTask]] = {}
    for task in candidates:
        if (task.payload or {}).get("state") == "manual_intervention_required":
            continue
        by_kind.setdefault(task.kind, []).append(task)
    selected: list[ExternalDeletionTask] = []
    while len(selected) < _EXTERNAL_DELETION_BATCH_LIMIT:
        progressed = False
        for kind in sorted(by_kind):
            queue = by_kind[kind]
            if not queue:
                continue
            selected.append(queue.pop(0))
            progressed = True
            if len(selected) >= _EXTERNAL_DELETION_BATCH_LIMIT:
                break
        if not progressed:
            break
    return selected


def _record_external_deletion_failure(
    task: ExternalDeletionTask,
    error: str,
    *,
    delay: timedelta,
) -> None:
    now = datetime.now(timezone.utc)
    task.attempts += 1
    task.last_error = error[:1000]
    payload = dict(task.payload or {})
    if task.attempts >= _EXTERNAL_DELETION_MAX_AUTO_ATTEMPTS:
        payload.update(
            {
                "state": "manual_intervention_required",
                "blocked_at": now.isoformat(),
            }
        )
        task.last_error = (error[:800] + "；已暂停自动重试，需人工处理")[:1000]
        task.next_attempt_at = now + timedelta(days=3650)
    else:
        task.next_attempt_at = now + delay
    task.payload = payload


def _queue_bailian_file_task(
    session,
    *,
    file_id: str,
    model_task_id: str | None,
    last_error: str,
) -> None:
    existing = session.scalar(
        select(ExternalDeletionTask)
        .where(
            ExternalDeletionTask.kind == "bailian_file",
            ExternalDeletionTask.external_id == file_id,
        )
        .limit(1)
    )
    if existing is None:
        session.add(
            ExternalDeletionTask(
                kind="bailian_file",
                external_id=file_id,
                payload={"model_task_id": model_task_id},
                attempts=0,
                last_error=last_error[:1000],
            )
        )


def _reconcile_cleaning_pipeline() -> dict[str, int]:
    """Release orphaned cleaning/publication work before it becomes a review queue.

    This is deliberately bounded and idempotent.  It only requeues rows that
    have been unchanged for a short window, while terminalizing an exhausted
    Dify shard and refreshing its file/batch aggregate in the same transaction.
    """
    now = datetime.now(timezone.utc)
    pending_cutoff = now - timedelta(minutes=10)
    processing_cutoff = now - timedelta(minutes=45)
    queued_documents: dict[str, str] = {}
    model_batches: set[str] = set()
    shard_ids: set[str] = set()
    touched_files: set[str] = set()
    touched_batches: set[str] = set()
    fallback_count = 0
    failed_shards = 0
    with SessionLocal() as session:
        from ...cleaning import _admission_lock, is_disabled_course_scope

        # Recovery may reopen a batch while workers are admitting new work.
        # Establish the same global-before-batch lock order before any stale
        # child row is locked or any aggregate is refreshed.
        _admission_lock(session)
        session.execute(select(CleaningBatch).order_by(CleaningBatch.id).with_for_update())

        pending_documents = list(
            session.scalars(
                select(CleaningDocument)
                .join(CleaningFile, CleaningDocument.file_id == CleaningFile.id)
                .where(
                    CleaningDocument.status == "pending",
                    CleaningDocument.updated_at <= pending_cutoff,
                    # Retained rows must not consume the entire bounded recovery page.
                    CleaningFile.dedupe_released_at.is_(None)
                    | (
                        (CleaningFile.stage != "source_deleted")
                        & (CleaningDocument.stage == "retrying")
                        & (CleaningDocument.error_code == "SOURCE_ATOMIC_ROLLBACK")
                        & CleaningDocument.dify_document_id.is_(None)
                        & CleaningDocument.dify_batch_id.is_(None)
                    ),
                )
                .order_by(CleaningDocument.updated_at, CleaningDocument.sequence)
                .limit(500)
            )
        )
        for document in pending_documents:
            file_row = session.get(CleaningFile, document.file_id)
            if file_row and file_row.dedupe_released_at is not None:
                # A replacement has already superseded this source. The worker
                # rejects released sources, so retrying would never make progress.
                # Leave deletion tombstones and remote references intact.
                if (
                    file_row.stage != "source_deleted"
                    and document.stage == "retrying"
                    and document.error_code == "SOURCE_ATOMIC_ROLLBACK"
                    and not document.dify_document_id
                    and not document.dify_batch_id
                ):
                    document.status = document.stage = "failed"
                    document.retryable = False
                    touched_files.add(str(file_row.id))
                    touched_batches.add(str(file_row.batch_id))
                continue
            batch = session.get(CleaningBatch, file_row.batch_id) if file_row else None
            if batch and is_disabled_course_scope(
                strategy_code=batch.strategy_code,
                knowledge_base_code=batch.knowledge_base_code,
            ):
                document.status = "failed"
                document.stage = "failed"
                document.error_code = "STRATEGY_DISABLED"
                document.error_message = "课程与学习路线清洗入口已关闭"
                document.retryable = False
                touched_files.add(str(document.file_id))
                touched_batches.add(str(batch.id))
                continue
            queued_documents.setdefault(str(document.file_id), str(document.id))

        awaiting_documents = list(
            session.scalars(
                select(CleaningDocument)
                .join(CleaningFile)
                .where(
                    CleaningDocument.status == "awaiting_model",
                    CleaningDocument.updated_at <= pending_cutoff,
                )
                .limit(500)
            )
        )
        for document in awaiting_documents:
            file_row = session.get(CleaningFile, document.file_id)
            batch = session.get(CleaningBatch, file_row.batch_id) if file_row else None
            if batch and is_disabled_course_scope(
                strategy_code=batch.strategy_code,
                knowledge_base_code=batch.knowledge_base_code,
            ):
                document.status = "failed"
                document.stage = "failed"
                document.error_code = "STRATEGY_DISABLED"
                document.error_message = "课程与学习路线清洗入口已关闭"
                document.retryable = False
                touched_files.add(str(document.file_id))
                touched_batches.add(str(batch.id))
            elif batch:
                model_batches.add(str(batch.id))

        stale_model_documents = list(
            session.scalars(
                select(CleaningDocument)
                .join(CleaningFile)
                .where(
                    CleaningDocument.status == "model_processing",
                    CleaningDocument.updated_at <= processing_cutoff,
                    # Batch polling and recovery have their own task-level watchdog.
                    ~active_batch_model_task(CleaningFile.batch_id),
                )
                .limit(500)
            )
        )
        from ...cleaning import source_markdown_fallback_enabled
        from .model_cleaning import _apply_source_markdown_fallback

        for document in stale_model_documents:
            batch = session.scalar(
                select(CleaningBatch).join(CleaningFile).where(CleaningFile.id == document.file_id)
            )
            if batch is None:
                continue
            if is_disabled_course_scope(
                strategy_code=batch.strategy_code,
                knowledge_base_code=batch.knowledge_base_code,
            ):
                document.status = "failed"
                document.stage = "failed"
                document.error_code = "STRATEGY_DISABLED"
                document.error_message = "课程与学习路线清洗入口已关闭"
                document.retryable = False
                touched_files.add(str(document.file_id))
                touched_batches.add(str(batch.id))
                continue
            source_markdown = document.cleaned_markdown
            source_metadata = dict(document.metadata_json or {})
            source_chunking = dict(document.chunking_json or {})
            if source_markdown.strip() and source_markdown_fallback_enabled(
                batch.strategy_code, source_metadata
            ):
                document.status = "failed"
                document.error_code = "MODEL_TASK_WATCHDOG_TIMEOUT"
                document.error_message = "模型任务超时，已使用清洗源 Markdown 继续入库"
                _apply_source_markdown_fallback(
                    document,
                    batch.strategy_code,
                    source_markdown=source_markdown,
                    source_metadata=source_metadata,
                    source_chunking=source_chunking,
                )
                fallback_count += 1
            else:
                document.status = "awaiting_model"
                document.stage = "model_retry"
                document.error_code = "MODEL_TASK_WATCHDOG_TIMEOUT"
                document.error_message = "模型任务超时，已重新排队"
                document.retryable = False
                batch_id = str(batch.id)
                model_batches.add(batch_id)
            touched_files.add(str(document.file_id))
            touched_batches.add(str(batch.id))

        stale_shards = list(
            session.scalars(
                select(DifyPublicationShard)
                .where(
                    DifyPublicationShard.status == "shard_indexing",
                    DifyPublicationShard.updated_at <= processing_cutoff,
                )
                .with_for_update()
                .limit(500)
            )
        )
        for shard in stale_shards:
            # The row lock makes the query/mutation pair atomic with the
            # publisher's claim.  Recheck after waiting on a concurrent
            # publisher so a just-succeeded shard is never reset.
            if (
                shard.status != "shard_indexing"
                or shard.updated_at is None
                or _utc(shard.updated_at) > processing_cutoff
            ):
                continue
            if shard.file and is_disabled_course_scope(
                strategy_code=shard.file.batch.strategy_code,
                knowledge_base_code=shard.file.batch.knowledge_base_code,
            ):
                shard.status = "failed"
                shard.last_error = "课程与学习路线清洗入口已关闭"
                for document in shard.documents:
                    if document.status not in {"succeeded", "completed", "excluded"}:
                        document.status = "failed"
                        document.stage = "failed"
                        document.error_code = "STRATEGY_DISABLED"
                        document.error_message = shard.last_error
                        document.retryable = False
                touched_files.add(str(shard.file_id))
                if shard.file:
                    touched_batches.add(str(shard.file.batch_id))
                failed_shards += 1
                continue
            retryable = shard.attempts < 2
            shard.status = "shard_pending" if retryable else "failed"
            shard.last_error = (
                "Dify 分片索引超过45分钟未完成，已重新排队"
                if retryable
                else "Dify 分片索引超过45分钟未完成，重试次数已耗尽"
            )
            for document in shard.documents:
                document.status = "shard_pending" if retryable else "failed"
                document.stage = "shard_pending" if retryable else "failed"
                document.error_code = "DIFY_INDEXING_WATCHDOG_TIMEOUT"
                document.error_message = shard.last_error
                document.retryable = retryable
            touched_files.add(str(shard.file_id))
            if shard.file:
                touched_batches.add(str(shard.file.batch_id))
            if retryable:
                shard_ids.add(str(shard.id))
            else:
                failed_shards += 1

        stale_shard_documents = list(
            session.scalars(
                select(CleaningDocument)
                .where(
                    CleaningDocument.status == "shard_pending",
                    CleaningDocument.updated_at <= pending_cutoff,
                )
                .limit(500)
            )
        )
        post_batch_ids: set[str] = set()
        for document in stale_shard_documents:
            file_row = session.get(CleaningFile, document.file_id)
            batch = session.get(CleaningBatch, file_row.batch_id) if file_row else None
            if batch and is_disabled_course_scope(
                strategy_code=batch.strategy_code,
                knowledge_base_code=batch.knowledge_base_code,
            ):
                document.status = "failed"
                document.stage = "failed"
                document.error_code = "STRATEGY_DISABLED"
                document.error_message = "课程与学习路线清洗入口已关闭"
                document.retryable = False
                touched_files.add(str(document.file_id))
                touched_batches.add(str(batch.id))
            elif file_row:
                post_batch_ids.add(str(file_row.batch_id))
                touched_files.add(str(file_row.id))
                touched_batches.add(str(file_row.batch_id))
        for file_id in touched_files:
            _refresh_file_state(session, file_id, commit=False)
        for batch_id in touched_batches:
            _finish_batch(session, batch_id)
        session.commit()

    if post_batch_ids:
        from .model_cleaning import _plan_post_publication

        for batch_id in sorted(post_batch_ids):
            # Planning runs in a fresh transaction after the reconciliation
            # state is durable.  The planner owns its admission/publication
            # locks and commits before its shard IDs are queued below.
            try:
                with SessionLocal() as planning_session:
                    planned = _plan_post_publication(planning_session, batch_id)
                shard_ids.update(str(item) for item in planned)
            except Exception:
                logger.exception(
                    "cleaning post-publication planning failed",
                    extra={"batch_id": batch_id},
                )

    for document_id in queued_documents.values():
        from .cleaning import process_cleaning_document

        process_cleaning_document.apply_async(args=[document_id], queue="ai_publication")
    for batch_id in model_batches:
        try:
            from .model_cleaning import maybe_plan_model_task

            maybe_plan_model_task(batch_id)
        except Exception:
            logger.exception("cleaning model reconciliation failed", extra={"batch_id": batch_id})
    for shard_id in shard_ids:
        from .model_cleaning import publish_dify_shard

        publish_dify_shard.apply_async(args=[shard_id], queue="ai_publication")
    return {
        "queued_documents": len(queued_documents),
        "model_batches": len(model_batches),
        "shards": len(shard_ids),
        "fallback_documents": fallback_count,
        "failed_shards": failed_shards,
    }


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _queue_deletion(
    session,
    *,
    external_id: str,
    anonymous_user: str,
    last_error: str = "",
) -> None:
    session.add(
        ExternalDeletionTask(
            kind="dify_conversation",
            external_id=external_id,
            payload={"user": anonymous_user},
            attempts=0,
            last_error=last_error[:1000],
        )
    )


def _cleanup_history() -> None:
    with SessionLocal() as session:
        cutoff = datetime.now(timezone.utc) - timedelta(days=get_history_retention_days(session))
        candidates = session.scalars(
            select(BusinessConversation.id).where(
                (BusinessConversation.last_active_at <= cutoff)
                | BusinessConversation.messages.any(BusinessMessage.created_at <= cutoff)
                | BusinessConversation.segments.any(
                    BusinessConversationSegment.last_message_at <= cutoff
                )
            )
        ).all()

    for conversation_id in candidates:
        with cache.lock(f"ai:conversation-lock:{conversation_id}", ttl=600) as acquired:
            if not acquired:
                continue
            with cache.lock(f"ai:summary-lock:{conversation_id}", ttl=900) as summary_lock:
                if not summary_lock:
                    continue
                if not _expire_covered_history(conversation_id, cutoff):
                    record_event(
                        level="WARNING",
                        category="task",
                        component="maintenance",
                        event_code="SUMMARY_RETENTION_DEFERRED",
                        status="skipped",
                        message="摘要覆盖尚未确认，已保留历史和远端会话关联",
                        resource_type="conversation",
                        resource_id=conversation_id,
                    )


def _expire_covered_history(conversation_id: str, cutoff: datetime) -> bool:
    """One summary batch per pass. Check coverage under both locks before any deletion."""
    old = (BusinessMessage.conversation_id == conversation_id) & (
        BusinessMessage.created_at <= cutoff
    )
    with SessionLocal() as session:
        row = session.get(BusinessConversation, conversation_id)
        if row is None:
            return True
        if session.scalar(
            select(BusinessMessage.id)
            .where(old, BusinessMessage.status.not_in(("completed", "stopped")))
            .limit(1)
        ):
            row.summary_gap = True
            session.commit()
            return False
        needs_summary = any(
            _utc(message.created_at) <= cutoff
            for message in messages_after_summary(session, row, limit=1)
        )

    ok = True
    if needs_summary:
        try:
            ok = _summarize_sync(conversation_id)
        except Exception:
            ok = False
            logger.warning("summary failed before retention cleanup")

    with SessionLocal() as session:
        row = session.get(BusinessConversation, conversation_id, with_for_update=True)
        if row is None:
            return True
        old_id = session.scalar(select(BusinessMessage.id).where(old).limit(1))
        if (
            not ok
            or row.summary_gap
            or (
                old_id
                and (
                    not (row.summary or "").strip()
                    or not row.summary_through_message_id
                    or any(
                        _utc(message.created_at) <= cutoff
                        for message in messages_after_summary(session, row, limit=1)
                    )
                )
            )
        ):
            row.summary_gap = True
            session.commit()
            return False
        # Re-read liveness and segment references after the potentially slow summary call.
        recent = (BusinessMessage.conversation_id == conversation_id) & (
            BusinessMessage.created_at > cutoff
        )
        inactive = _utc(row.last_active_at) <= cutoff and not session.scalar(
            select(BusinessMessage.id).where(recent).limit(1)
        )
        segments = list(
            session.scalars(
                select(BusinessConversationSegment).where(
                    BusinessConversationSegment.conversation_id == conversation_id,
                )
            )
        )
        for segment in segments:
            if _utc(segment.last_message_at) > cutoff or session.scalar(
                select(BusinessMessage.id)
                .where(recent, BusinessMessage.segment_id == segment.id)
                .limit(1)
            ):
                inactive = False
                continue
            _queue_deletion(
                session, external_id=segment.dify_conversation_id, anonymous_user=segment.dify_user
            )
            session.delete(segment)
        session.execute(delete(BusinessMessage).where(old))
        if inactive:
            session.delete(row)
        session.commit()
    return True


def _delete_dify_business_conversation(task: ExternalDeletionTask) -> None:
    client = DifyAppClient(
        settings.dify_url, settings.dify_business_app_api_key, timeout_seconds=30
    )
    client.delete_conversation(task.external_id, str(task.payload.get("user") or ""))


@celery_app.task(
    bind=True, name="ai_management.delete_dify_business_conversation", max_retries=None
)
def delete_dify_business_conversation(self, external_id: str) -> None:
    with SessionLocal() as session:
        task = session.scalar(
            select(ExternalDeletionTask)
            .where(
                ExternalDeletionTask.kind == "dify_conversation",
                ExternalDeletionTask.external_id == external_id,
                ExternalDeletionTask.next_attempt_at <= datetime.now(timezone.utc),
            )
            .with_for_update()
        )
        if task is None or task.payload.get("state") == "manual_intervention_required":
            return
        try:
            _delete_dify_business_conversation(task)
        except Exception as exc:
            _record_external_deletion_failure(
                task, safe_exception_message(exc, limit=1000), delay=timedelta(minutes=1)
            )
            retry = task.payload.get("state") != "manual_intervention_required"
            session.commit()
            if retry:
                raise self.retry(countdown=65) from exc
        else:
            session.delete(task)
            session.commit()


def _retry_external_deletions() -> None:
    with SessionLocal() as session:
        _reconcile_model_cleanup_work(session)
        tasks = _select_fair_external_deletion_tasks(session)
        for task in tasks:
            try:
                allowed, owner = _cleanup_owner(session, task)
                if not allowed:
                    continue
                if task.kind in ("bailian_batch", "bailian_file"):
                    current = session.scalar(
                        select(ExternalDeletionTask)
                        .where(
                            ExternalDeletionTask.id == task.id,
                            ExternalDeletionTask.next_attempt_at <= datetime.now(timezone.utc),
                        )
                        .with_for_update(skip_locked=True)
                        .execution_options(populate_existing=True)
                    )
                    if (
                        current is None
                        or (current.payload or {}).get("state") == "manual_intervention_required"
                    ):
                        continue
                    if task.kind == "bailian_file" and owner and cleanup_batch_ids(owner):
                        continue
                if task.kind == "dify_conversation":
                    current = session.scalar(
                        select(ExternalDeletionTask)
                        .where(
                            ExternalDeletionTask.id == task.id,
                            ExternalDeletionTask.next_attempt_at <= datetime.now(timezone.utc),
                        )
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if current is None:
                        continue
                    _delete_dify_business_conversation(current)
                elif task.kind == "dify_tool_conversation":
                    tool_kind = str((task.payload or {}).get("kind") or "")
                    if tool_kind not in {"moments", "writing"}:
                        raise RuntimeError("工具会话删除任务缺少合法 kind")
                    key = (
                        settings.dify_moments_app_api_key
                        if tool_kind == "moments"
                        else settings.dify_writing_app_api_key
                    )
                    DifyAppClient(settings.dify_url, key).delete_conversation(
                        task.external_id, str((task.payload or {}).get("user") or "")
                    )
                elif task.kind == "dify_document":
                    dataset_id = str(task.payload.get("dataset_id") or "")
                    knowledge = DifyKnowledgeClient(
                        settings.knowledge_base_url,
                        settings.dify_knowledge_api_key,
                        dataset_id,
                        timeout=60,
                    )
                    try:
                        operation_id = task.payload.get("publication_operation_id")
                        if operation_id:
                            knowledge.delete_document(task.external_id)
                            operation = session.get(CleaningOperation, operation_id)
                            if (
                                operation is not None
                                and operation.kind == "dify_document_create"
                                and operation.provider_resource_id == task.external_id
                                and operation.resolution == "publication_cleanup_pending"
                            ):
                                operation.resolution = "publication_compensated"
                                mark_business_applied(session, operation)
                        elif not _remove_or_disable_document(knowledge, task.external_id):
                            raise RuntimeError("Dify文档删除和停用仍然失败")
                    finally:
                        knowledge.close()
                elif task.kind == "bailian_file":
                    model_client = BailianClient(
                        api_key=settings.bailian_api_key,
                        base_url=settings.bailian_base_url,
                        timeout_seconds=60,
                    )
                    try:
                        model_client.delete_file(task.external_id)
                    finally:
                        model_client.close()
                elif task.kind == "bailian_batch":
                    model_client = BailianClient(
                        api_key=settings.bailian_api_key,
                        base_url=settings.bailian_base_url,
                        timeout_seconds=60,
                    )
                    try:
                        cancelled = model_client.cancel_batch(task.external_id)
                        provider_status = str(cancelled.get("status") or "unknown")
                        returned_file_ids = {
                            str(cancelled.get(field) or "")
                            for field in ("output_file_id", "error_file_id")
                            if cancelled.get(field)
                        }
                        returned_file_ids.update(
                            str(file_id)
                            for file_id in (task.payload or {}).get("file_ids", [])
                            if file_id
                        )
                        if provider_status not in {"completed", "failed", "expired", "cancelled"}:
                            task.payload = {
                                **(task.payload or {}),
                                "file_ids": sorted(returned_file_ids),
                            }
                            _record_external_deletion_failure(
                                task,
                                f"供应商 Batch 取消仍处于 {provider_status}，等待下一次终态查询",
                                delay=timedelta(minutes=10),
                            )
                            continue
                        if owner and _remaining_provider_batches(
                            session, owner, task, returned_file_ids
                        ):
                            returned_file_ids.clear()
                        deleted_file_ids: set[str] = set()
                        for file_id in sorted(returned_file_ids):
                            try:
                                model_client.delete_file(file_id)
                                deleted_file_ids.add(file_id)
                            except Exception as file_exc:
                                _queue_bailian_file_task(
                                    session,
                                    file_id=file_id,
                                    model_task_id=task.payload.get("model_task_id"),
                                    last_error=str(file_exc),
                                )
                        clear_successful_bailian_file_tasks(session, deleted_file_ids)
                    finally:
                        model_client.close()
                session.delete(task)
                if owner:
                    _settle_provider_cleanup(session, owner)
            except Exception as exc:
                _record_external_deletion_failure(
                    task,
                    str(exc),
                    delay=timedelta(days=1),
                )
                if task.payload.get("state") == "manual_intervention_required":
                    logger.error(
                        "external deletion requires manual intervention",
                        extra={
                            "external_id": task.external_id,
                            "kind": task.kind,
                        },
                    )
        session.commit()


def _flush_clicks() -> None:
    with cache.lock("ai:maintenance:click-flush", ttl=300) as lock_state:
        if not lock_state:
            return
        _flush_clicks_locked()


def _flush_clicks_locked() -> None:
    dirty = cache.dirty_click_counters()
    processed: list[tuple[str, str, int | None]] = []
    with SessionLocal() as session:
        known_courses = set(session.scalars(select(Course.course_id)))
        for day_text, course_id in dirty:
            try:
                target_day = date.fromisoformat(day_text)
            except ValueError:
                processed.append((day_text, course_id, None))
                continue
            if course_id not in known_courses:
                processed.append((day_text, course_id, None))
                continue
            clicks, users, version = cache.click_snapshot(course_id, day_text)
            if not clicks and not users:
                processed.append((day_text, course_id, version))
                continue
            row = session.scalar(
                select(CourseClickDaily).where(
                    CourseClickDaily.course_id == course_id,
                    CourseClickDaily.click_date == target_day,
                )
            )
            if row is None:
                row = CourseClickDaily(course_id=course_id, click_date=target_day)
                session.add(row)
            row.clicks = clicks
            row.unique_users = users
            processed.append((day_text, course_id, version))
        session.commit()
    for day_text, course_id, version in processed:
        cache.mark_click_counter_flushed(day_text, course_id, version)


def _expire_cleaning_sources(
    session, now: datetime, failed_cutoff: datetime, status_cutoff: datetime
) -> set[str]:
    """Remove terminal source bytes independently of remote publication and review records."""
    root = settings.upload_root.resolve()
    immediate = CleaningFile.status.in_(("succeeded", "excluded"))
    due = (CleaningFile.source_expires_at <= now) | (
        CleaningFile.source_expires_at.is_(None)
        & (
            ((CleaningFile.status == "failed") & (CleaningFile.updated_at <= failed_cutoff))
            | (CleaningFile.updated_at <= status_cutoff)
        )
    )
    ready = (
        select(CleaningFile)
        .where(
            CleaningFile.source_deleted_at.is_(None),
            CleaningFile.lease_token.is_(None),
            CleaningFile.lease_expires_at.is_(None),
            immediate | (CleaningFile.status.in_(("failed", "mixed", "review_required")) & due),
        )
        .order_by(CleaningFile.id)
        .with_for_update(skip_locked=True)
    )
    last_id = ""
    changed = set()
    while rows := session.scalars(ready.where(CleaningFile.id > last_id).limit(200)).all():
        last_id = rows[-1].id
        for row in rows:
            directory = root / row.batch_id
            path = directory / row.storage_filename
            try:
                if (
                    not row.storage_filename
                    or directory.parent != root
                    or directory.resolve() != directory
                    or path.parent != directory
                    or path.resolve() != path
                    or path.is_symlink()
                ):
                    logger.warning("unsafe upload path retained")
                    continue
                path.unlink(missing_ok=True)
                row.source_deleted_at = now
                changed.add(row.batch_id)
            except (OSError, RuntimeError):
                logger.warning("terminal upload retained for later cleanup")
        session.flush()
    return changed


def _expire_settled_batches(session, status_cutoff: datetime) -> set[str]:
    """Only expire fully settled local records. Source expiry never releases deduplication."""
    unfinished_file = (
        CleaningFile.status.not_in(("excluded", "succeeded", "failed", "mixed"))
        | CleaningFile.source_deleted_at.is_(None)
        | CleaningFile.lease_token.is_not(None)
        | CleaningFile.lease_expires_at.is_not(None)
        | (
            CleaningFile.source_delete_requested_at.is_not(None)
            & CleaningFile.dedupe_released_at.is_(None)
        )
        | CleaningFile.documents.any(
            CleaningDocument.status.not_in(("succeeded", "failed", "excluded"))
            | (
                CleaningDocument.dify_document_id.is_not(None)
                & CleaningDocument.remote_deleted_at.is_(None)
            )
        )
        | CleaningFile.publication_shards.any(
            DifyPublicationShard.status.not_in(("succeeded", "failed", "excluded"))
            | (
                DifyPublicationShard.dify_document_id.is_not(None)
                & DifyPublicationShard.remote_deleted_at.is_(None)
            )
        )
    )
    unfinished_op = (
        select(CleaningOperation.id)
        .where(
            CleaningOperation.batch_id == CleaningBatch.id,
            CleaningOperation.state.in_(("prepared", "sending", "unknown"))
            | (CleaningOperation.cost_state == "held")
            | (CleaningOperation.resolution == "publication_cleanup_pending"),
        )
        .exists()
    )
    expired = (
        select(CleaningBatch.id)
        .where(
            CleaningBatch.status.in_(("completed", "failed", "review_required", "mixed")),
            CleaningBatch.updated_at <= status_cutoff,
            ~CleaningBatch.files.any(unfinished_file),
            ~CleaningBatch.model_tasks.any(
                ModelCleaningTask.status.not_in(("completed", "failed", "cancelled"))
                | ModelCleaningTask.lease_token.is_not(None)
                | ModelCleaningTask.lease_expires_at.is_not(None)
                | ModelCleaningTask.cleanup_status.not_in(("completed", "not_started"))
                | ((ModelCleaningTask.cleanup_status != "completed") & _has_provider_refs())
            ),
            ~unfinished_op,
        )
        .order_by(CleaningBatch.id)
        .with_for_update(skip_locked=True)
    )
    changed = set()
    while ids := session.scalars(expired.limit(100)).all():
        files = select(CleaningFile.id).where(CleaningFile.batch_id.in_(ids))
        # Do not load full audit bodies or shard markdown via ORM delete cascades.
        for model in (CleaningDocument, DifyPublicationShard):
            session.execute(
                delete(model)
                .where(model.file_id.in_(files))
                .execution_options(synchronize_session=False)
            )
        for model in (CleaningFile, ModelCleaningTask):
            session.execute(
                delete(model)
                .where(model.batch_id.in_(ids))
                .execution_options(synchronize_session=False)
            )
        session.execute(
            delete(CleaningBatch)
            .where(CleaningBatch.id.in_(ids))
            .execution_options(synchronize_session=False)
        )
        changed.update(ids)
    return changed


def _cleanup_files_and_stale_tasks() -> None:
    now = datetime.now(timezone.utc)
    failed_cutoff = now - timedelta(hours=settings.failed_file_retention_hours)
    stale_cutoff = now - timedelta(hours=1)
    status_cutoff = now - timedelta(days=settings.cleaning_status_retention_days)
    requeue: list[tuple[str, str]] = []
    with SessionLocal() as session:
        from ...cleaning import _admission_lock, _assert_reopen_capacity, is_disabled_course_scope

        _admission_lock(session)
        stale = list(
            session.scalars(
                select(CleaningFile).where(
                    CleaningFile.status == "processing",
                    (
                        (
                            CleaningFile.lease_expires_at.is_not(None)
                            & (CleaningFile.lease_expires_at <= now)
                        )
                        | (
                            CleaningFile.lease_token.is_(None)
                            & CleaningFile.lease_expires_at.is_(None)
                            & (CleaningFile.stage == "cleaning")
                            & (CleaningFile.updated_at <= stale_cutoff)
                        )
                    ),
                )
            )
        )
        for row in stale:
            _assert_reopen_capacity(session, str(row.batch_id))
            observed_token = row.lease_token
            observed_expiry = row.lease_expires_at
            claimed = session.execute(
                update(CleaningFile)
                .where(
                    CleaningFile.id == row.id,
                    CleaningFile.status == "processing",
                    CleaningFile.lease_token == observed_token,
                    CleaningFile.lease_expires_at == observed_expiry,
                    (
                        (
                            CleaningFile.lease_expires_at.is_not(None)
                            & (CleaningFile.lease_expires_at <= now)
                        )
                        | (
                            CleaningFile.lease_token.is_(None)
                            & CleaningFile.lease_expires_at.is_(None)
                            & (CleaningFile.stage == "cleaning")
                            & (CleaningFile.updated_at <= stale_cutoff)
                        )
                    ),
                )
                .values(lease_token=None, lease_expires_at=None)
                .execution_options(synchronize_session=False)
            ).rowcount
            if claimed != 1:
                session.expire(row)
                continue
            batch = session.get(CleaningBatch, row.batch_id)
            if batch and is_disabled_course_scope(
                strategy_code=batch.strategy_code,
                knowledge_base_code=batch.knowledge_base_code,
            ):
                row.status = "failed"
                row.error_code = "STRATEGY_DISABLED"
                row.error_message = "课程与学习路线清洗入口已关闭"
                _refresh_file_state(session, row.id, commit=False)
                _finish_batch(session, row.batch_id)
                continue
            if row.attempts < 2:
                row.status = "pending"
                requeue.append((str(row.id), row.original_filename))
            else:
                row.status = "failed"
                row.error_code = "CLEANING_FAILED"
                row.error_message = "Worker中断后自动重试仍未完成"
            _refresh_file_state(session, row.id, commit=False)
            _finish_batch(session, row.batch_id)

        changed = _expire_cleaning_sources(session, now, failed_cutoff, status_cutoff)
        changed.update(_expire_settled_batches(session, status_cutoff))
        session.commit()
    from ...cleaning import cleaning_batch_cache_key

    for batch_id in changed:
        cache.delete(cleaning_batch_cache_key(batch_id))
    for file_id, original_filename in requeue:
        try:
            if Path(original_filename).suffix.lower() == ".pdf":
                process_ocr_cleaning_file.apply_async(args=[file_id], queue="ai_ocr")
            else:
                process_cleaning_file.apply_async(args=[file_id], queue="ai_cleaning")
        except Exception:
            logger.exception("stale cleaning file requeue failed", extra={"file_id": file_id})
            with SessionLocal() as session:
                row = session.get(CleaningFile, file_id)
                if row is not None and row.status == "pending":
                    row.error_code = "CLEANING_REQUEUE_FAILED"
                    row.error_message = "清洗任务重新入队失败，等待下次维护重试"
                    session.commit()

    # Only consider exact batch directories touched by this run.
    for batch_id in changed:
        folder = settings.upload_root.resolve() / batch_id
        if folder.parent != settings.upload_root.resolve() or folder.is_symlink():
            continue
        try:
            folder.rmdir()
        except OSError:
            pass  # Missing or nonempty directories need no action.


def _terminalize_stale_model_tasks() -> None:
    """Requeue orphaned model work instead of turning it into human review."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=6)
    active_states = {
        "running",
        "validating",
        "batch_uploading",
        "batch_running",
    }
    requeue_batch_ids: set[str] = set()
    poll_task_ids: set[str] = set()
    submit_task_ids: set[str] = set()
    realtime_task_ids: set[str] = set()
    with SessionLocal() as session:
        from ...cleaning import (
            _admission_lock,
            is_disabled_course_scope,
        )
        from .model_cleaning import _terminalize_disabled_model_task

        _admission_lock(session)
        session.execute(select(CleaningBatch).order_by(CleaningBatch.id).with_for_update())

        tasks = list(
            session.scalars(
                select(ModelCleaningTask)
                .where(
                    ModelCleaningTask.status.in_(active_states),
                    (
                        (
                            ModelCleaningTask.lease_expires_at.is_not(None)
                            & (ModelCleaningTask.lease_expires_at <= datetime.now(timezone.utc))
                        )
                        | (
                            ModelCleaningTask.lease_token.is_(None)
                            & ModelCleaningTask.lease_expires_at.is_(None)
                            & (ModelCleaningTask.updated_at <= cutoff)
                        )
                    ),
                )
                .with_for_update()
            )
        )
        for task in tasks:
            observed_token = task.lease_token
            observed_expiry = task.lease_expires_at
            claimed = session.execute(
                update(ModelCleaningTask)
                .where(
                    ModelCleaningTask.id == task.id,
                    ModelCleaningTask.status.in_(active_states),
                    ModelCleaningTask.lease_token == observed_token,
                    ModelCleaningTask.lease_expires_at == observed_expiry,
                    (
                        (
                            ModelCleaningTask.lease_expires_at.is_not(None)
                            & (ModelCleaningTask.lease_expires_at <= cutoff + timedelta(hours=6))
                        )
                        | (
                            ModelCleaningTask.lease_token.is_(None)
                            & ModelCleaningTask.lease_expires_at.is_(None)
                            & (ModelCleaningTask.updated_at <= cutoff)
                        )
                    ),
                )
                .values(lease_token=None, lease_expires_at=None)
                .execution_options(synchronize_session=False)
            ).rowcount
            if claimed != 1:
                session.expire(task)
                continue
            session.execute(
                update(CleaningOperation)
                .where(
                    CleaningOperation.owner_id == task.id,
                    CleaningOperation.state == "sending",
                )
                .values(
                    state="unknown",
                    last_error_code="MAINTENANCE_LEASE_EXPIRED",
                    resolution="response_lost",
                )
            )
            batch = session.get(CleaningBatch, task.batch_id)
            if batch and is_disabled_course_scope(
                strategy_code=batch.strategy_code,
                knowledge_base_code=batch.knowledge_base_code,
            ):
                _terminalize_disabled_model_task(session, task, batch)
                continue
            if (
                task.mode == "batch"
                and task.status == "batch_uploading"
                and (task.result_counts or {}).get("batch_artifacts_complete")
                and task.approval_fingerprint
                and task.approval_fingerprint == task.candidate_fingerprint
            ):
                if session.scalar(select(unresolved_batch_receipts(task))):
                    task.last_error = "供应商回执未确认，保留原始任务与预算，等待核对"
                else:
                    task.last_error = "分片上传中断，按冻结清单和回执继续提交"
                    submit_task_ids.add(task.id)
                continue
            provider_batch_ids = get_provider_batch_ids(task)
            provider_file_ids = {
                str(file_id)
                for file_id in [
                    *(task.provider_input_file_ids or []),
                    *(task.provider_output_file_ids or []),
                    *(task.provider_error_file_ids or []),
                ]
                if file_id
            }
            terminal_output_ids: set[str] = set()
            terminal_error_ids: set[str] = set()
            terminal_batches = (task.result_counts or {}).get("provider_terminal_batches", {})
            if isinstance(terminal_batches, dict):
                provider_batch_ids.extend(
                    str(provider_batch_id)
                    for provider_batch_id in terminal_batches
                    if provider_batch_id and str(provider_batch_id) not in provider_batch_ids
                )
                for terminal_status in terminal_batches.values():
                    if not isinstance(terminal_status, dict):
                        continue
                    for field in ("output_file_id", "error_file_id"):
                        if terminal_status.get(field):
                            provider_file_ids.add(str(terminal_status[field]))
                            if field == "output_file_id":
                                terminal_output_ids.add(str(terminal_status[field]))
                            else:
                                terminal_error_ids.add(str(terminal_status[field]))

            documents = list(
                session.scalars(
                    select(CleaningDocument).where(
                        CleaningDocument.file_id.in_(
                            select(CleaningFile.id).where(CleaningFile.batch_id == task.batch_id)
                        ),
                        CleaningDocument.status.in_(["model_processing", "awaiting_model"]),
                    )
                )
            )
            if provider_batch_ids:
                # A stale local timestamp is not evidence that a provider
                # Batch is safe to cancel. Hand all known IDs to the normal
                # poll state machine, which owns mixed terminal/active
                # handling, result consumption, and eventual cleanup.
                task.provider_batch_ids = provider_batch_ids
                task.provider_batch_id = provider_batch_ids[0]
                task.provider_output_file_ids = sorted(
                    {
                        *(task.provider_output_file_ids or []),
                        *terminal_output_ids,
                    }
                )
                task.provider_error_file_ids = sorted(
                    {
                        *(task.provider_error_file_ids or []),
                        *terminal_error_ids,
                    }
                )
                task.status = "batch_running"
                task.last_error = "模型异步任务本地状态过期，已保留供应商 Batch 并交回正常轮询"
                batch = session.get(CleaningBatch, task.batch_id)
                if batch is not None:
                    batch.status = "model_batch_running"
                poll_task_ids.add(task.id)
                continue

            task.last_error = "模型任务本地状态已过期，未发现可轮询的供应商 Batch"
            for document in documents:
                document.status = "awaiting_model"
                document.stage = "model_retry"
                document.error_code = "MODEL_TASK_WATCHDOG_TIMEOUT"
                document.error_message = "模型异步任务超时，已重新排队"
                document.retryable = True
            batch = session.get(CleaningBatch, task.batch_id)
            if batch is None:
                task.status = "failed"
                task.last_error = "模型任务所属批次不存在，无法恢复"
            elif provider_file_ids or task.mode == "batch":
                # Without a provider Batch ID, keep exact file references for
                # the admin cancellation/submit recovery path. Never delete
                # output/error files merely because the local timestamp is
                # stale.
                task.status = "awaiting_approval"
                task.approval_fingerprint = ""
                task.approved_at = None
                batch.status = "awaiting_model_approval"
                task.last_error = (
                    "模型任务本地状态过期但没有可轮询的供应商 Batch；已保留文件引用并等待重新批准"
                )
            else:
                # Reuse the existing task row instead of creating a duplicate
                # candidate-fingerprint row under the unique constraint.
                task.status = "queued"
                batch.status = "model_validating"
                realtime_task_ids.add(task.id)
            continue

            had_remote_ids = bool(provider_batch_ids or provider_file_ids)
            cleanup_failed = False
            if had_remote_ids:
                model_client = BailianClient(
                    api_key=settings.bailian_api_key,
                    base_url=settings.bailian_base_url,
                    timeout_seconds=60,
                )
                try:
                    remote_statuses: dict[str, dict] = {}
                    query_failed = False
                    for provider_batch_id in provider_batch_ids:
                        try:
                            remote_status = model_client.get_batch(provider_batch_id)
                            if not str(remote_status.get("status") or ""):
                                raise ValueError("供应商 Batch 状态为空")
                            remote_statuses[provider_batch_id] = {
                                **remote_status,
                                "provider_batch_id": provider_batch_id,
                            }
                        except Exception as exc:
                            query_failed = True
                            task.provider_batch_ids = provider_batch_ids
                            task.provider_batch_id = provider_batch_ids[0]
                            task.provider_output_file_ids = sorted(
                                {
                                    *(task.provider_output_file_ids or []),
                                    *terminal_output_ids,
                                }
                            )
                            task.provider_error_file_ids = sorted(
                                {
                                    *(task.provider_error_file_ids or []),
                                    *terminal_error_ids,
                                }
                            )
                            task.last_error = (
                                "模型异步任务过期，但供应商 Batch 状态暂时无法确认；"
                                "已保留远端 ID 并安排重试：" + str(exc)[:1200]
                            )[:2000]
                            poll_task_ids.add(task.id)
                            break
                    if query_failed:
                        continue

                    terminal_summary = {
                        str(provider_batch_id): value
                        for provider_batch_id, value in terminal_batches.items()
                        if isinstance(value, dict)
                    }
                    terminal_summary.update(
                        {
                            provider_batch_id: status
                            for provider_batch_id, status in remote_statuses.items()
                            if str(status.get("status") or "")
                            in {"completed", "failed", "expired", "cancelled"}
                        }
                    )
                    completed_remote_work = any(
                        str(status.get("status") or "") == "completed"
                        for status in terminal_summary.values()
                    )
                    if (
                        completed_remote_work
                        or terminal_summary
                        and all(
                            str(status.get("status") or "")
                            in {"completed", "failed", "expired", "cancelled"}
                            for status in terminal_summary.values()
                        )
                    ):
                        output_ids = {
                            str(file_id)
                            for file_id in task.provider_output_file_ids or []
                            if file_id
                        }
                        output_ids.update(terminal_output_ids)
                        error_ids = {
                            str(file_id)
                            for file_id in task.provider_error_file_ids or []
                            if file_id
                        }
                        error_ids.update(terminal_error_ids)
                        for status in terminal_summary.values():
                            if status.get("output_file_id"):
                                output_ids.add(str(status["output_file_id"]))
                            if status.get("error_file_id"):
                                error_ids.add(str(status["error_file_id"]))
                        task.provider_batch_ids = provider_batch_ids
                        task.provider_batch_id = provider_batch_ids[0]
                        task.provider_output_file_ids = sorted(output_ids)
                        task.provider_error_file_ids = sorted(error_ids)
                        task.result_counts = {
                            **(task.result_counts or {}),
                            "provider_terminal_batches": terminal_summary,
                        }
                        task.last_error = (
                            "看门狗发现供应商 Batch 已有终态，已保留远端结果并安排正常轮询"
                        )
                        batch = session.get(CleaningBatch, task.batch_id)
                        if batch is not None:
                            batch.status = "model_batch_running"
                        poll_task_ids.add(task.id)
                        continue

                    for provider_batch_id in provider_batch_ids:
                        try:
                            cancelled = model_client.cancel_batch(provider_batch_id)
                            provider_file_ids.update(
                                str(cancelled.get(field) or "")
                                for field in ("output_file_id", "error_file_id")
                                if cancelled.get(field)
                            )
                        except Exception as exc:
                            cleanup_failed = True
                            session.add(
                                ExternalDeletionTask(
                                    kind="bailian_batch",
                                    external_id=provider_batch_id,
                                    payload={"model_task_id": task.id},
                                    attempts=0,
                                    last_error=str(exc)[:1000],
                                )
                            )
                    for file_id in sorted(provider_file_ids):
                        try:
                            model_client.delete_file(file_id)
                        except Exception as exc:
                            cleanup_failed = True
                            session.add(
                                ExternalDeletionTask(
                                    kind="bailian_file",
                                    external_id=file_id,
                                    payload={"model_task_id": task.id},
                                    attempts=0,
                                    last_error=str(exc)[:1000],
                                )
                            )
                finally:
                    model_client.close()
                task.provider_batch_ids = []
                task.provider_batch_id = None
                task.provider_input_file_ids = []
                task.provider_output_file_ids = []
                task.provider_error_file_ids = []
                task.cleanup_status = "pending_retry" if cleanup_failed else "completed"
            task.status = "failed"
            task.last_error = "模型异步任务超过6小时未更新，已由维护看门狗终止"
            documents = list(
                session.scalars(
                    select(CleaningDocument).where(
                        CleaningDocument.file_id.in_(
                            select(CleaningFile.id).where(CleaningFile.batch_id == task.batch_id)
                        ),
                        CleaningDocument.status.in_(["model_processing", "awaiting_model"]),
                    )
                )
            )
            for document in documents:
                document.status = "awaiting_model"
                document.stage = "model_retry"
                document.error_code = "MODEL_TASK_WATCHDOG_TIMEOUT"
                document.error_message = "模型异步任务超时，已重新排队"
                document.retryable = True
            # A stale task with provider IDs already submitted work externally.
            # Requeue only after every known remote resource was cancelled and
            # deleted.  A failed cleanup keeps the exact ExternalDeletionTask
            # trail and must not submit a duplicate provider Batch.
            if documents and not cleanup_failed:
                requeue_batch_ids.add(task.batch_id)
            batch = session.get(CleaningBatch, task.batch_id)
            if batch is not None:
                _finish_batch(session, batch.id)
        session.commit()
    if requeue_batch_ids:
        from .model_cleaning import maybe_plan_model_task

        for batch_id in requeue_batch_ids:
            try:
                maybe_plan_model_task(batch_id)
            except Exception:
                logger.exception(
                    "stale model task requeue failed",
                    extra={"batch_id": batch_id},
                )
    if submit_task_ids:
        from .model_cleaning import submit_batch_model_task

        for task_id in submit_task_ids:
            submit_batch_model_task.apply_async(args=[task_id], queue="ai_model_batch", countdown=0)
    if poll_task_ids:
        from .model_cleaning import poll_batch_model_task

        for task_id in poll_task_ids:
            poll_batch_model_task.apply_async(args=[task_id], queue="ai_model_batch", countdown=0)
    if realtime_task_ids:
        from .model_cleaning import process_realtime_model_task

        for task_id in realtime_task_ids:
            process_realtime_model_task.apply_async(
                args=[task_id], queue="ai_model_realtime", countdown=0
            )


def _cleanup_system_event_logs() -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.system_log_retention_days)
    with SessionLocal() as session:
        session.execute(
            delete(SystemEventLog).where(
                SystemEventLog.occurred_at < cutoff,
                ~(
                    (SystemEventLog.category == "pdf_conversion")
                    & (SystemEventLog.status == "open")
                ),
            )
        )
        session.commit()


def _cleanup_conversion_markdown() -> None:
    maintain_conversion_markdown_artifacts(delete_all=not settings.save_conversion_markdown)


@celery_app.task(name="ai_management.reconcile_cleaning_pipeline")
def reconcile_cleaning_pipeline() -> dict[str, int]:
    return _reconcile_cleaning_pipeline()


@celery_app.task(name="ai_management.nightly_maintenance")
def nightly_maintenance() -> dict[str, bool]:
    results: dict[str, bool] = {}
    for name, function in (
        ("history", _cleanup_history),
        ("external_deletions", _retry_external_deletions),
        ("clicks", _flush_clicks),
        ("files", _cleanup_files_and_stale_tasks),
        ("model_review_artifacts", _cleanup_model_review_artifacts),
        ("model_watchdog", _terminalize_stale_model_tasks),
        ("conversion_markdown", _cleanup_conversion_markdown),
        ("system_event_logs", _cleanup_system_event_logs),
    ):
        try:
            function()
            results[name] = True
            record_event(
                level="INFO",
                category="task",
                component="maintenance_worker",
                event_code=f"MAINTENANCE_{name.upper()}_COMPLETED",
                status="succeeded",
                message=f"夜间维护步骤完成：{name}",
                resource_type="maintenance_step",
                resource_id=name,
            )
        except Exception as exc:
            logger.exception("nightly maintenance step failed", extra={"step": name})
            results[name] = False
            record_event(
                level="ERROR",
                category="task",
                component="maintenance_worker",
                event_code=f"MAINTENANCE_{name.upper()}_FAILED",
                status="failed",
                message=f"夜间维护步骤失败：{name}",
                resource_type="maintenance_step",
                resource_id=name,
                details={"error_type": type(exc).__name__},
            )
    return results


__all__ = [
    "_cleanup_tool_conversations",
    "_cleanup_files_and_stale_tasks",
    "_cleanup_conversion_markdown",
    "_cleanup_history",
    "_cleanup_system_event_logs",
    "_flush_clicks",
    "_queue_deletion",
    "_retry_external_deletions",
    "_reconcile_cleaning_pipeline",
    "reconcile_cleaning_pipeline",
    "nightly_maintenance",
]
