from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import func, select, update
from sqlalchemy.orm import object_session, selectinload

from knowledge_cleaner.chunking import prepare_chunks
from knowledge_cleaner.consultation_rag import (
    ConsultationAnswerCheckError,
    ConsultationRagResponse,
    apply_consultation_answer_check,
    consultation_answer_check_prompt,
    consultation_answers_are_explicitly_bound,
    consultation_source_spans,
    locate_verbatim_consultation_quote,
    recover_contiguous_quote_envelope,
    topic_for_problem_category,
    uncovered_answer_spans,
    validate_consultation_answer_check_input,
    validate_consultation_rag_response,
)
from knowledge_cleaner.consultation_rag import (
    render_case_markdown as render_consultation_rag_case,
)
from knowledge_cleaner.dify import DifyKnowledgeClient

from ...cache import cache
from ...cleaning_leases import LeaseHandle, LeaseLost, WorkerLease, claim_owner, fence_model_task
from ...cleaning_operations import (
    MODEL_DISPATCH_ERRORS,
    LegacyReconciliationRequired,
    ModelDispatchBlocked,
    ModelPriceWindowError,
    acceptance_run_snapshot,
    adopt_dify_operation,
    conservative_cost,
    mark_business_applied,
    mark_response_lost,
    mark_succeeded,
    operation_marker_name,
    prepare_operation,
    prompt_input_upper_bound,
    send_admitted_operation,
    settle_operation,
)
from ...config import get_settings
from ...course_import import _course_text, _route_text
from ...db import SessionLocal
from ...model_cleaning import (
    BailianClient,
    CourseEnrichmentResponse,
    ModelNoResponseError,
    PromptRequest,
    batch_request_line,
    build_custom_id,
    build_model_request_body,
    build_prompt_messages,
    choose_call_mode,
    get_provider_batch_ids,
    model_usage_pair,
    validate_consultation_response,
    validate_semantic_response,
)
from ...model_rate_limit import model_rate_limiter
from ...models import (
    CleaningBatch,
    CleaningDocument,
    CleaningFile,
    CleaningOperation,
    DifyPublicationShard,
    ExternalDeletionTask,
    ModelCleaningTask,
    utcnow,
)
from ...publication_shards import ShardItem, plan_post_shards
from ...sanitization import sanitize_for_knowledge
from ...schemas import CourseRecord, RouteRecord
from ...services.bailian_cleanup import (
    clear_successful_bailian_file_tasks,
    ensure_bailian_cleanup_tasks,
    pending_batch_receipts,
    unresolved_batch_receipts,
)
from ...services.observability import exception_details, record_event, safe_exception_message
from ..celery_app import celery_app

logger = logging.getLogger(__name__)
settings = get_settings()
POST_STRATEGIES = {
    "wechat_public_account_cognition",
    "zsxq_post",
    "xiaobot_post",
}
CONTENT_MODEL_STRATEGIES = frozenset(
    {
        "personal_business_consultation",
        "wechat_public_account_cognition",
        "zsxq_post",
        "xiaobot_post",
    }
)
PROVIDER_TERMINAL = {"completed", "failed", "expired", "cancelled"}
# Dify requires a 50-unit minimum for custom segments.  Keep a conservative
# buffer after sanitization and title/context assembly.
_DIFY_MIN_CUSTOM_SEGMENT_CHARS = 120
_DIFY_MIN_SOURCE_SEGMENT_CHARS = 8
_MODEL_REVIEW_ARTIFACT_MAX_BYTES = 16 * 1024 * 1024


def _normalized_publication_digest(markdown: str) -> str:
    from ...cleaning import normalized_publication_content_sha256

    return normalized_publication_content_sha256(markdown)


def _existing_shard_publication_digest(shard: DifyPublicationShard) -> str:
    """Use normalized final Markdown; unknown legacy digest domains do not match."""

    if shard.markdown:
        return _normalized_publication_digest(shard.markdown)
    return ""


def _source_fallback_enabled(document: CleaningDocument, strategy_code: str) -> bool:
    from ...cleaning import source_markdown_fallback_enabled

    return source_markdown_fallback_enabled(
        strategy_code,
        document.metadata_json or {},
    )


def _model_requires_source_fallback(
    document: CleaningDocument,
    strategy_code: str,
) -> bool:
    if document.status == "excluded":
        return False
    if document.status in {"failed", "review_required"}:
        return True
    audit = document.audit_json or {}
    if (
        audit.get("source_markdown_fallback_blocked") is True
        or audit.get("validated_post_review_accepted") is True
    ):
        return False
    model_result = audit.get("model_result") or {}
    disposition = str(model_result.get("disposition") or "").lower()
    return disposition in {"review", "review_required"} or bool(audit.get("review_original_error"))


def _apply_source_markdown_fallback(
    document: CleaningDocument,
    strategy_code: str,
    *,
    source_markdown: str,
    source_metadata: dict[str, Any],
    source_chunking: dict[str, Any],
) -> bool:
    """Persist a review artifact and stop; never auto-publish source text.

    The function name is retained because older worker call sites use it.  A
    contract failure is a human decision boundary now: the source Markdown is
    kept on the local document for an eventual explicit approval, but its
    status cannot be changed to a publishable state here.
    """

    if document.error_code in MODEL_DISPATCH_ERRORS:
        # No review artifact for an admission failure or an unresolved receipt.
        document.__dict__.pop("_model_review_payload_for_artifact", None)
        document.__dict__.pop("_model_review_request_for_artifact", None)
        document.audit_json = {
            k: v
            for k, v in (document.audit_json or {}).items()
            if k not in {"_model_review_payload", "_model_review_request"}
        }
        return False
    if not source_markdown.strip() or not _model_requires_source_fallback(
        document,
        strategy_code,
    ):
        document.__dict__.pop("_model_review_payload_for_artifact", None)
        document.__dict__.pop("_model_review_request_for_artifact", None)
        return False
    from ...cleaning import preserve_review_reason
    from .cleaning import _content_sha

    original_code = document.error_code
    original_message = document.error_message
    model_payload = document.__dict__.get("_model_review_payload_for_artifact")
    audit = preserve_review_reason(
        document.audit_json,
        original_code,
        original_message,
    )
    model_request = document.__dict__.get("_model_review_request_for_artifact")
    if model_request is None:
        model_request = audit.get("_model_review_request")
    artifact_error = ""
    try:
        artifact_path = _save_model_review_artifact(
            document,
            strategy_code=strategy_code,
            source_markdown=source_markdown,
            source_metadata=source_metadata,
            model_payload=model_payload,
            request_context=model_request,
        )
    except Exception as exc:
        # A bounded/permission failure must not leave a model task stuck in
        # validating.  Fail closed into the same human-review gate while
        # removing transient raw payload/context from the local audit row.
        artifact_path = ""
        artifact_error = safe_exception_message(exc, limit=500)
    audit["source_markdown_fallback"] = {
        "applied": False,
        "review_required": True,
        "reason_code": original_code or "MODEL_REVIEW_OR_FAILURE",
        "model_output_ignored": True,
        "artifact_path": artifact_path,
    }
    if artifact_error:
        audit["source_markdown_fallback"]["artifact_write_error"] = artifact_error
    audit.pop("_model_review_payload", None)
    audit.pop("_model_review_request", None)
    document.__dict__.pop("_model_review_payload_for_artifact", None)
    document.__dict__.pop("_model_review_request_for_artifact", None)
    # Keep the source candidate locally so an explicit approve action can
    # publish it. The review status remains a hard gate until that action.
    document.cleaned_markdown = source_markdown
    document.metadata_json = dict(source_metadata)
    document.chunking_json = dict(source_chunking)
    document.content_sha256 = _content_sha(
        source_markdown,
        document.metadata_json,
        document.chunking_json,
    )
    document.audit_json = audit
    document.status = "review_required"
    document.stage = "review"
    document.error_code = original_code or "MODEL_CONTRACT_INVALID"
    document.error_message = original_message or "模型结果未通过契约校验，需要人工审批"
    document.retryable = False
    record_event(
        level="WARNING",
        category="task",
        component="model_cleaning_worker",
        event_code="CLEANING_SOURCE_MARKDOWN_FALLBACK",
        status="review_required",
        message="模型结果未采用，已保存审核材料并转人工审批；未自动入库",
        resource_type="cleaning_document",
        resource_id=str(document.id or ""),
        details={
            "strategy_code": strategy_code,
            "reason_code": audit["source_markdown_fallback"]["reason_code"],
            "model_output_ignored": True,
        },
        session=object_session(document),
    )
    return False


def _review_artifact_filename(strategy_code: str, original_filename: str) -> str:
    from ...cleaning import normalized_original_filename

    safe = normalized_original_filename(original_filename)
    safe = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._（）()\[\]【】 -]", "_", safe)
    return f"{strategy_code}+{safe[:220]}.json"


def _review_artifact_lock_key(path: Path) -> str:
    return (
        "ai:model-review-artifact:"
        + hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()
    )


def _save_model_review_artifact(
    document: CleaningDocument,
    *,
    strategy_code: str,
    source_markdown: str,
    source_metadata: dict[str, Any],
    model_payload: dict[str, Any] | None = None,
    request_context: dict[str, Any] | None = None,
) -> str:
    """Write an internal, bounded review artifact without leaking source to logs."""

    file_row = getattr(document, "file", None)
    original_filename = str(
        getattr(file_row, "original_filename", "")
        or source_metadata.get("source_filename")
        or document.title
        or "未命名文件"
    )
    root = Path(settings.audit_root) / "model-review"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    target = root / _review_artifact_filename(strategy_code, original_filename)
    audit = document.audit_json or {}
    payload = (
        model_payload
        if model_payload is not None
        else getattr(document, "_model_review_payload_for_artifact", None)
    )
    if payload is None:
        payload = audit.get("_model_review_payload")
    request_fingerprint_source = (
        request_context
        or audit.get("_model_review_request")
        or {
            "title": document.title,
            "metadata": source_metadata,
            "source_sha256": document.content_sha256,
        }
    )
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    entry = {
        "strategy_code": strategy_code,
        "original_filename": original_filename,
        "document_id": str(document.id or ""),
        "item_sequence": int(document.sequence or 0),
        "request_sha256": hashlib.sha256(
            json.dumps(
                request_fingerprint_source,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest(),
        "response_sha256": hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
        "repair_hint_sha256": str(request_fingerprint_source.get("repair_hint_sha256") or ""),
        "model_result": payload,
        "source_markdown_sha256": hashlib.sha256(source_markdown.encode("utf-8")).hexdigest(),
        "error": {
            "code": document.error_code or "MODEL_CONTRACT_INVALID",
            "message": str(document.error_message or "模型结果未通过契约校验")[:500],
        },
        "validation_summary": audit.get("review_original_error") or {},
    }
    lock_key = _review_artifact_lock_key(target)
    with cache.lock(lock_key, ttl=120) as acquired:
        if not acquired:
            raise RuntimeError("模型审核材料正在写入，请稍后重试")
        if target.exists():
            try:
                existing = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                existing = {}
            entries = list(existing.get("entries") or []) if isinstance(existing, dict) else []
        else:
            entries = []
        entries = [item for item in entries if item.get("document_id") != entry["document_id"]]
        entries.append(entry)
        artifact = {
            "artifact_version": 1,
            "strategy_code": strategy_code,
            "original_filename": original_filename,
            "entries": entries,
        }
        serialized = json.dumps(
            artifact,
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        if len(serialized.encode("utf-8")) > _MODEL_REVIEW_ARTIFACT_MAX_BYTES:
            raise ValueError("模型审核材料超过单文件大小上限")
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            fd = os.open(
                str(temporary),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                0o600,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            temporary.chmod(0o600)
            os.replace(temporary, target)
            target.chmod(0o600)
        finally:
            temporary.unlink(missing_ok=True)
    return str(target)


def _client() -> BailianClient:
    return BailianClient(
        api_key=settings.bailian_api_key,
        base_url=settings.bailian_base_url,
        timeout_seconds=180,
    )


def _documents_for_batch(session, batch_id: str) -> list[CleaningDocument]:
    return list(_iter_documents_for_batch(session, batch_id))


def _document_statement(batch_id: str):
    return (
        select(CleaningDocument)
        .join(CleaningFile, CleaningDocument.file_id == CleaningFile.id)
        .where(
            CleaningFile.batch_id == batch_id,
            CleaningFile.dedupe_released_at.is_(None),
            CleaningDocument.status.in_(("awaiting_model", "model_processing")),
        )
        .order_by(
            CleaningFile.created_at,
            CleaningDocument.sequence,
            CleaningDocument.id,
        )
    )


def _iter_documents_for_batch(
    session,
    batch_id: str,
) -> Iterable[CleaningDocument]:
    return session.scalars(_document_statement(batch_id).execution_options(yield_per=500))


def _iter_realtime_document_pages(
    session,
    batch_id: str,
    *,
    page_size: int = 100,
) -> Iterable[list[CleaningDocument]]:
    """Yield bounded realtime work pages so a large batch is resumable."""

    last_id = ""
    while True:
        statement = (
            select(CleaningDocument)
            .join(CleaningFile, CleaningDocument.file_id == CleaningFile.id)
            .where(
                CleaningFile.batch_id == batch_id,
                CleaningFile.dedupe_released_at.is_(None),
                CleaningDocument.status.in_(("awaiting_model", "model_processing")),
                CleaningDocument.id > last_id,
            )
            .order_by(CleaningDocument.id)
            .limit(page_size)
        )
        page = list(session.scalars(statement))
        if not page:
            return
        yield page
        last_id = page[-1].id


def _request(document: CleaningDocument, strategy_code: str) -> PromptRequest:
    blocks = (document.audit_json or {}).get("model_blocks") or {}
    if not isinstance(blocks, dict) or not blocks:
        raise ValueError("模型清洗条目缺少来源块")
    safe_blocks = {
        str(key): str(value)
        for key, value in blocks.items()
        if str(key).strip() and str(value).strip()
    }
    return PromptRequest(
        strategy_code=strategy_code,
        item_id=document.id,
        content_sha256=document.content_sha256,
        title=document.title,
        blocks=safe_blocks,
    )


def _estimated_tokens(request: PromptRequest) -> int:
    total_chars = len(request.title) + sum(
        len(key) + len(value) for key, value in request.blocks.items()
    )
    return max(1, (total_chars + 1) // 2)


def _operation_callback(operation, callback) -> None:
    """Apply a provider result through an operation-only CAS transaction."""

    with SessionLocal() as callback_session:
        setattr(callback_session, "_operation_callback", True)
        current = callback_session.get(CleaningOperation, operation.id)
        if current is None or current.operation_token != operation.operation_token:
            return
        callback(callback_session, current)
        callback_session.commit()


def _apply_realtime_receipts(session, task, document, generation: int) -> None:
    """Fence the exact calls consumed by one document in its projection transaction."""
    markers = [
        f"realtime:{task.id}:{document.id}:{generation + offset + attempt}"
        for offset in (0, 10000, 20000, 30000, 50000, 60000, 80000)
        for attempt in (0, 1)
    ]
    for op in session.scalars(
        select(CleaningOperation).where(
            CleaningOperation.batch_id == task.batch_id,
            CleaningOperation.owner_type == "model_task",
            CleaningOperation.owner_id == task.id,
            CleaningOperation.kind == "bailian_realtime_call",
            CleaningOperation.ordinal == document.sequence,
            CleaningOperation.state == "succeeded",
            CleaningOperation.business_applied_at.is_(None),
            CleaningOperation.provider_marker.in_(markers),
        )
    ).all():
        mark_business_applied(session, op)


def _realtime_operation_success(operation, response) -> None:
    _, usage = response
    pair = (
        model_usage_pair(usage)
        if isinstance(usage, dict) and usage.get("usage_complete") is True
        else None
    )

    def apply(callback_session, current):
        if pair is not None:
            actual_cost = conservative_cost(
                input_tokens=pair[0],
                output_tokens=pair[1],
                input_rate=Decimal(str(current.input_price_per_million)),
                output_rate=Decimal(str(current.output_price_per_million)),
            )
            mark_succeeded(callback_session, current, actual_cost=actual_cost)
        else:
            mark_succeeded(callback_session, current, actual_cost=None)

    _operation_callback(operation, apply)


def _lost_error_code(exc: BaseException) -> str:
    """Keep the provider HTTP status when one exists; text is never stored."""
    import httpx

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.HTTPStatusError):
            return f"PROVIDER_HTTP_{int(current.response.status_code)}"
        current = current.__cause__ or current.__context__
    return "TRANSPORT_UNKNOWN"


def _assert_json_mode_messages(messages: list[dict[str, str]]) -> None:
    """Fail locally before admission if a json_object prompt omits 'json'."""
    if not any("json" in str(m.get("content") or "").lower() for m in messages):
        raise ValueError("json_object 模式要求提示词包含 json 关键词")


def _operation_response_lost(operation, exc: Exception) -> None:
    code = _lost_error_code(exc)
    logger.warning(
        "model operation response lost",
        extra={
            "operation_id": operation.id,
            "error_code": code,
            "exception_class": type(exc).__name__,
            "cause_class": type(exc.__cause__).__name__ if exc.__cause__ else "",
        },
    )
    _operation_callback(
        operation,
        lambda callback_session, current: mark_response_lost(
            callback_session, current, error_code=code
        ),
    )


def _provider_operation_success(operation, value, resource_id: str | None = None) -> None:
    _operation_callback(
        operation,
        lambda callback_session, current: mark_succeeded(
            callback_session,
            current,
            provider_resource_id=resource_id or str(value),
        ),
    )


def _custom_ids_digest(ids: Iterable[str]) -> str:
    return hashlib.sha256(json.dumps(sorted(ids), separators=(",", ":")).encode()).hexdigest()


def _batch_receipt_for(
    task, provider_batch_id: str, custom_ids: set[str]
) -> CleaningOperation | None:
    """Bind a complete response to one frozen shard, including the repair phase."""
    if not custom_ids:
        return None
    session = object_session(task)
    operations = list(
        session.scalars(
            select(CleaningOperation)
            .where(
                CleaningOperation.owner_type == "model_task",
                CleaningOperation.owner_id == task.id,
                CleaningOperation.batch_id == task.batch_id,
                CleaningOperation.provider == "bailian",
                CleaningOperation.kind == "bailian_batch_create",
                CleaningOperation.provider_resource_id == provider_batch_id,
                CleaningOperation.state == "succeeded",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if len(operations) != 1:
        return
    operation = operations[0]
    if operation.business_applied_at is not None:
        return
    # A manually verified absence can advance the ticket generation without
    # changing its phase. Bind the original phase marker and the full digest.
    marker = operation.provider_marker
    suffix = operation.request_fingerprint[:32]
    if marker == f"batch-create:{suffix}":
        prefix = "batch_artifact"
    elif marker == f"repair-create:{suffix}":
        prefix = "repair_batch_artifact"
    else:
        return
    counts = task.result_counts or {}
    manifest = counts.get(prefix + "s")
    count = counts.get(prefix + "_count")
    if (
        not isinstance(manifest, dict)
        or counts.get(prefix + "s_complete") is not True
        or type(count) is not int
        or len(manifest) != count
        or not 0 <= operation.ordinal < count
    ):
        return
    shard = manifest.get(str(operation.ordinal))
    if (
        not isinstance(shard, dict)
        or type(shard.get("ordinal")) is not int
        or shard["ordinal"] != operation.ordinal
        or shard.get("fingerprint") != operation.request_fingerprint
        or type(shard.get("request_count")) is not int
        or shard["request_count"] != len(custom_ids)
        or shard.get("custom_ids_sha256") != _custom_ids_digest(custom_ids)
    ):
        return
    status = counts.get("provider_terminal_batches", {}).get(provider_batch_id, {})
    reported = status.get("request_counts")
    if reported is not None:
        if not isinstance(reported, dict):
            return
        for key in ("total", "completed", "failed"):
            if key in reported and (
                type(reported[key]) is not int or not 0 <= reported[key] <= len(custom_ids)
            ):
                return
        if reported.get("total", len(custom_ids)) != len(custom_ids):
            return
        if (
            "completed" in reported
            and "failed" in reported
            and reported["completed"] + reported["failed"] != len(custom_ids)
        ):
            return
    return operation


def _settle_batch_provider_operation(operation, provider_batch_id: str, usage) -> None:
    """Only settle a verified operation, in the same transaction as its projection."""
    pair = model_usage_pair(usage)
    if not pair or operation is None or operation.provider_resource_id != provider_batch_id:
        return
    session = object_session(operation)
    actual_cost = conservative_cost(
        input_tokens=pair[0],
        output_tokens=pair[1],
        input_rate=Decimal(str(operation.input_price_per_million)),
        output_rate=Decimal(str(operation.output_price_per_million)),
    )
    if settle_operation(session, operation, actual_cost=actual_cost):
        if not mark_business_applied(session, operation):
            raise RuntimeError("用量写入与业务回执未能一同提交")


def _realtime_chat(
    client: BailianClient,
    request: PromptRequest,
    *,
    model: str,
    repair_hint: str = "",
    session=None,
    model_task: ModelCleaningTask | None = None,
    generation: int = 0,
    ordinal: int = 0,
    messages_override: list[dict[str, str]] | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    token_cost = (
        _estimated_tokens(request)
        if messages_override is None
        else prompt_input_upper_bound(messages_override)
    ) + 500
    while True:
        wait_seconds = model_rate_limiter.acquire(
            model=model,
            token_cost=token_cost,
        )
        if wait_seconds <= 0:
            break
        time.sleep(min(60, wait_seconds))
    messages = (
        messages_override
        if messages_override is not None
        else build_prompt_messages(request, repair_hint=repair_hint)
    )
    _assert_json_mode_messages(messages)
    if session is None or model_task is None:
        return client.chat_json(messages, model=model)
    if model_task.lease_token:
        fence_model_task(session, model_task.id, model_task.lease_token)
    body = build_model_request_body(messages, model=model)
    request_fingerprint = hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    (
        price_version,
        effective_date,
        valid_until,
        input_price,
        output_price,
        _discount,
    ) = _price_snapshot("realtime")
    operation = prepare_operation(
        session,
        kind="bailian_realtime_call",
        provider="bailian",
        owner_type="model_task",
        owner_id=model_task.id,
        batch_id=model_task.batch_id,
        request_fingerprint=request_fingerprint,
        generation=generation,
        ordinal=ordinal,
        provider_marker=f"realtime:{model_task.id}:{request.item_id}:{generation}",
        price_model=model,
        price_mode="realtime",
        input_price_per_million=Decimal(str(input_price)),
        output_price_per_million=Decimal(str(output_price)),
        price_version=price_version,
        price_effective_date=effective_date,
        price_valid_until=valid_until,
        input_token_ceiling=prompt_input_upper_bound(messages),
        output_token_ceiling=body["max_tokens"],
        **acceptance_run_snapshot(session, model_task.batch_id),
    )

    def lost(exc):
        _operation_response_lost(operation, exc)
        # The durable operation stays unknown. Retrying this same operation
        # or asking a reviewer to approve the input cannot recover its receipt.
        if isinstance(exc, ModelNoResponseError):
            raise ModelDispatchBlocked("模型请求结果未知，须先核对操作记录") from exc

    response = send_admitted_operation(
        session,
        operation,
        daily_limit=Decimal(str(settings.cleaning_daily_budget_yuan)),
        sender=lambda: client.chat_json(messages, model=model),
        on_success=lambda value: _realtime_operation_success(operation, value),
        on_error=lost,
    )
    if response is None:
        raise ModelDispatchBlocked("模型操作已由其他 worker 占用，禁止重复发送")
    return response


def _clone_evidence_rows(rows: Any) -> list[dict[str, Any]] | None:
    if not isinstance(rows, list):
        return None
    cloned: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get("number")) is not int:
            return None
        if isinstance(row.get("evidence"), list):
            if any(
                not isinstance(item, dict)
                or not isinstance(item.get("span_id"), str)
                or not isinstance(item.get("quote"), str)
                for item in row["evidence"]
            ):
                return None
            entry = {
                "number": row["number"],
                "status": row.get("status"),
                "evidence": [
                    {"span_id": item["span_id"], "quote": item["quote"]} for item in row["evidence"]
                ],
            }
            if "field_support" in row:
                entry["field_support"] = row["field_support"]
            cloned.append(entry)
        elif isinstance(row.get("span_ids"), list) and isinstance(row.get("quotes"), list):
            sids, quotes = row["span_ids"], row["quotes"]
            if len(sids) != len(quotes) or any(
                not isinstance(s, str) or not isinstance(q, str) for s, q in zip(sids, quotes)
            ):
                return None
            entry = {
                "number": row["number"],
                "status": row.get("status"),
                "evidence": [{"span_id": s, "quote": q} for s, q in zip(sids, quotes)],
            }
            if "field_support" in row:
                entry["field_support"] = row["field_support"]
            cloned.append(entry)
        else:
            return None
    return cloned


def _trim_payload_advice_spans(payload: dict[str, Any], dropped_spans: set[str]) -> dict[str, Any]:
    if not dropped_spans or not isinstance(payload.get("cases"), list):
        return payload
    trimmed_cases = []
    for case in payload["cases"]:
        if isinstance(case, dict) and isinstance(case.get("evidence_refs"), list):
            trimmed_cases.append(
                {
                    **case,
                    "evidence_refs": [
                        ref
                        for ref in case["evidence_refs"]
                        if not (
                            isinstance(ref, dict)
                            and ref.get("kind") == "advice"
                            and ref.get("span_id") in dropped_spans
                        )
                    ],
                }
            )
        else:
            trimmed_cases.append(case)
    return {**payload, "cases": trimmed_cases}


def _backfill_uncovered_consultation_answers(
    verified: ConsultationRagResponse,
    request: PromptRequest,
    *,
    client: BailianClient,
    task: ModelCleaningTask,
    session,
    ordinal: int,
    generation: int,
    item_usage: dict[str, int],
    coverage_warnings: list[str] | None = None,
    sections=None,
) -> dict[str, Any]:
    """Stage 4: single bounded pass (generation 80000+g) to assign missed answer spans.

    Fail-safe (Q9): if the backfill call fails or spans remain uncovered, record
    span IDs in ``coverage_warnings`` and publish without blocking.
    """
    uncovered = uncovered_answer_spans(request.blocks, verified)
    owners = {}
    if sections:
        owners = {k: i for i, part in enumerate(sections, 1) for k in part.sources}
        # Recompute on the actual answer interval. Inventory and the header
        # joined to it by the PDF reader are outside the reviewed quotation.
        answered = {
            (bid, ev.quote)
            for case in verified.cases
            for ev in case.evidence
            if ev.kind == "advice"
            for bid in ev.source_block_ids
        }
        uncovered = [
            sid
            for part in sections
            for sid, text in part.sources.items()
            if (sid.split(":")[0], text) not in answered
            and not text.endswith(("？", "?"))
            and len(text) >= 4
        ]
    if not uncovered:
        return verified.model_dump(mode="json")
    all_spans = {key: text for key, (_, text) in consultation_source_spans(request.blocks).items()}
    if sections:
        for part in sections:
            all_spans.update(part.sources)
    candidates = {sid: all_spans[sid] for sid in uncovered[:24] if sid in all_spans}
    keys = list(all_spans)
    context = {}
    for sid in candidates:
        pos = keys.index(sid)
        context[sid] = {
            "nearby": {
                k: all_spans[k]
                for k in keys[max(0, pos - 2) : pos + 3]
                if not owners or owners.get(k) == owners[sid]
            },
            "section_number": owners.get(sid),
        }
    overflow = list(uncovered[24:])
    questions = [
        {"number": i, "question": case.primary_problem, "existing": case.reference_advice}
        for i, case in enumerate(verified.cases, start=1)
    ]
    backfill_messages = [
        {
            "role": "system",
            "content": (
                "你是咨询会议遗漏回答核查员。核对 uncovered 中每条原文是否确实直接回答了 questions 中的某个核心问题。"
                "判断、诊断、解释、做法、策略或下一步行动均算回答；纯鼓劲/鼓励语、背景现状、已有产品盘点或纯标题不算回答。"
                "结合context相邻片段、已有回答和所属章节核对，示例与细则归入同一主题。"
                "返回唯一最直接的number和仅属于遗漏部分的连续原文quote，不要重复existing；"
                '确认非回答时返回{"reason":"background|heading|encouragement|question|unrelated"}，不确定填null。'
                "严禁编造或重复归给多题。只输出 JSON 对象："
                '{"decisions":{"原文编号":{"number":1,"quote":"连续原文"}或null}}。每个传入编号恰好一次。'
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {"questions": questions, "uncovered": candidates, "context": context},
                ensure_ascii=False,
                sort_keys=True,
            ),
        },
    ]
    try:
        adjudicated, bf_usage = _realtime_chat(
            client,
            request,
            model=task.model,
            session=session,
            model_task=task,
            generation=80000 + generation,
            ordinal=ordinal,
            messages_override=backfill_messages,
        )
        for key, count in bf_usage.items():
            item_usage[key] = int(item_usage.get(key) or 0) + count
        decisions = adjudicated.get("decisions")
        if not isinstance(decisions, dict):
            raise ValueError("coverage backfill decisions invalid")
        payload_dict = verified.model_dump(mode="json")
        adjudicated_null: set[str] = set()
        unresolved: list[str] = list(overflow)
        for sid, raw_text in candidates.items():
            if sid not in decisions:
                unresolved.append(sid)
                continue
            decision = decisions[sid]
            if (
                isinstance(decision, dict)
                and set(decision) == {"reason"}
                and decision["reason"]
                in ("background", "heading", "encouragement", "question", "unrelated")
            ):
                adjudicated_null.add(sid)
                continue
            if not isinstance(decision, dict):
                unresolved.append(sid)
                continue
            target_num = decision.get("number")
            raw_quote = decision.get("quote")
            exact = (
                locate_verbatim_consultation_quote(raw_quote, raw_text)
                if isinstance(raw_quote, str)
                else None
            )
            if (
                type(target_num) is not int
                or not 1 <= target_num <= len(payload_dict["cases"])
                or exact is None
            ):
                unresolved.append(sid)
                continue
            if owners and owners.get(sid) != target_num:
                raise ConsultationAnswerCheckError("咨询回答归属冲突")
            block_id = sid.split(":", 1)[0]
            target_case = payload_dict["cases"][target_num - 1]
            existing_advice = [
                ev
                for ev in target_case.get("evidence") or []
                if isinstance(ev, dict) and ev.get("kind") == "advice"
            ]
            if len(existing_advice) >= 24:
                unresolved.append(sid)
                continue
            candidate_payload = json.loads(json.dumps(payload_dict))
            candidate_payload["cases"][target_num - 1]["evidence"].append(
                {
                    "kind": "advice",
                    "quote": exact,
                    "source_block_ids": [block_id],
                }
            )
            try:
                revalidated = validate_consultation_rag_response(
                    candidate_payload,
                    source_blocks=request.blocks,
                )
                payload_dict = revalidated.model_dump(mode="json")
            except ValueError as exc:
                if any(k in str(exc) for k in ("归给多个", "另一个", "否定", "出处与原文不符")):
                    raise ConsultationAnswerCheckError("咨询回答归属冲突") from exc
                unresolved.append(sid)
        still_uncovered = [
            sid
            for sid in uncovered_answer_spans(request.blocks, payload_dict)
            if sid not in adjudicated_null and (not sections or sid in candidates)
        ]
        for sid in unresolved:
            if sid not in still_uncovered and sid not in adjudicated_null:
                still_uncovered.append(sid)
        if still_uncovered and coverage_warnings is not None:
            coverage_warnings.extend(still_uncovered)
        return payload_dict
    except (
        LeaseLost,
        ModelPriceWindowError,
        ModelDispatchBlocked,
        LegacyReconciliationRequired,
        ConsultationAnswerCheckError,
    ):
        raise
    except Exception:
        if coverage_warnings is not None:
            coverage_warnings.extend(uncovered)
        return verified.model_dump(mode="json")


def _check_live_consultation_answers(
    request: PromptRequest,
    payload: dict[str, Any],
    *,
    client: BailianClient,
    task: ModelCleaningTask,
    session,
    ordinal: int,
    generation: int,
    item_usage: dict[str, int],
    coverage_warnings: list[str] | None = None,
) -> dict[str, Any]:
    if (
        request.strategy_code != "personal_business_consultation"
        or str(payload.get("schema_version") or "") != "consultation-rag-v1"
    ):
        return payload
    from knowledge_cleaner.consultation_outline import assemble, make_outline, review_messages

    sections = make_outline(request.blocks)
    if sections:
        checked, usage = _realtime_chat(
            client,
            request,
            model=task.model,
            session=session,
            model_task=task,
            generation=10000 + generation,
            ordinal=ordinal,
            messages_override=review_messages(sections),
        )
        for key, count in usage.items():
            item_usage[key] = int(item_usage.get(key) or 0) + count
        verified = assemble(sections, payload, checked, request.blocks)
        return _backfill_uncovered_consultation_answers(
            verified,
            request,
            client=client,
            task=task,
            session=session,
            ordinal=ordinal,
            generation=generation,
            item_usage=item_usage,
            coverage_warnings=coverage_warnings,
            sections=sections,
        )
    if consultation_answers_are_explicitly_bound(payload, request.blocks):
        verified_fast = validate_consultation_rag_response(
            payload,
            source_blocks=request.blocks,
        )
        return _backfill_uncovered_consultation_answers(
            verified_fast,
            request,
            client=client,
            task=task,
            session=session,
            ordinal=ordinal,
            generation=generation,
            item_usage=item_usage,
            coverage_warnings=coverage_warnings,
        )
    validate_consultation_answer_check_input(payload, request.blocks)
    system, data = consultation_answer_check_prompt(payload, request.blocks)
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(data, ensure_ascii=False, sort_keys=True)},
    ]
    checked = None
    try:
        # Separate generation range: the evidence check cannot consume an
        # extraction retry's idempotency marker.
        checked, usage = _realtime_chat(
            client,
            request,
            model=task.model,
            session=session,
            model_task=task,
            generation=10000 + generation,
            ordinal=ordinal,
            messages_override=messages,
        )
        for key, count in usage.items():
            item_usage[key] = int(item_usage.get(key) or 0) + count

        questions = data["questions"]
        expected_ids = {question["number"] for question in questions}
        rows = checked.get("answers")
        rows = [] if rows is None else rows
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or type(row.get("number")) is not int for row in rows
        ):
            raise ConsultationAnswerCheckError("咨询回答复核缺少问题结果")
        answered_ids = {row["number"] for row in rows}
        if len(answered_ids) != len(rows) or not answered_ids <= expected_ids:
            raise ConsultationAnswerCheckError("咨询回答复核引用或问题编号无效")

        missing_ids = expected_ids - answered_ids
        if missing_ids:
            missing_data = {
                **data,
                "questions": [q for q in questions if q["number"] in missing_ids],
                "required_question_numbers": sorted(missing_ids),
            }
            repair_messages = [
                {
                    "role": "system",
                    "content": system
                    + (
                        "严格按 required_question_numbers 的编号逐一填写，每个编号必须有一行。"
                        "只处理本轮列出的缺项，不确定要明确填写 uncertain，而不是省略。"
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(missing_data, ensure_ascii=False, sort_keys=True),
                },
            ]
            additional, fix_usage = _realtime_chat(
                client,
                request,
                model=task.model,
                session=session,
                model_task=task,
                generation=20000 + generation,
                ordinal=ordinal,
                messages_override=repair_messages,
            )
            for key, count in fix_usage.items():
                item_usage[key] = int(item_usage.get(key) or 0) + count
            fixed_rows = additional.get("answers")
            if (
                not isinstance(fixed_rows, list)
                or len(fixed_rows) != len(missing_ids)
                or any(
                    not isinstance(row, dict) or type(row.get("number")) is not int
                    for row in fixed_rows
                )
                or {row["number"] for row in fixed_rows} != missing_ids
            ):
                raise ConsultationAnswerCheckError("咨询回答复核缺少问题结果")
            checked = {"answers": rows + fixed_rows}
        all_spans = {
            key: text for key, (_, text) in consultation_source_spans(request.blocks).items()
        }
        source_spans = {**all_spans, **data["source_spans"]}
        question_by_number = {q["number"]: q["question"] for q in questions}
        working_payload = payload
        working_check = checked

        # Stage 1: targeted verbatim quote repair (generation 30000 + g)
        try:
            verified = apply_consultation_answer_check(
                working_payload,
                working_check,
                request.blocks,
                require_exact_quotes=True,
                enforce_field_grounding=True,
            )
            return _backfill_uncovered_consultation_answers(
                verified,
                request,
                client=client,
                task=task,
                session=session,
                ordinal=ordinal,
                generation=generation,
                item_usage=item_usage,
                coverage_warnings=coverage_warnings,
            )
        except ConsultationAnswerCheckError as original_error:
            if "连续引文" in str(original_error):
                fixed_rows = _clone_evidence_rows(working_check.get("answers"))
                if fixed_rows is None:
                    raise original_error
                corrections: dict[str, dict[str, str]] = {}
                patches: dict[str, dict[str, Any]] = {}
                excluded_by_q = {
                    q["number"]: set(q.get("not_answer_span_ids") or ()) for q in questions
                }
                for row_copy in fixed_rows:
                    q_num = row_copy["number"]
                    for i, pair in enumerate(row_copy["evidence"]):
                        sid, quote = pair["span_id"], pair["quote"]
                        source = source_spans.get(sid)
                        if not isinstance(source, str):
                            raise original_error
                        exact = locate_verbatim_consultation_quote(quote, source)
                        if exact is not None:
                            pair["quote"] = exact
                            continue
                        unique_hits = [
                            (cand_sid, hit)
                            for cand_sid, cand_src in source_spans.items()
                            if cand_sid not in excluded_by_q.get(q_num, set())
                            for hit in (locate_verbatim_consultation_quote(quote, cand_src),)
                            if hit is not None
                        ]
                        if len(unique_hits) == 1:
                            pair["span_id"], pair["quote"] = unique_hits[0]
                            continue
                        key = f"{q_num}:{i}"
                        patches[key] = pair
                        corrections[key] = {
                            "source": source,
                            "span_id": sid,
                            "question": question_by_number[q_num],
                        }
                if corrections:
                    if len(corrections) > 8:
                        raise original_error
                    correction_messages = [
                        {
                            "role": "system",
                            "content": (
                                "只修复当前列出的原文引用。每个编号只能从自己的 source 原封不动复制连续的一整段原话"
                                "（连同中间的括号、举例、标点一并完整保留，严禁跳过括号或删减中间字词；"
                                "拿不准起止就直接原样复制整句 source）。保留条件、否定和频次。"
                                "不改问题编号，不换原文来源，不改写，不拼接。"
                                "如果 source 没直接回答该问题，填 null。"
                                '只输出 JSON 对象：{"quotes":{"编号":"连续原文"}}。'
                                "只回答传入编号，每个恰好一次。"
                            ),
                        },
                        {
                            "role": "user",
                            "content": json.dumps(
                                {"corrections": corrections}, ensure_ascii=False, sort_keys=True
                            ),
                        },
                    ]
                    repaired, repair_usage = _realtime_chat(
                        client,
                        request,
                        model=task.model,
                        session=session,
                        model_task=task,
                        generation=30000 + generation,
                        ordinal=ordinal,
                        messages_override=correction_messages,
                    )
                    for key, count in repair_usage.items():
                        item_usage[key] = int(item_usage.get(key) or 0) + count
                    supplied = repaired.get("quotes")
                    if not isinstance(supplied, dict) or set(supplied) != set(corrections):
                        raise original_error
                    null_span_ids: set[str] = set()
                    for key, quote in supplied.items():
                        if quote is None:
                            patches[key]["_drop"] = True
                            null_span_ids.add(corrections[key]["span_id"])
                            continue
                        raw = corrections[key]["source"]
                        exact = (
                            recover_contiguous_quote_envelope(quote, raw)
                            if isinstance(quote, str)
                            else None
                        )
                        if exact is None and isinstance(quote, str):
                            q_num = int(key.split(":", 1)[0])
                            reloc = [
                                (cand_sid, hit)
                                for cand_sid, cand_src in source_spans.items()
                                if cand_sid not in excluded_by_q.get(q_num, set())
                                for hit in (locate_verbatim_consultation_quote(quote, cand_src),)
                                if hit is not None
                            ]
                            if len(reloc) == 1:
                                patches[key]["span_id"], exact = reloc[0]
                        if exact is None:
                            raise original_error
                        patches[key]["quote"] = exact
                    if null_span_ids:
                        kept_span_ids: set[str] = set()
                        for row_copy in fixed_rows:
                            row_copy["evidence"] = [
                                item for item in row_copy["evidence"] if not item.get("_drop")
                            ]
                            if not row_copy["evidence"] and row_copy.get("status") == "answered":
                                row_copy["status"] = "unanswered"
                            for item in row_copy["evidence"]:
                                kept_span_ids.add(item["span_id"])
                        working_payload = _trim_payload_advice_spans(
                            working_payload, null_span_ids - kept_span_ids
                        )
                working_check = {"answers": fixed_rows}

        # Stage 2: single-owner disambiguation on overlapping span claims (generation 50000 + g)
        try:
            verified = apply_consultation_answer_check(
                working_payload,
                working_check,
                request.blocks,
                require_exact_quotes=True,
                enforce_field_grounding=True,
            )
            return _backfill_uncovered_consultation_answers(
                verified,
                request,
                client=client,
                task=task,
                session=session,
                ordinal=ordinal,
                generation=generation,
                item_usage=item_usage,
                coverage_warnings=coverage_warnings,
            )
        except ConsultationAnswerCheckError as scope_error:
            if "归给多个" in str(scope_error):
                fixed_rows = _clone_evidence_rows(working_check.get("answers"))
                if fixed_rows is None:
                    raise scope_error
                by_span: dict[str, list[tuple[int, int, int, str]]] = {}
                for row_copy in fixed_rows:
                    if row_copy.get("status") != "answered":
                        continue
                    for pair in row_copy["evidence"]:
                        sid = pair["span_id"]
                        raw = re.sub(r"\s+", "", all_spans.get(sid, ""))
                        exact = locate_verbatim_consultation_quote(pair["quote"], raw)
                        if exact is None or exact not in raw:
                            raise scope_error
                        pos = raw.index(exact)
                        by_span.setdefault(sid, []).append(
                            (row_copy["number"], pos, pos + len(exact), exact)
                        )
                conflicts: dict[str, dict[str, Any]] = {}
                for sid, claims in by_span.items():
                    overlapped_nums = {
                        num
                        for idx, a in enumerate(claims)
                        for b in claims[idx + 1 :]
                        if a[0] != b[0] and not (a[2] <= b[1] or b[2] <= a[1])
                        for num in (a[0], b[0])
                    }
                    if overlapped_nums:
                        seen_n: set[int] = set()
                        cands = []
                        for num, _s, _e, qt in claims:
                            if num in overlapped_nums and num not in seen_n:
                                seen_n.add(num)
                                cands.append(
                                    {
                                        "number": num,
                                        "question": question_by_number[num],
                                        "quote": qt,
                                    }
                                )
                        conflicts[sid] = {"source": all_spans[sid], "candidates": cands}
                if not conflicts or len(conflicts) > 8:
                    raise scope_error
                owner_messages = [
                    {
                        "role": "system",
                        "content": (
                            "你是咨询会议归属裁决员。同一段原文回答最多只能归给最直接回应的唯一一个问题。"
                            "对每个冲突编号，从 candidates 中选出该 source 最直接回答的唯一一个 number；"
                            "如果确实无法判断唯一归属，填 null。"
                            '只输出 JSON 对象：{"owners":{"原文编号":问题编号或null}}。'
                            "只回答传入编号，每个恰好一次。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            {"conflicts": conflicts}, ensure_ascii=False, sort_keys=True
                        ),
                    },
                ]
                resolved, owner_usage = _realtime_chat(
                    client,
                    request,
                    model=task.model,
                    session=session,
                    model_task=task,
                    generation=50000 + generation,
                    ordinal=ordinal,
                    messages_override=owner_messages,
                )
                for key, count in owner_usage.items():
                    item_usage[key] = int(item_usage.get(key) or 0) + count
                owners = resolved.get("owners")
                if not isinstance(owners, dict) or set(owners) != set(conflicts):
                    raise scope_error
                losers_by_span: dict[str, set[int]] = {}
                for sid, chosen in owners.items():
                    valid_nums = {c["number"] for c in conflicts[sid]["candidates"]}
                    if type(chosen) is not int or chosen not in valid_nums:
                        raise scope_error
                    losers_by_span[sid] = valid_nums - {chosen}
                for row_copy in fixed_rows:
                    num = row_copy["number"]
                    row_copy["evidence"] = [
                        pair
                        for pair in row_copy["evidence"]
                        if num not in losers_by_span.get(pair["span_id"], set())
                    ]
                    if not row_copy["evidence"] and row_copy.get("status") == "answered":
                        row_copy["status"] = "unanswered"
                working_check = {"answers": fixed_rows}

        # Stage 3: targeted verification of unaccounted first-pass advice refs (generation 60000 + g)
        try:
            verified = apply_consultation_answer_check(
                working_payload,
                working_check,
                request.blocks,
                require_exact_quotes=True,
                enforce_field_grounding=True,
            )
            return _backfill_uncovered_consultation_answers(
                verified,
                request,
                client=client,
                task=task,
                session=session,
                ordinal=ordinal,
                generation=generation,
                item_usage=item_usage,
                coverage_warnings=coverage_warnings,
            )
        except ConsultationAnswerCheckError as unconfirmed_error:
            if "未经独立复核" not in str(unconfirmed_error):
                raise
            fixed_rows = _clone_evidence_rows(working_check.get("answers"))
            cases_list = working_payload.get("cases")
            if fixed_rows is None or not isinstance(cases_list, list):
                raise unconfirmed_error
            claimed = {
                pair["span_id"]
                for row_copy in fixed_rows
                if row_copy.get("status") == "answered"
                for pair in row_copy["evidence"]
            }
            unaccounted: dict[str, str] = {}
            for case in cases_list:
                if not isinstance(case, dict):
                    continue
                for ref in case.get("evidence_refs") or []:
                    if isinstance(ref, dict) and ref.get("kind") == "advice":
                        sid = ref.get("span_id")
                        if isinstance(sid, str) and sid in all_spans and sid not in claimed:
                            unaccounted[sid] = all_spans[sid]
            if not unaccounted or len(unaccounted) > 8:
                raise unconfirmed_error
            verify_messages = [
                {
                    "role": "system",
                    "content": (
                        "你是咨询会议原文复核员。核对以下 unaccounted 中的每条原文是否确实直接回答了 questions 中的某个问题。"
                        "解释、判断、原因、做法或下一步行动都算回答；背景、现状、目标、提问或已发生事实不算回答。"
                        "若直接回答了某题，返回唯一最直接的 number 和该原文内的连续原文 quote；"
                        "若未直接回答任何一题，填 null。"
                        '只输出 JSON 对象：{"decisions":{"原文编号":{"number":1,"quote":"连续原文"}或null}}。'
                        "每个传入编号恰好一次。"
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "questions": [
                                {"number": n, "question": q}
                                for n, q in sorted(question_by_number.items())
                            ],
                            "unaccounted": unaccounted,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                },
            ]
            adjudicated, adj_usage = _realtime_chat(
                client,
                request,
                model=task.model,
                session=session,
                model_task=task,
                generation=60000 + generation,
                ordinal=ordinal,
                messages_override=verify_messages,
            )
            for key, count in adj_usage.items():
                item_usage[key] = int(item_usage.get(key) or 0) + count
            decisions = adjudicated.get("decisions")
            if not isinstance(decisions, dict) or set(decisions) != set(unaccounted):
                raise unconfirmed_error
            row_by_num = {row_copy["number"]: row_copy for row_copy in fixed_rows}
            rejected_spans: set[str] = set()
            for sid, decision in decisions.items():
                if decision is None:
                    rejected_spans.add(sid)
                    continue
                if not isinstance(decision, dict):
                    raise unconfirmed_error
                target_num = decision.get("number")
                raw_quote = decision.get("quote")
                exact = (
                    locate_verbatim_consultation_quote(raw_quote, all_spans[sid])
                    if isinstance(raw_quote, str)
                    else None
                )
                if type(target_num) is not int or target_num not in row_by_num or exact is None:
                    raise unconfirmed_error
                target_row = row_by_num[target_num]
                target_row["status"] = "answered"
                target_row["evidence"].append({"span_id": sid, "quote": exact})
            working_payload = _trim_payload_advice_spans(working_payload, rejected_spans)
            verified = apply_consultation_answer_check(
                working_payload,
                {"answers": fixed_rows},
                request.blocks,
                require_exact_quotes=True,
                enforce_field_grounding=True,
            )
            return _backfill_uncovered_consultation_answers(
                verified,
                request,
                client=client,
                task=task,
                session=session,
                ordinal=ordinal,
                generation=generation,
                item_usage=item_usage,
                coverage_warnings=coverage_warnings,
            )
    except (LeaseLost, ModelPriceWindowError, ModelDispatchBlocked, LegacyReconciliationRequired):
        raise
    except Exception as exc:
        # The retry budget for this check is one invocation. Existing callers
        # record the text-free hold and keep the source for diagnosis.
        categories = (
            ("连续引文", "answer_nonverbatim"),
            ("遗漏否定", "answer_negation_omitted"),
            ("仅复述目标", "goal_not_answer"),
            ("归给多个", "answer_scope_conflict"),
            ("无法确定", "answer_uncertain"),
            ("未经独立复核", "extractor_verifier_disagreement"),
            ("未定位到对应原文", "extractor_verifier_disagreement"),
            ("引文须逐一对应", "answer_quote_count"),
            ("缺少问题结果", "answer_question_count"),
            ("引用或问题编号", "answer_reference_invalid"),
            ("结构无效", "answer_shape_invalid"),
        )
        reason = next((code for clue, code in categories if clue in str(exc)), None)
        error = ConsultationAnswerCheckError("咨询回答核验未通过，未自动入库")
        error.diagnostic_code = reason or (
            "answer_provider_no_response" if checked is None else "answer_contract_failed"
        )
        raise error from exc


def _record_consultation_coverage_warnings(document: CleaningDocument, warnings: list[str]) -> None:
    audit = dict(document.audit_json or {})
    if warnings:
        audit["consultation_coverage_warnings"] = list(dict.fromkeys(warnings))
    else:
        audit.pop("consultation_coverage_warnings", None)
    document.audit_json = audit


def _batch_artifact(path: Path, ordinal: int) -> dict[str, Any]:
    """Hash bytes and the unordered response identity set, without storing raw IDs."""
    digest = hashlib.sha256()
    input_ceiling = 0
    output_ceiling = 0
    ids: set[str] = set()
    with path.open("rb") as lines:
        for raw_line in lines:
            digest.update(raw_line)
            if not raw_line.strip():
                continue
            item = json.loads(raw_line)
            key = item.get("custom_id")
            if not isinstance(key, str) or not key or key in ids:
                raise ValueError("Batch 分片的请求标识缺失或重复")
            ids.add(key)
            body = item.get("body") or {}
            input_ceiling += prompt_input_upper_bound(body.get("messages") or [])
            output_ceiling += int(body.get("max_tokens") or 12000)
    return {
        "ordinal": ordinal,
        "fingerprint": digest.hexdigest(),
        "request_count": len(ids),
        "custom_ids_sha256": _custom_ids_digest(ids),
        "input_token_ceiling": input_ceiling,
        "output_token_ceiling": output_ceiling,
    }


def _send_provider_operation(
    session,
    operation,
    *,
    sender,
    resource_id: str | None = None,
):
    value = send_admitted_operation(
        session,
        operation,
        daily_limit=Decimal(str(settings.cleaning_daily_budget_yuan)),
        sender=sender,
        on_success=lambda result: _provider_operation_success(operation, result, resource_id),
        on_error=lambda exc: _operation_response_lost(operation, exc),
    )
    if value is None:
        if operation.state == "succeeded" and operation.provider_resource_id:
            return operation.provider_resource_id
        raise ModelNoResponseError("清洗操作已由其他 worker 占用，禁止重复发送")
    return value


def _validation_error_entries(exc: Exception) -> list[dict[str, str]]:
    errors_method = getattr(exc, "errors", None)
    if not callable(errors_method):
        return []
    try:
        errors = errors_method()
    except Exception:
        return []
    entries: list[dict[str, str]] = []
    for error in errors if isinstance(errors, list) else []:
        if not isinstance(error, dict):
            continue
        location = ".".join(str(item) for item in error.get("loc") or ())
        error_type = str(error.get("type") or "validation_error")
        message = str(error.get("msg") or "")
        if "包含不匹配的事实状态" in message:
            code = "fact_state_mismatch"
        elif "Field required" in message or "字段必填" in message:
            code = "missing_field"
        elif "valid list" in message or "有效列表" in message:
            code = "invalid_list"
        else:
            code = error_type
        entries.append({"path": location or "root", "code": code})
    return entries[:8]


def _safe_model_value_error_code(message: str) -> str:
    """Map semantic contract failures to stable, non-content error codes."""

    mappings = (
        ("咨询结构章节不能重复", "duplicate_sections"),
        ("咨询结果引用未知来源块", "unknown_source_block"),
        ("咨询结果包含来源块未支持的数字或日期", "unsupported_source_number"),
        ("咨询结果改变了来源块的否定状态", "negation_state_mismatch"),
        ("咨询结果改变了来源块的人物归属", "person_attribution_mismatch"),
        ("咨询章节与事实状态不一致", "section_fact_state_mismatch"),
        ("source_block_ids必须唯一且非空", "invalid_source_block_ids"),
        ("决策单元至少需要problem或mechanism_or_diagnosis", "missing_case_problem"),
        ("非E0决策单元必须包含actions", "missing_case_actions"),
        ("E2/E3必须包含observed_outcomes", "missing_observed_outcomes"),
        ("整体E2/E3必须至少包含一个已观察结果", "missing_overall_observed_result"),
        ("source_coverage必须完整覆盖输入来源块", "source_coverage"),
        ("retrieval_queries必须为中文自然问法", "retrieval_query_language"),
        ("缺少background或problem证据", "missing_case_evidence"),
        ("reference_advice缺少advice证据", "unverified_advice"),
        ("reference_advice不是可回溯原文", "unverified_advice"),
        ("背景/问题表现包含建议或未来动作", "non_factual_case_field"),
        ("问题高度重复，疑似过度拆分", "duplicate_cases"),
    )
    for marker, code in mappings:
        if marker in message:
            return code
    return "semantic_contract_error"


def _model_contract_error_message(exc: Exception) -> str:
    if isinstance(exc, ModelNoResponseError):
        return "模型未返回可用结果（已按文档重试一次）"
    entries = _validation_error_entries(exc)
    if entries:
        details = "; ".join(f"path={entry['path']},code={entry['code']}" for entry in entries)
        return f"模型契约校验失败（脱敏）: {details}"
    message = str(exc)
    if "包含不匹配的事实状态" in message:
        return "模型契约校验失败（脱敏）: code=fact_state_mismatch"
    if "完整覆盖" in message:
        return "模型契约校验失败（脱敏）: code=source_coverage"
    if isinstance(exc, ValueError):
        return f"模型契约校验失败（脱敏）: code={_safe_model_value_error_code(message)}"
    return f"模型契约校验失败（脱敏）: code={type(exc).__name__}"


def _post_evidence_retry_hint(exc: Exception, strategy_code: str = "") -> str:
    if isinstance(exc, ValueError):
        message = str(exc)
        if strategy_code == "xiaobot_post" and (
            message.startswith("来源分类区间")
            or (message.startswith("knowledge_unit引用未知来源块") and ".." in message)
        ):
            return (
                "按输入编号核对分类区间的两端，确保每个来源块恰好分类一次。"
                "source_block_ids 必须逐个列出具体证据编号，禁止使用区间。"
            )
        if "knowledge_unit只能引用keep来源块" in message:
            return (
                "逐一核对每个知识单元的 source_block_ids，只能引用 keep_block_ids 中有原文依据的编号，"
                "不得引用 drop_block_ids。删除缺乏依据的表述，不得为保留结论改动来源分类。"
            )
        if "knowledge_unit包含来源未支持的数字或日期" in message:
            return "删除引用来源块无法支持的数字或日期；不要用新的数字替代。"
        if "keep_block_ids 与 drop_block_ids 必须完整覆盖来源块" in message:
            return "每个输入来源块须恰好归入 keep_block_ids 或 drop_block_ids 一次。"
        if any(
            entry["code"] == "too_long" and "source_block_ids" in entry["path"]
            for entry in _validation_error_entries(exc)
        ):
            return "每个知识单元最多引用 50 个来源块；保留全部必要证据，其余不要引。"
    return ""


def _model_contract_retry_hint(exc: Exception) -> str:
    """Return a safe, structural-only correction request for one retry.

    The provider never receives the failed payload or source filename.  The
    hint contains only a stable contract requirement, so it can repair common
    Qwen JSON omissions without weakening the evidence gate.
    """

    message = str(exc)
    entries = _validation_error_entries(exc)
    if any(
        entry["code"] == "too_short"
        and entry["path"].startswith("cases.")
        and entry["path"].endswith(".relevant_background")
        for entry in entries
    ):
        return "先从输入来源块逐字选出能证明本案例已发生事实的背景原文，填入 kind=background 的证据并引用相应块；再据此填写 relevant_background。建议、计划和预期不能充当背景。若原文没有本案例的事实背景和问题证据，就不要输出该案例；不得捏造或借用其他案例的背景，并重新核对所有引文。"
    if "缺少background或problem证据" in message:
        return (
            '检查每个 case 的 evidence_refs：每个 case 必须至少包含一条 {"kind":"problem","span_id":"..."} '
            "指向定位该核心问题的 source_spans 编号；若 relevant_background 非空，还必须包含 "
            '{"kind":"background","span_id":"..."}（无可靠背景则将 relevant_background 设为空数组 []）。'
            "若某个 case 在原文找不到独立的 problem 编号，将其合并回对应主案例，不要保留缺少 problem 证据的案例。"
        )
    if (
        "原文编号" in message
        or "建议编号" in message
        or any(label in message for label in ("建议出处", "建议缺少对应", "清洗结果无建议引用"))
    ):
        return (
            "仅修复有问题的证据编号：从 source_spans 选原文，放入 evidence_refs，附 kind 和 span_id；"
            "建议标 kind=advice；reference_advice 留空，由已核验原文生成。"
            "其他已经正确的背景、问题、分类和案例边界保持不变。没有原文建议不要编。"
        )
    if "risks_or_limits" in message and any(
        entry["code"] == "fact_state_mismatch" for entry in entries
    ):
        return (
            "修复 risks_or_limits 的 EvidenceItem.status：该数组只能使用 "
            "consultant_judgment 或 derived_condition；不得使用 customer_fact、"
            "observed_result、decision 或 planned_action。保持原文证据，不要改写 text。"
        )
    for entry in entries:
        path = entry["path"]
        if entry["code"] == "fact_state_mismatch" and "risks_or_limits" in path:
            return (
                "修复 risks_or_limits 的 EvidenceItem.status：该数组只能使用 "
                "consultant_judgment 或 derived_condition；不得使用 customer_fact、"
                "observed_result、decision 或 planned_action。保持原文证据，不要改写 text。"
            )
        if entry["code"] == "fact_state_mismatch":
            return (
                "严格按字段语义修复 EvidenceItem.status，不要改变 text 或来源块："
                "local_context 只能 customer_fact/observed_result；problem 只能 "
                "customer_fact/consultant_judgment；mechanism_or_diagnosis 只能 "
                "consultant_judgment；actions 只能 planned_action/decision；"
                "observed_outcomes 只能 observed_result；stated_conditions 只能 "
                "customer_fact/consultant_judgment/derived_condition；derived_conditions "
                "只能 derived_condition；risks_or_limits 只能 consultant_judgment/derived_condition。"
            )
    if "无法回溯的证据引用" in message:
        return (
            "逐条核对 evidence.quote，必须逐字引用 source_block_ids 对应的连续原文，不能填总结句。"
            "使用 evidence_refs 时只选对应原文编号，不要另写引文。"
            "没有可定位的背景和问题原文，不输出该案例；不要补写原文中不存在的引文。"
        )
    if "完整覆盖" in message:
        return (
            "输入 blocks 的每一个 key 必须且只能出现一次："
            "保留的列入 keep_block_ids，其余列入 drop_block_ids。"
        )
    if "valid list" in message or "Input should be a valid list" in message:
        return (
            "DecisionUnit 的 local_context、problem、mechanism_or_diagnosis、actions、"
            "observed_outcomes、stated_conditions、derived_conditions、risks_or_limits，"
            "以及 shared_context/objectives/time_sensitive_items，必须都是 EvidenceItem 对象数组；"
            "每项包含 text、status、source_block_ids，不能把整段字符串直接填入数组字段。"
        )
    if "E2/E3必须包含observed_outcomes" in message:
        return (
            "若输入来源没有明确已观察结果，decision_unit.evidence_level 只能使用 E0 或 E1；"
            "不要为了满足字段虚构 observed_outcomes。只有来源明确写出实际结果时才使用 E2/E3，"
            "并将该结果以 status=observed_result 的 EvidenceItem 放入 observed_outcomes。"
        )
    value_error_code = _safe_model_value_error_code(message)
    if value_error_code == "duplicate_sections":
        return "每个咨询章节 heading 必须唯一；不要重复输出同名章节，保留有来源依据的章节。"
    if value_error_code == "unknown_source_block":
        return "每个 source_block_ids 只能引用输入 blocks 中已有的 key，不要创建或改写来源块 key。"
    if value_error_code == "unsupported_source_number":
        return "不要新增来源 blocks 未出现的数字、日期、比例或金额；无法保留时删除该表述。"
    if value_error_code == "negation_state_mismatch":
        return "保持来源 blocks 的肯定/否定事实状态，不要把肯定改成否定或把否定改成肯定。"
    if value_error_code == "person_attribution_mismatch":
        return "保持来源 blocks 中的人物归属，不要新增人物、替换人物或改变人物与事实的关系。"
    if value_error_code == "section_fact_state_mismatch":
        return (
            "章节 fact_state 必须匹配 heading：顾问判断只能 advisor_judgment；"
            "已确认决定只能 decision；行动计划只能 plan 或 decision；实际结果只能 actual_result。"
        )
    if "包含不匹配的事实状态" in message:
        return (
            "严格按数组语义设置 EvidenceItem.status：local_context 只能 customer_fact 或 observed_result；"
            "problem 只能 customer_fact 或 consultant_judgment；mechanism_or_diagnosis 只能 consultant_judgment；"
            "actions 只能 planned_action 或 decision；observed_outcomes 只能 observed_result；"
            "stated_conditions 只能 customer_fact、consultant_judgment 或 derived_condition；"
            "derived_conditions 只能 derived_condition；risks_or_limits 只能 consultant_judgment 或 derived_condition。"
        )
    if "未知来源块" in message or "来源块不能重复归类" in message:
        return "只可使用输入 blocks 中已有的 key，每个 key 只能归类一次。"
    if "否定状态" in message:
        return "不得改变来源中的肯定或否定事实状态；没有证据的章节不要输出。"
    if "数字或日期" in message:
        return "不得增加来源块未出现的数字、日期、比例或金额。"
    if "背景/问题表现包含建议或未来动作" in message:
        return (
            "relevant_background 和 problem_signals 只能保留来源中已经发生的事实或明确的当前表现；"
            "删除其中的建议、应该、计划、希望、未来动作和预计结果。若建议有原文依据，"
            "只能逐字放入 reference_advice，并确保 evidence 中有 kind=advice 的对应原文；"
            "不要新增案例、人物或事实。"
        )
    if "人物归属" in message:
        return "不得增加或变更来源块中的人物归属。"
    if "课程目录模型未返回课程描述" in message:
        return "课程记录若有来源依据请填写 description；只能依据输入来源块概括，不得编造事实；无依据时留空，由服务按来源事实兜底或阻断。"
    if "课程目录模型未返回方向候选" in message:
        return "课程记录只有在输入来源有依据时才填写 direction_candidate；不得猜测或改名、改链接，无依据时留空并接受自动原子阻断。"
    if "学习路线模型未返回路线目标" in message:
        return "路线记录只有在输入来源有依据时才填写 route_target；只能概括来源中的适用目标，不得从名称或顺序猜测、不得编造收益承诺。"
    return "字段、枚举值、来源块引用和 JSON 类型必须完全符合系统提示。"


def _candidate_fingerprint(documents: Iterable[CleaningDocument], prompt_version: str) -> str:
    digest = hashlib.sha256()
    for item in documents:
        digest.update(f"{item.id}:{item.content_sha256}\n".encode("utf-8"))
    digest.update(f"prompt:{prompt_version}".encode("utf-8"))
    return digest.hexdigest()


def _price_snapshot(mode: str) -> tuple[str, str, str, float, float, float]:
    """Return the price snapshot and discount for the selected call mode."""

    if mode == "batch":
        return (
            settings.cleaning_price_version,
            settings.cleaning_price_effective_date,
            settings.cleaning_price_valid_until,
            settings.cleaning_input_price_per_million,
            settings.cleaning_output_price_per_million,
            0.5,
        )
    return (
        settings.cleaning_realtime_price_version,
        settings.cleaning_realtime_price_effective_date,
        settings.cleaning_realtime_price_valid_until,
        settings.cleaning_realtime_input_price_per_million,
        settings.cleaning_realtime_output_price_per_million,
        1.0,
    )


def _catalog_auto_block_reason(
    *,
    estimated_cost_high: float,
    price_version: str,
    effective_date: str,
    valid_until: str,
    input_price: float,
    output_price: float,
) -> str:
    """Return a stable reason when upload-only catalogue automation is unsafe."""

    if not price_version:
        return "价格版本缺失"
    if not effective_date:
        return "价格生效日期缺失"
    if not valid_until:
        return "价格有效期缺失"
    if input_price <= 0 or output_price <= 0:
        return "模型价格未配置"
    try:
        effective = datetime.fromisoformat(effective_date).date()
        valid_until_date = datetime.fromisoformat(valid_until).date()
    except ValueError:
        return "价格日期格式无效"
    today = datetime.now(timezone.utc).date()
    if effective > today:
        return "价格快照尚未生效"
    if valid_until_date < today:
        return "价格快照已过期"
    if estimated_cost_high > settings.course_catalog_auto_approve_cost_max:
        return "预估费用超过自动审批上限"
    return ""


def _fail_catalog_auto_run(session, batch: CleaningBatch, reason: str) -> None:
    """Fail every source item together; never publish a partial catalogue."""

    error_code = "CATALOG_AUTO_PUBLISH_BLOCKED"
    error_message = f"课程目录自动发布已阻断：{reason}"
    documents = session.scalars(
        select(CleaningDocument).join(CleaningFile).where(CleaningFile.batch_id == batch.id)
    )
    for document in documents:
        if document.status == "excluded":
            continue
        # Keep the document-level model/validation failure that caused the
        # atomic catalogue run to stop.  The batch-level block is only a
        # publication summary and must not erase the actionable root cause.
        if document.status in {"failed", "review_required"} and document.error_code:
            document.retryable = False
            continue
        document.status = "failed"
        document.stage = "failed"
        document.error_code = error_code
        document.error_message = error_message
        document.retryable = False
    for file_row in session.scalars(select(CleaningFile).where(CleaningFile.batch_id == batch.id)):
        file_row.status = "failed"
        file_row.outcome = "failed"
        file_row.stage = "failed"
        file_row.error_code = error_code
        file_row.error_message = error_message
    batch.status = "completed"


def _daily_model_reserved_cost(session) -> Decimal:
    """Return today's conservative model-cost reservation in server timezone."""

    from zoneinfo import ZoneInfo

    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    total = Decimal("0")
    # A failed provider call may still have consumed tokens. Keep its
    # reservation for the day; only tasks explicitly cancelled/superseded
    # before a provider call are excluded.
    excluded_statuses = {"cancelled", "superseded"}
    tasks = session.scalars(select(ModelCleaningTask)).all()
    for task in tasks:
        created_at = task.created_at
        if created_at is None:
            continue
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        if created_at.astimezone(ZoneInfo("Asia/Shanghai")).date() != today:
            continue
        if task.status in excluded_statuses:
            continue
        try:
            total += Decimal(str(task.estimated_cost_high or "0"))
        except (InvalidOperation, ValueError):
            logger.warning(
                "invalid model cost reservation task_id=%s",
                task.id,
            )
    return total


def maybe_plan_model_task(batch_id: str) -> str | None:
    """Create exactly one model plan after every source file is parsed."""

    submit_realtime = False
    with SessionLocal() as session:
        from ...cleaning import _assert_reopen_capacity

        _assert_reopen_capacity(session, batch_id)
        batch = session.scalar(
            select(CleaningBatch)
            .where(CleaningBatch.id == batch_id)
            .options(selectinload(CleaningBatch.files))
            .with_for_update()
        )
        if batch is None:
            return None
        from ...cleaning import is_disabled_course_scope

        if is_disabled_course_scope(
            strategy_code=batch.strategy_code,
            knowledge_base_code=batch.knowledge_base_code,
        ):
            for file_row in batch.files:
                for document in file_row.documents:
                    if document.status not in {"succeeded", "completed", "excluded"}:
                        document.status = "failed"
                        document.stage = "failed"
                        document.error_code = "STRATEGY_DISABLED"
                        document.error_message = "课程与学习路线清洗入口已关闭"
                        document.retryable = False
                from .cleaning import _refresh_file_state

                _refresh_file_state(session, file_row.id, commit=False)
            from .cleaning import _finish_batch

            _finish_batch(session, batch.id)
            session.commit()
            return None
        # A concurrent file worker may still be parsing. Wait for its final
        # call rather than pricing an incomplete candidate set.
        if any(
            item.stage in {"upload", "cleaning"} or item.status == "pending" for item in batch.files
        ):
            return None
        existing = session.scalar(
            select(ModelCleaningTask).where(
                ModelCleaningTask.batch_id == batch_id,
                ModelCleaningTask.status.not_in(("failed", "cancelled", "superseded")),
            )
        )
        if existing is not None:
            return existing.id
        auto_catalog = (
            batch.strategy_code == "course_route_catalog" and settings.course_catalog_auto_publish
        )
        candidate_count = 0
        estimated_input = 0
        fingerprint_digest = hashlib.sha256()
        oversized_reason = ""
        for document in _iter_documents_for_batch(session, batch_id):
            request = _request(document, batch.strategy_code)
            tokens = _estimated_tokens(request)
            if tokens > settings.cleaning_candidate_max_tokens:
                if auto_catalog:
                    oversized_reason = "单候选超过模型输入上限"
                else:
                    is_content_strategy = batch.strategy_code in CONTENT_MODEL_STRATEGIES
                    fallback_enabled = _source_fallback_enabled(document, batch.strategy_code)
                    can_publish_source = bool(document.cleaned_markdown.strip())
                    if fallback_enabled and can_publish_source:
                        document.status = (
                            "shard_pending" if batch.strategy_code in POST_STRATEGIES else "pending"
                        )
                        document.stage = document.status
                    else:
                        document.status = "failed" if is_content_strategy else "review_required"
                        document.stage = "failed" if is_content_strategy else "review"
                    document.error_code = "MODEL_INPUT_TOO_LARGE"
                    document.error_message = (
                        "单候选超过自动模型清洗上限，已使用清洗源 Markdown"
                        if fallback_enabled and can_publish_source
                        else (
                            "单候选超过自动模型清洗上限，已跳过"
                            if is_content_strategy
                            else "单候选超过自动模型清洗上限，需要人工复核"
                        )
                    )
                    if fallback_enabled and can_publish_source:
                        document.audit_json = {
                            **(document.audit_json or {}),
                            "source_markdown_fallback": {
                                "applied": True,
                                "reason_code": "MODEL_INPUT_TOO_LARGE",
                                "model_output_ignored": True,
                            },
                        }
                        document.error_code = None
                        document.error_message = None
                        document.retryable = True
                    else:
                        document.retryable = is_content_strategy
                continue
            candidate_count += 1
            estimated_input += tokens
            fingerprint_digest.update(f"{document.id}:{document.content_sha256}\n".encode("utf-8"))
        if not candidate_count:
            if oversized_reason:
                _fail_catalog_auto_run(session, batch, oversized_reason)
            else:
                from .cleaning import _finish_batch, _refresh_file_state

                for file_row in batch.files:
                    _refresh_file_state(session, file_row.id, commit=False)
                _finish_batch(session, batch.id)
            session.commit()
            return None
        fingerprint_digest.update(f"prompt:{settings.cleaning_prompt_version}".encode("utf-8"))
        mode = choose_call_mode(
            batch.strategy_code,
            candidate_count,
            estimated_input,
            batch_candidate_threshold=settings.cleaning_batch_candidate_threshold,
            batch_token_threshold=settings.cleaning_batch_token_threshold,
            batch_enabled=settings.bailian_batch_enabled,
        )
        fingerprint = fingerprint_digest.hexdigest()
        (
            price_version,
            price_effective_date,
            price_valid_until,
            input_price_per_million,
            output_price_per_million,
            price_discount,
        ) = _price_snapshot(mode)
        input_cost = estimated_input / 1_000_000 * input_price_per_million * price_discount
        estimated_output = max(500, candidate_count * 500)
        output_cost = estimated_output / 1_000_000 * output_price_per_million * price_discount
        estimated_cost_high = input_cost + output_cost
        daily_budget = Decimal(str(settings.cleaning_daily_budget_yuan))
        daily_reserved = _daily_model_reserved_cost(session)
        estimated_cost = Decimal(str(estimated_cost_high))
        if daily_reserved + estimated_cost > daily_budget:
            fallback_applied, fallback_pending_ids, fallback_shard_ids = (
                _fallback_failed_model_documents(
                    session,
                    batch_id,
                    reason_code="MODEL_DAILY_BUDGET_EXCEEDED",
                    reason_message="本批次预估费用超过当日预算，未发起模型调用，未发布未经清洗的内容",
                )
            )
            if not fallback_applied and batch.strategy_code == "course_route_catalog":
                _fail_catalog_auto_run(
                    session,
                    batch,
                    "模型当日预算不足",
                )
            record_event(
                level="WARNING",
                category="task",
                component="model_cleaning_worker",
                event_code="MODEL_DAILY_BUDGET_EXCEEDED",
                status="failed",
                message="模型清洗批次超过当日预算，未发起模型调用",
                resource_type="cleaning_batch",
                resource_id=batch_id,
                details={
                    "daily_budget_yuan": str(daily_budget),
                    "daily_reserved_yuan": str(daily_reserved),
                    "estimated_cost_high_yuan": str(estimated_cost),
                    "fallback_pending_count": len(fallback_pending_ids),
                    "fallback_shard_count": len(fallback_shard_ids),
                },
                session=session,
            )
            session.commit()
            _queue_publication_outputs(fallback_pending_ids, fallback_shard_ids)
            return None
        task = ModelCleaningTask(
            batch_id=batch_id,
            mode=mode,
            model=settings.cleaning_model,
            prompt_version=settings.cleaning_prompt_version,
            status="awaiting_approval" if mode == "batch" else "queued",
            candidate_fingerprint=fingerprint,
            candidate_count=candidate_count,
            estimated_input_tokens=estimated_input,
            estimated_output_tokens=estimated_output,
            estimated_cost_low=f"{input_cost:.6f}",
            estimated_cost_high=f"{estimated_cost_high:.6f}",
            price_version=price_version,
            price_effective_date=price_effective_date,
            price_valid_until=price_valid_until,
        )
        session.add(task)
        auto_submit_batch = False
        if auto_catalog:
            reason = oversized_reason or _catalog_auto_block_reason(
                estimated_cost_high=estimated_cost_high,
                price_version=price_version,
                effective_date=price_effective_date,
                valid_until=price_valid_until,
                input_price=input_price_per_million,
                output_price=output_price_per_million,
            )
            if reason:
                task.status = "failed"
                task.last_error = f"课程目录自动发布已阻断：{reason}"
                _fail_catalog_auto_run(session, batch, reason)
                record_event(
                    level="WARNING",
                    category="task",
                    component="model_cleaning_worker",
                    event_code="CATALOG_AUTO_PUBLISH_BLOCKED",
                    status="failed",
                    message="课程目录自动发布已阻断",
                    resource_type="cleaning_batch",
                    resource_id=batch.id,
                    details={"reason": reason, "candidate_count": candidate_count},
                    session=session,
                )
            elif mode == "batch":
                task.status = "approved"
                task.approval_fingerprint = fingerprint
                task.approved_at = utcnow()
                auto_submit_batch = True
                record_event(
                    level="INFO",
                    category="task",
                    component="model_cleaning_worker",
                    event_code="CATALOG_MODEL_AUTO_APPROVED",
                    status="succeeded",
                    message="课程目录模型任务已按内部费用门禁自动批准",
                    resource_type="cleaning_batch",
                    resource_id=batch.id,
                    details={
                        "candidate_count": candidate_count,
                        "estimated_cost_high": round(estimated_cost_high, 6),
                        "mode": mode,
                    },
                    session=session,
                )
        batch.status = (
            "model_batch_uploading"
            if auto_submit_batch
            else (
                "completed"
                if auto_catalog and task.status == "failed"
                else ("awaiting_model_approval" if mode == "batch" else "model_validating")
            )
        )
        if task.status != "failed":
            for document in _iter_documents_for_batch(session, batch_id):
                document.stage = "model_queued"
            submit_realtime = mode == "realtime"
        session.commit()
        task_id = task.id
    if submit_realtime:
        process_realtime_model_task.apply_async(args=[task_id], queue="ai_model_realtime")
    elif auto_submit_batch:
        try:
            submit_batch_model_task.apply_async(args=[task_id], queue="ai_model_batch")
        except Exception:
            logger.exception("course catalogue auto model queue failed")
            with SessionLocal() as session:
                task = session.get(ModelCleaningTask, task_id)
                if task is not None:
                    batch = session.get(CleaningBatch, task.batch_id)
                    task.status = "failed"
                    task.last_error = "课程目录自动模型任务入队失败"
                    if batch is not None:
                        _fail_catalog_auto_run(session, batch, "模型任务入队失败")
                    session.commit()
    return task_id


def _mark_privacy_review(document: CleaningDocument, message: str) -> None:
    from ...cleaning import content_review_bypass_enabled, preserve_review_reason

    strategy_code = str((document.metadata_json or {}).get("cleaning_strategy") or "")
    if (
        content_review_bypass_enabled(
            strategy_code,
            document.metadata_json or {},
        )
        and document.cleaned_markdown.strip()
    ):
        document.audit_json = preserve_review_reason(
            document.audit_json,
            "PRIVACY_REVIEW_REQUIRED",
            message,
        )
        document.status = "pending"
        document.stage = "pending"
        document.error_code = None
        document.error_message = None
        document.retryable = True
        return
    document.status = "review_required"
    document.stage = "review"
    document.error_code = "PRIVACY_REVIEW_REQUIRED"
    document.error_message = message
    document.retryable = False


def _review_bypass_enabled(document: CleaningDocument, strategy_code: str) -> bool:
    from ...cleaning import content_review_bypass_enabled

    return content_review_bypass_enabled(
        strategy_code,
        document.metadata_json or {},
    )


def _source_block_review_fallback(
    request: PromptRequest,
    title: str,
    kept_entries: Iterable[Any],
) -> str:
    """Render only source blocks explicitly retained by a review response."""

    wanted: set[str] = set()
    ordinals: set[int] = set()
    for entry in kept_entries:
        raw = str(getattr(entry, "block_id", entry) or "").strip()
        if not raw:
            continue
        if raw in request.blocks:
            wanted.add(raw)
            continue
        if raw[:1].lower() == "b" and raw[1:].isdigit():
            ordinals.add(int(raw[1:]))
    values = [
        str(text).strip()
        for block_id, text in request.blocks.items()
        if block_id in wanted
        or (
            block_id[:1].lower() == "b" and block_id[1:].isdigit() and int(block_id[1:]) in ordinals
        )
    ]
    values = [value for value in values if value]
    if not values:
        return ""
    return sanitize_for_knowledge(f"# {title}\n\n" + "\n\n".join(values))


def _count_model_result(counts: dict[str, int], document: CleaningDocument) -> None:
    if document.status == "excluded":
        key = "excluded"
    elif document.status == "review_required":
        key = "review"
    elif document.status == "failed":
        key = "failed"
    else:
        key = "succeeded"
    counts[key] = counts.get(key, 0) + 1


def _render_post_knowledge_unit(
    unit: Any,
    *,
    source_blocks: dict[str, str],
) -> str:
    """Render an evidence-bound model unit without adding unsupported facts."""

    evidence = "\n\n".join(
        source_blocks[block_id] for block_id in unit.source_block_ids if block_id in source_blocks
    ).strip()
    sections: list[str] = []
    for heading, value in (
        ("问题", unit.problem),
        ("结论", unit.conclusion),
        ("推理依据", unit.reasoning),
    ):
        if str(value or "").strip():
            sections.append(f"## {heading}\n\n{str(value).strip()}")
    for heading, values in (
        ("适用条件", unit.applicable_conditions),
        ("行动建议", unit.actions),
        ("风险与边界", unit.risks_or_limits),
    ):
        cleaned = [str(value).strip() for value in values if str(value).strip()]
        if cleaned:
            sections.append(f"## {heading}\n\n" + "\n".join(f"- {value}" for value in cleaned))
    sections.append("## 来源证据\n\n" + evidence)
    return sanitize_for_knowledge(
        f"# {unit.title.strip()}\n\n"
        + (f"主题：{unit.topic.strip()}\n\n" if unit.topic.strip() else "")
        + "\n\n".join(sections)
    )


def _render_post_markdown(*, body: str, title: str, topic: str) -> str:
    chunks = prepare_chunks(
        body,
        title=title,
        content_type="article",
        topics=(topic,) if topic else (),
        overlap=0,
    )
    raw_children = [child for chunk in chunks for child in chunk.children if child.strip()]
    children = [_post_child_for_dify(child, title=title) for child in raw_children]
    if any(child is None for child in children):
        raise ValueError("DIFY_CHILD_TOO_SHORT: 帖子有效内容不足以满足知识库最小分段长度")
    children = [child for child in children if child is not None]
    context = chunks[0].content.partition("\n")[0] if chunks else f"【上下文】{title}｜article"
    one_parent = f"{context}\n\n" + "\n\n<<<DIFY_CHILD>>>\n\n".join(children) if children else body
    return sanitize_for_knowledge(one_parent)


def _model_review_request_context(
    request: PromptRequest,
    *,
    model_name: str = "",
    prompt_version: str = "",
    repair_hint: str = "",
) -> dict[str, Any]:
    return {
        "strategy_code": request.strategy_code,
        "item_id": request.item_id,
        "content_sha256": request.content_sha256,
        "title": request.title,
        "blocks": request.blocks,
        "model": model_name,
        "prompt_version": prompt_version,
        "repair_hint_sha256": hashlib.sha256(repair_hint.encode("utf-8")).hexdigest()
        if repair_hint
        else "",
    }


def _store_model_review_request_context(
    document: CleaningDocument,
    request: PromptRequest,
    *,
    model_name: str = "",
    prompt_version: str = "",
    repair_hint: str = "",
) -> None:
    audit = dict(document.audit_json or {})
    audit["_model_review_request"] = _model_review_request_context(
        request,
        model_name=model_name,
        prompt_version=prompt_version,
        repair_hint=repair_hint,
    )
    document.audit_json = audit


def _apply_model_payload(
    document: CleaningDocument,
    strategy_code: str,
    request: PromptRequest,
    payload: dict[str, Any],
    *,
    session=None,
    model_name: str | None = None,
    prompt_version: str | None = None,
    repair_hint: str | None = None,
) -> None:
    audit = dict(document.audit_json or {})
    # Keep the provider response in the internal audit trail so a later
    # contract failure can produce a complete review artifact.  It never goes
    # to Dify metadata or user-facing logs.
    audit["_model_review_payload"] = payload
    existing_request = audit.get("_model_review_request") or {}
    request_context = _model_review_request_context(
        request,
        model_name=model_name or "",
        prompt_version=prompt_version or "",
        repair_hint=repair_hint or "",
    )
    if repair_hint is None and isinstance(existing_request, dict):
        request_context["repair_hint_sha256"] = str(
            existing_request.get("repair_hint_sha256") or ""
        )
    audit["_model_review_request"] = request_context
    document.audit_json = audit
    available = set(request.blocks)
    if strategy_code in POST_STRATEGIES:
        result = validate_semantic_response(
            strategy_code,
            payload,
            available_block_ids=available,
            source_blocks=request.blocks,
            correction=bool(repair_hint and repair_hint.strip()),
        )
        audit["model_result"] = result.model_dump(mode="json")
        policy = (document.metadata_json or {}).get("_cleaning_review_policy") or {}
        validated_soft_review = (
            isinstance(policy, dict)
            and policy.get("length_is_advisory") is True
            and not policy.get("force_review")
            and result.disposition == "review"
            and result.reason_code == "ambiguous_evidence"
            and result.business_relevance != "none"
            and bool(result.keep_block_ids and result.knowledge_units)
        )
        if result.disposition == "exclude":
            document.status = "excluded"
            document.stage = "completed"
            document.error_code = result.reason_code
            document.error_message = "模型判定不适合商业顾问知识库"
        elif (
            result.disposition == "review"
            and not validated_soft_review
            and not _review_bypass_enabled(document, strategy_code)
        ):
            document.status = "failed"
            document.stage = "failed"
            document.error_code = "MODEL_REVIEW_SKIPPED"
            document.error_message = f"模型判定需要复核，已跳过（reason={result.reason_code}）"
            document.retryable = True
        else:
            if result.disposition == "review":
                from ...cleaning import preserve_review_reason

                audit = preserve_review_reason(
                    audit,
                    "MODEL_REVIEW_SKIPPED",
                    f"模型判定需要复核，按保留来源继续（reason={result.reason_code}）",
                )
            kept = [request.blocks[block_id] for block_id in result.keep_block_ids]
            body = "\n\n".join(kept)
            if not body.strip():
                document.status = "review_required"
                document.stage = "review"
                document.error_code = "CONTENT_EMPTY_AFTER_MODEL"
                document.error_message = "模型复核结果没有可继续的来源正文"
                document.audit_json = audit
                document.retryable = False
                return
            from ...cleaning import content_review_reason

            short_reason = content_review_reason(
                body,
                strategy_code,
                document.metadata_json or {},
            )
            if short_reason:
                document.status = "review_required"
                document.stage = "review"
                document.error_code, document.error_message = short_reason
                document.audit_json = audit
                return
            unit_specs: list[tuple[str, str, str, dict[str, Any]]] = []
            if result.knowledge_units:
                for unit in result.knowledge_units:
                    unit_body = _render_post_knowledge_unit(
                        unit,
                        source_blocks=request.blocks,
                    )
                    unit_specs.append(
                        (
                            unit.title.strip(),
                            unit_body,
                            unit.topic.strip() or result.topic,
                            unit.model_dump(mode="json"),
                        )
                    )
            else:
                unit_specs.append((document.title, body, result.topic, {}))

            rendered_units: list[tuple[str, str, str, dict[str, Any]]] = []
            for unit_title, unit_body, unit_topic, unit_payload in unit_specs:
                short_reason = content_review_reason(
                    unit_body,
                    strategy_code,
                    document.metadata_json or {},
                )
                if short_reason:
                    raise ValueError(short_reason[0])
                rendered_units.append(
                    (
                        unit_title,
                        _render_post_markdown(
                            body=unit_body,
                            title=unit_title,
                            topic=unit_topic,
                        ),
                        unit_topic,
                        unit_payload,
                    )
                )

            from .cleaning import _content_sha

            source_article_title = document.title

            def apply_rendered(
                target: CleaningDocument,
                unit_title: str,
                rendered: str,
                unit_topic: str,
                unit_payload: dict[str, Any],
            ) -> None:
                metadata = dict(target.metadata_json or {})
                metadata["source_title"] = source_article_title
                metadata["source_document_id"] = document.id
                if unit_title != source_article_title:
                    metadata["unit_title"] = unit_title
                if unit_payload.get("unit_id"):
                    metadata["knowledge_unit_id"] = unit_payload["unit_id"]
                if unit_topic:
                    metadata["topic"] = unit_topic
                target.title = unit_title[:300]
                target.cleaned_markdown = rendered
                target.metadata_json = metadata
                target.status = "shard_pending"
                target.stage = "shard_pending"
                target.error_code = None
                target.error_message = None
                target.retryable = True
                target.content_sha256 = _content_sha(
                    target.cleaned_markdown,
                    target.metadata_json,
                    target.chunking_json or {},
                )

            first_title, first_rendered, first_topic, first_payload = rendered_units[0]
            apply_rendered(
                document,
                first_title,
                first_rendered,
                first_topic,
                first_payload,
            )
            if session is not None and len(rendered_units) > 1:
                for unit_index, (unit_title, rendered, unit_topic, unit_payload) in enumerate(
                    rendered_units[1:], start=2
                ):
                    child_audit = {
                        **audit,
                        "model_result": {"knowledge_unit": unit_payload},
                        "source_article_document_id": document.id,
                    }
                    child = CleaningDocument(
                        file_id=document.file_id,
                        sequence=document.sequence * 1000 + unit_index,
                        title=unit_title[:300],
                        dify_document_name=document.dify_document_name,
                        document_key=f"{document.document_key}:unit:{unit_index}",
                        status="shard_pending",
                        stage="shard_pending",
                        content_sha256="",
                        metadata_json=dict(document.metadata_json or {}),
                        chunking_json=dict(document.chunking_json or {}),
                        audit_json=child_audit,
                        warnings_json=list(document.warnings_json or []),
                        cleaned_markdown=rendered,
                        retryable=True,
                    )
                    session.add(child)
                    session.flush()
                    apply_rendered(child, unit_title, rendered, unit_topic, unit_payload)
            elif len(rendered_units) > 1:
                raise ValueError("模型返回多个知识单元，但当前任务没有可写入会话")
            if validated_soft_review:
                audit["validated_post_review_accepted"] = True
            document.audit_json = audit
    elif strategy_code == "personal_business_consultation":
        if str(payload.get("schema_version") or "") == "consultation-rag-v1":
            # The sample cleaner's evidence-bound case contract is the current
            # production path.  Validate and render every case before mutating
            # the document so one bad case falls back atomically to the whole
            # de-identified meeting.
            source_text = "\n\n".join(request.blocks.values())
            sensitive_tokens = tuple(
                str(value)
                for value in audit.get("forbidden_public_names") or []
                if str(value).strip()
            )
            response: ConsultationRagResponse = validate_consultation_rag_response(
                payload,
                source_blocks=request.blocks,
                sensitive_tokens=sensitive_tokens,
            )
            audit["model_result"] = response.model_dump(mode="json")
            if len(response.cases) < 1:
                raise ValueError("咨询案例模型未返回可发布案例")
            rendered_cases: list[tuple[str, str, str, dict[str, Any]]] = []
            source_case_id = str((document.metadata_json or {}).get("case_id") or "")
            if not source_case_id.startswith("case_"):
                source_case_id = f"case_{document.content_sha256[:16]}"
            for case_index, case in enumerate(response.cases, start=1):
                case_id = f"{source_case_id}_c{case_index:02d}"
                rendered = sanitize_for_knowledge(render_consultation_rag_case(case_id, case))
                from knowledge_cleaner.pdf_convert import scan_residual_pii

                residual = scan_residual_pii(rendered)
                if residual or any(value in rendered for value in sensitive_tokens):
                    raise ValueError("咨询模型输出仍含潜在PII或受保护身份")
                topic = topic_for_problem_category(case.problem_category)
                rendered_cases.append(
                    (
                        case_id,
                        rendered,
                        topic,
                        {
                            "case_id": case_id,
                            "case_group_id": source_case_id,
                            "problem_category": case.problem_category,
                            "case_stage": case.case_stage,
                            "has_reference_advice": bool(case.reference_advice),
                        },
                    )
                )

            # A valid exact contract retry supersedes its old failure.
            # Keep that evidence as history, not an active review gate.
            previous = audit.get("review_original_error")
            if (
                int(audit.get("_realtime_retry_generation") or 0) > 0
                and isinstance(previous, dict)
                and previous.get("code") in {"MODEL_CONTRACT_INVALID", "MODEL_NO_RESPONSE"}
            ):
                audit["previous_consultation_model_review"] = dict(previous)
                audit.pop("review_original_error", None)
                audit.pop("source_markdown_fallback", None)
                audit.pop("source_markdown_fallback_blocked", None)

            def apply_case(
                target: CleaningDocument,
                case_id: str,
                rendered: str,
                topic: str,
                case_audit: dict[str, Any],
            ) -> None:
                metadata = dict(target.metadata_json or {})
                metadata["record_type"] = "consulting_case"
                metadata["case_id"] = case_id
                if topic:
                    metadata["topic"] = topic
                else:
                    metadata.pop("topic", None)
                target.title = f"匿名商业案例 {case_id[-5:]}"
                target.cleaned_markdown = rendered
                target.metadata_json = metadata
                target.audit_json = {
                    **audit,
                    "model_result": {
                        "schema_version": response.schema_version,
                        "case": case_audit,
                    },
                    "consultation_rag": {
                        "case_group_id": source_case_id,
                        "case_count": len(rendered_cases),
                        "source_chars": len(source_text),
                    },
                }
                target.status = "pending"
                target.stage = "pending"
                target.error_code = None
                target.error_message = None
                target.retryable = True
                from .cleaning import _content_sha

                target.content_sha256 = _content_sha(
                    target.cleaned_markdown,
                    target.metadata_json,
                    target.chunking_json or {},
                )

            first_case_id, first_rendered, first_topic, first_audit = rendered_cases[0]
            if len(rendered_cases) > 1:
                from ...cleaning import dify_document_name

                document.dify_document_name = dify_document_name(
                    getattr(document.file, "original_filename", document.dify_document_name),
                    document.content_sha256,
                    1,
                    split=True,
                )
            apply_case(document, first_case_id, first_rendered, first_topic, first_audit)
            if session is not None and len(rendered_cases) > 1:
                for case_index, (case_id, rendered, topic, case_audit) in enumerate(
                    rendered_cases[1:], start=2
                ):
                    from ...cleaning import dify_document_name

                    child_dify_name = dify_document_name(
                        getattr(document.file, "original_filename", document.dify_document_name),
                        document.content_sha256,
                        case_index,
                        split=True,
                    )
                    child = CleaningDocument(
                        file_id=document.file_id,
                        sequence=document.sequence * 1000 + case_index,
                        title=f"匿名商业案例 {case_id[-5:]}",
                        dify_document_name=child_dify_name,
                        document_key=f"{document.document_key}:case:{case_index}",
                        status="pending",
                        stage="pending",
                        content_sha256="",
                        metadata_json=dict(document.metadata_json or {}),
                        chunking_json=dict(document.chunking_json or {}),
                        audit_json=dict(audit),
                        warnings_json=list(document.warnings_json or []),
                        cleaned_markdown=rendered,
                        retryable=True,
                    )
                    session.add(child)
                    session.flush()
                    apply_case(child, case_id, rendered, topic, case_audit)
            elif len(rendered_cases) > 1:
                raise ValueError("模型返回多个咨询案例，但当前任务没有可写入会话")
            # A semantic review is a human gate, not a source fallback.  The
            # source fallback flag is consumed by the outer worker only for
            # technical/contract failures.
            document.audit_json = {
                **(document.audit_json or {}),
                "source_markdown_fallback_blocked": False,
            }
            return
        # v2 is opt-in by an explicit schema marker so historical model tasks
        # remain replayable under the existing sections contract.
        if str(payload.get("schema_version") or "") == "consulting_case_v2":
            from knowledge_cleaner.consultation_v2 import (
                CaseDisposition,
                render_case_markdown,
                validate_case_payload,
            )

            case = validate_case_payload(payload, source_blocks=request.blocks)
            audit["model_result"] = case.model_dump(mode="json")
            if case.disposition == CaseDisposition.EXCLUDE:
                document.status = "excluded"
                document.stage = "completed"
                document.error_code = "CONSULTATION_EXCLUDED"
                document.error_message = "模型判定案例不适合进入商业顾问知识库"
                document.audit_json = audit
                return
            if case.disposition == CaseDisposition.REVIEW and not _review_bypass_enabled(
                document,
                strategy_code,
            ):
                document.status = "failed"
                document.stage = "failed"
                document.error_code = "MODEL_REVIEW_SKIPPED"
                document.error_message = "咨询模型判定证据或背景不足，已跳过"
                document.retryable = True
                document.audit_json = audit
                return
            if case.disposition == CaseDisposition.REVIEW:
                from ...cleaning import preserve_review_reason

                audit = preserve_review_reason(
                    audit,
                    "MODEL_REVIEW_SKIPPED",
                    "咨询模型判定证据或背景不足，按保留来源块继续",
                )
                rendered = _source_block_review_fallback(
                    request,
                    document.title,
                    case.source_coverage.kept,
                )
                if not rendered.strip():
                    document.status = "review_required"
                    document.stage = "review"
                    document.error_code = "CONTENT_EMPTY_AFTER_MODEL"
                    document.error_message = "咨询复核结果没有可继续的来源正文"
                    document.audit_json = audit
                    document.retryable = False
                    return
            else:
                rendered = render_case_markdown(case)
            from knowledge_cleaner.pdf_convert import scan_residual_pii

            residual = scan_residual_pii(rendered)
            forbidden_names = [
                str(value) for value in audit.get("forbidden_public_names") or [] if str(value)
            ]
            document.cleaned_markdown = sanitize_for_knowledge(rendered)
            if residual or any(value in rendered for value in forbidden_names):
                _mark_privacy_review(document, "咨询模型输出仍含潜在PII或受保护身份")
                return
            document.metadata_json = {
                **(document.metadata_json or {}),
                "record_type": "consulting_case_v2",
                "case_id": case.case_id,
                "case_group_id": case.case_group_id or "",
                "topic": "；".join(unit.topic for unit in case.decision_units),
                "evidence_level": case.overall_evidence_level.value,
                "background_sufficiency": case.background_sufficiency.value,
                "time_sensitive": case.time_sensitive,
                "review_status": "awaiting_model",
            }
            document.status = "pending"
            document.stage = "pending"
            document.error_code = None
            document.error_message = None
            document.audit_json = audit
            return
        result = validate_consultation_response(
            payload,
            available_block_ids=available,
            source_blocks=request.blocks,
        )
        parts = [f"## {section.heading}\n\n{section.text}" for section in result.sections]
        document.cleaned_markdown = sanitize_for_knowledge(
            f"# {document.title}\n\n" + "\n\n".join(parts)
        )
        from knowledge_cleaner.pdf_convert import scan_residual_pii

        residual = scan_residual_pii(document.cleaned_markdown)
        forbidden_names = [
            str(value) for value in audit.get("forbidden_public_names") or [] if str(value)
        ]
        if residual or any(value in document.cleaned_markdown for value in forbidden_names):
            _mark_privacy_review(document, "咨询模型输出仍含潜在PII或受保护身份")
            return
        document.status = "pending"
        document.stage = "pending"
        audit["model_result"] = result.model_dump(mode="json")
    elif strategy_code == "course_route_catalog":
        result = CourseEnrichmentResponse.model_validate(payload)
        audit["ai_candidate"] = result.model_dump(mode="json")
        audit["model_result"] = result.model_dump(mode="json")
        draft = dict(audit.get("catalog_draft") or {})
        kind = str(audit.get("catalog_kind") or "")
        direction = result.direction_candidate.strip() or str(draft.get("direction") or "").strip()
        if not direction and kind == "route":
            direction = "课程学习路线"
        if not direction:
            raise ValueError("课程目录模型未返回方向候选")
        if kind == "course":
            description = result.description.strip()
            if not description:
                # The description is semantic, but a sparse catalogue row can
                # legitimately leave the model with no safe paraphrase.  A
                # deterministic source-field summary is still factual and
                # keeps the course publishable without asking the model to
                # invent content or choose identity fields.
                source_facts = [
                    str(value).strip()
                    for value in (request.blocks or {}).values()
                    if str(value).strip()
                ]
                description = "；".join(source_facts)
            if not description:
                raise ValueError("课程目录模型未返回课程描述")
            draft.update(
                {
                    "direction": direction,
                    "description": description,
                    "audience": result.audience.strip(),
                    "highlights": list(result.highlights),
                    "learning_outcomes": list(result.learning_outcomes),
                    "enabled": True,
                    "review_status": "approved",
                }
            )
            record = CourseRecord.model_validate(draft)
            document.cleaned_markdown = sanitize_for_knowledge(_course_text(record))
            document.metadata_json = {
                **(document.metadata_json or {}),
                "document_type": "course",
                "course_id": record.course_id,
                "direction": record.direction,
                "stage": record.stage,
                "source_platform": record.source_platform,
                "series_name": record.series_name or "",
                "status": "active",
                "review_status": "approved",
            }
        elif kind == "route":
            route_target = result.route_target.strip() or str(draft.get("target") or "").strip()
            # The workbook's route rows are authoritative for the complete
            # stage/course structure but may not contain a separate marketing
            # target.  Keep those routes publishable without inventing a
            # promise: use the route name as a neutral deterministic target
            # when neither the source nor the model supplied one.
            if not route_target:
                route_target = str(draft.get("name") or document.title).strip()
            draft.update(
                {
                    "direction": direction,
                    "target": route_target,
                    "enabled": True,
                    "review_status": "approved",
                }
            )
            record = RouteRecord.model_validate(draft)
            document.cleaned_markdown = sanitize_for_knowledge(_route_text(record))
            document.metadata_json = {
                **(document.metadata_json or {}),
                "document_type": "learning_route",
                "route_id": record.route_id,
                "direction": record.direction,
                "status": "active",
                "review_status": "approved",
            }
        else:
            raise ValueError("课程目录记录类型无效")
        audit["catalog_draft"] = draft
        catalog_record = record.model_dump(mode="json")
        if kind == "course":
            for key in (
                "collection_id",
                "collection_name",
                "collection_order",
                "collection_entry",
                "collection_declared_lessons",
                "collection_total_minutes",
                "collection_raw_title",
                "collection_entry_course_id",
                "collection_warnings",
            ):
                if key in draft:
                    catalog_record[key] = draft[key]
        audit["catalog_record"] = catalog_record
        audit["automatic_review"] = {
            "approved": True,
            "source": "course_catalog_auto_publish",
        }
        document.status = "pending"
        document.stage = "pending"
        document.error_code = None
        document.error_message = None
        document.retryable = True
    else:
        raise ValueError("未知模型清洗策略")
    document.audit_json = audit


def _finalize_model_document(
    document: CleaningDocument,
    *,
    strategy_code: str = "",
) -> None:
    """Reapply the knowledge-body invariant to every model output."""

    if not document.cleaned_markdown.strip():
        if strategy_code in CONTENT_MODEL_STRATEGIES:
            document.status = "review_required"
            document.stage = "review"
            document.error_code = "CONTENT_EMPTY_AFTER_MODEL"
            document.error_message = "模型清洗后没有可复核正文"
            document.retryable = False
        return
    from ...cleaning import content_review_reason, finalize_knowledge_markdown
    from .cleaning import _content_sha

    audit = dict(document.audit_json or {})
    model_payload = audit.pop("_model_review_payload", None)
    if model_payload is not None:
        document.__dict__["_model_review_payload_for_artifact"] = model_payload
    model_request = audit.pop("_model_review_request", None)
    if model_request is not None:
        document.__dict__["_model_review_request_for_artifact"] = model_request
    document.cleaned_markdown = finalize_knowledge_markdown(
        document.cleaned_markdown,
        audit=audit,
    )
    if strategy_code not in POST_STRATEGIES:
        from ...cleaning import validate_chunking_boundaries
        from .cleaning import _chunking_from_json

        validate_chunking_boundaries(
            document.cleaned_markdown,
            _chunking_from_json(document.chunking_json),
        )
    document.audit_json = audit
    document.content_sha256 = _content_sha(
        document.cleaned_markdown,
        document.metadata_json or {},
        document.chunking_json or {},
    )
    if document.status not in {"failed", "excluded", "review_required"}:
        review_reason = content_review_reason(
            document.cleaned_markdown,
            strategy_code,
            document.metadata_json or {},
        )
        if review_reason:
            document.status = "review_required"
            document.stage = "review"
            document.error_code, document.error_message = review_reason
            document.retryable = False


def _post_child_for_dify(text: str, *, title: str) -> str | None:
    """Meet Dify's custom-segment minimum without fabricating business facts."""

    value = text.strip()
    if len(value) < _DIFY_MIN_SOURCE_SEGMENT_CHARS:
        return None
    if len(value) >= _DIFY_MIN_CUSTOM_SEGMENT_CHARS:
        return value
    contextualized = (
        f"【商业顾问知识库条目】\n【主题】{title.strip()}\n"
        f"【用途】用于商业顾问问答检索\n【来源内容】{value}\n"
        "【检索边界】以下仅保留来源中的商业相关表述，用于定位和回答；"
        "未补充事实、案例、数字、承诺或结论。回答时应结合原文，不将本条扩展为新的观点。"
    )
    if len(contextualized) < _DIFY_MIN_CUSTOM_SEGMENT_CHARS:
        return None
    return contextualized


def _mark_contract_failure(
    document: CleaningDocument,
    exc: Exception,
    *,
    final: bool,
    auto_fail: bool = False,
    review_on_final: bool = False,
) -> None:
    if isinstance(exc, (ModelDispatchBlocked, LegacyReconciliationRequired)):
        document.status = "failed"
        document.stage = "failed"
        document.error_code = (
            exc.code
            if isinstance(exc, ModelDispatchBlocked)
            else "MODEL_RETRY_RECONCILIATION_REQUIRED"
        )
        document.error_message = (
            "清洗预算不足，未发送本次模型请求"
            if document.error_code == "MODEL_BUDGET_EXCEEDED"
            else "存在未确认的模型操作，已停止发送，请先核对操作记录"
        )
        document.retryable = False
        return
    if isinstance(exc, ModelPriceWindowError):
        document.status = "failed"
        document.stage = "failed"
        document.error_code = "MODEL_PRICE_WINDOW_INVALID"
        document.error_message = (
            "清洗服务价格配置缺失、无效或过期，本次请求未发送。更新配置后需重新清洗"
        )
        document.retryable = False
        return
    error_code = (
        "MODEL_NO_RESPONSE" if isinstance(exc, ModelNoResponseError) else "MODEL_CONTRACT_INVALID"
    )
    if final and auto_fail:
        document.status = "failed"
        document.stage = "failed"
        document.error_code = "CATALOG_AUTO_PUBLISH_BLOCKED"
        document.retryable = False
    elif final and review_on_final:
        document.status = "review_required"
        document.stage = "review"
        document.error_code = error_code
        document.retryable = False
    elif final:
        document.status = "failed"
        document.stage = "failed"
        document.error_code = error_code
        document.retryable = True
    else:
        document.status = "awaiting_model"
        document.stage = "model_retry"
        document.error_code = error_code
        document.retryable = False
    if isinstance(exc, ConsultationAnswerCheckError):
        code = getattr(exc, "diagnostic_code", "answer_contract_failed")
        document.error_message = f"咨询回答核验未通过（脱敏）：{code}"
        document.audit_json = {
            **(document.audit_json or {}),
            "consultation_answer_gate": {"outcome": "review", "reason": code},
        }
    else:
        document.error_message = _model_contract_error_message(exc)


def _plan_post_publication_unlocked(session, batch_id: str) -> list[str]:
    shard_ids: list[str] = []
    batch = session.get(CleaningBatch, batch_id)
    if batch is None:
        raise ValueError("模型分片规划缺少清洗批次")
    from ...cleaning import is_disabled_course_scope

    if is_disabled_course_scope(
        strategy_code=batch.strategy_code,
        knowledge_base_code=batch.knowledge_base_code,
    ):
        return []
    files = list(
        session.scalars(
            # Reconcile and model completion can both attempt to plan the
            # same file.  Serialize per-file planning so shard indexes and
            # the unique content constraint are evaluated against a stable
            # snapshot instead of racing each other.
            select(CleaningFile)
            .where(CleaningFile.batch_id == batch_id, CleaningFile.dedupe_released_at.is_(None))
            .with_for_update()
        )
    )
    for file_row in files:
        existing = list(
            session.scalars(
                select(DifyPublicationShard).where(DifyPublicationShard.file_id == file_row.id)
            )
        )
        documents = list(
            session.scalars(
                select(CleaningDocument)
                .where(
                    CleaningDocument.file_id == file_row.id,
                    CleaningDocument.status == "shard_pending",
                    CleaningDocument.shard_id.is_(None),
                )
                .order_by(CleaningDocument.sequence)
            )
        )
        # Reconcile may run while a realtime/model task is still creating
        # post knowledge-unit children.  Existing shards therefore do not
        # mean the file is fully planned: append shards for newly-created
        # unassigned documents and only requeue retryable shards.  Succeeded
        # shards must not be submitted a second time.
        if not documents:
            shard_ids.extend(item.id for item in existing if item.status == "shard_pending")
            continue
        shard_ids.extend(item.id for item in existing if item.status == "shard_pending")
        if documents:
            from ...cleaning import finalize_knowledge_markdown

            for document in documents:
                audit = dict(document.audit_json or {})
                document.cleaned_markdown = finalize_knowledge_markdown(
                    document.cleaned_markdown,
                    audit=audit,
                )
                document.audit_json = audit
        plans = plan_post_shards(
            [
                ShardItem(
                    item_id=document.id,
                    title=document.title,
                    markdown=document.cleaned_markdown,
                )
                for document in documents
            ],
            max_items=settings.dify_shard_max_items,
            max_bytes=settings.dify_shard_max_bytes,
        )
        by_id = {document.id: document for document in documents}
        next_shard_index = max(
            (int(item.shard_index) for item in existing),
            default=0,
        )
        seen_content_sha256 = {
            _existing_shard_publication_digest(item)
            for item in existing
            if item.content_sha256
            and item.remote_deleted_at is None
            and item.status in {"succeeded", "shard_pending", "shard_indexing"}
        }
        global_shards = list(
            session.scalars(
                select(DifyPublicationShard)
                .join(CleaningFile, DifyPublicationShard.file_id == CleaningFile.id)
                .join(CleaningBatch, CleaningFile.batch_id == CleaningBatch.id)
                .where(
                    CleaningBatch.knowledge_base_code == batch.knowledge_base_code,
                    CleaningBatch.strategy_code == batch.strategy_code,
                    CleaningBatch.spec_revision == batch.spec_revision,
                    CleaningFile.dedupe_released_at.is_(None),
                    DifyPublicationShard.remote_deleted_at.is_(None),
                    DifyPublicationShard.status.in_(
                        ("succeeded", "shard_pending", "shard_indexing")
                    ),
                    DifyPublicationShard.file_id != file_row.id,
                )
            )
        )
        seen_content_sha256.update(
            _normalized_publication_digest(item.markdown) for item in global_shards if item.markdown
        )
        for plan in plans:
            from ...cleaning import finalize_knowledge_markdown

            shard_markdown = finalize_knowledge_markdown(plan.markdown)
            digest = _normalized_publication_digest(shard_markdown)
            existing_same_content = next(
                (item for item in existing if _existing_shard_publication_digest(item) == digest),
                None,
            )
            if existing_same_content is not None and existing_same_content.status == "failed":
                # A failed shard is not evidence that the content reached
                # Dify.  Reuse it for the late document instead of inserting
                # a second row that violates the file/content unique key.
                existing_same_content.status = "shard_pending"
                existing_same_content.attempts = 0
                existing_same_content.last_error = ""
                existing_same_content.item_count = len(plan.items)
                existing_same_content.content_bytes = len(shard_markdown.encode("utf-8"))
                existing_same_content.markdown = shard_markdown
                if existing_same_content.id not in shard_ids:
                    shard_ids.append(existing_same_content.id)
                for parent_index, item in enumerate(plan.items, start=1):
                    document = by_id[item.item_id]
                    document.shard_id = existing_same_content.id
                    document.shard_parent_index = parent_index
                continue
            if digest in seen_content_sha256:
                # The source cleaner already treats exact cleaned-content
                # duplicates as an auditable no-op.  Apply the same rule at
                # post-shard level so a late model child cannot trip the
                # DifyPublicationShard(file_id, content_sha256) unique key
                # and strand the whole file in a rolled-back transaction.
                for item in plan.items:
                    document = by_id[item.item_id]
                    document.status = "excluded"
                    document.stage = "duplicate_noop"
                    document.error_code = "EXACT_CONTENT_DUPLICATE"
                    document.error_message = "相同清洗内容已存在，未重复发布"
                    document.retryable = False
                    document.audit_json = {
                        **(document.audit_json or {}),
                        "duplicate_of_content_sha256": digest,
                        "duplicate_scope": {
                            "knowledge_base_code": batch.knowledge_base_code,
                            "strategy_code": batch.strategy_code,
                            "spec_revision": batch.spec_revision,
                        },
                    }
                continue
            seen_content_sha256.add(digest)
            first_document = by_id[plan.items[0].item_id]
            from ...cleaning import STRATEGY_REGISTRY
            from .cleaning import _project_dify_metadata

            shard_metadata = dict(first_document.metadata_json or {})
            shard_metadata.update(
                {
                    "record_type": str(shard_metadata.get("record_type") or "article"),
                    "content_format": "markdown",
                    "cleaning_strategy": batch.strategy_code,
                    "cleaning_spec_revision": batch.spec_revision,
                    "source_title": str(shard_metadata.get("source_title") or first_document.title),
                }
            )
            shard_metadata = _project_dify_metadata(
                shard_metadata,
                strategy=STRATEGY_REGISTRY.get(batch.strategy_code),
            )
            shard_metadata["chunking"] = {
                "doc_form": "hierarchical_model",
                "process_mode": "hierarchical",
                "parent_mode": "paragraph",
                "parent_separator": "<<<DIFY_PARENT>>>",
                "parent_max_tokens": settings.dify_parent_max_tokens,
                "child_separator": "<<<DIFY_CHILD>>>",
                "child_max_tokens": 800,
                "parent_chunk_overlap": 0,
                "child_chunk_overlap": 0,
            }
            shard = DifyPublicationShard(
                file_id=file_row.id,
                shard_index=next_shard_index + plan.index,
                status="shard_pending",
                item_count=len(plan.items),
                content_bytes=len(shard_markdown.encode("utf-8")),
                content_sha256=digest,
                markdown=shard_markdown,
                metadata_json=shard_metadata,
            )
            session.add(shard)
            session.flush()
            for parent_index, item in enumerate(plan.items, start=1):
                document = by_id[item.item_id]
                document.shard_id = shard.id
                document.shard_parent_index = parent_index
            shard_ids.append(shard.id)
    return shard_ids


def _plan_post_publication(session, batch_id: str, *, before_commit=None) -> list[str]:
    """Plan post shards under one knowledge-base/contract publication lock."""

    from ...cleaning import _assert_reopen_capacity

    _assert_reopen_capacity(session, batch_id)
    batch = session.get(CleaningBatch, batch_id)
    if batch is None:
        raise ValueError("模型分片规划缺少清洗批次")
    with cache.lock(
        f"ai:content-publication:{batch.knowledge_base_code}:{batch.strategy_code}:{batch.spec_revision}",
        ttl=3600,
    ) as acquired:
        if not acquired:
            raise RuntimeError("同一清洗契约正在规划发布，请稍后重试")
        shard_ids = _plan_post_publication_unlocked(session, batch_id)
        if before_commit is not None:
            before_commit(shard_ids)
        session.commit()
        return shard_ids


def _fallback_failed_model_documents(
    session,
    batch_id: str,
    *,
    reason_code: str,
    reason_message: str,
) -> tuple[bool, list[str], list[str]]:
    """Restore a new-policy batch after a task-level model failure.

    Historical model tasks do not have the source-fallback policy snapshot.
    They must retain their original approval/retry semantics instead of being
    silently reinterpreted by a newer worker.
    """
    from ...cleaning import _assert_reopen_capacity, source_markdown_fallback_enabled
    from .cleaning import _finish_batch, _refresh_file_state

    # Establish admission/batch locks before touching any child document.
    _assert_reopen_capacity(session, batch_id)
    batch = session.get(CleaningBatch, batch_id)
    if batch is None or batch.strategy_code == "course_route_catalog":
        return False, [], []
    documents = list(_iter_documents_for_batch(session, batch_id))
    candidates = [
        document
        for document in documents
        if document.status in {"awaiting_model", "model_processing"}
    ]
    if not candidates:
        return False, [], []
    if not any(
        isinstance((document.metadata_json or {}).get("_cleaning_review_policy"), dict)
        for document in candidates
    ):
        return False, [], []
    touched_files: set[str] = set()
    for document in candidates:
        source_markdown = document.cleaned_markdown
        source_metadata = dict(document.metadata_json or {})
        source_chunking = dict(document.chunking_json or {})
        document.status = "failed"
        document.stage = "failed"
        document.error_code = reason_code
        document.error_message = reason_message
        document.retryable = reason_code not in MODEL_DISPATCH_ERRORS
        touched_files.add(str(document.file_id))
        if not document.retryable:
            # A budget or accounting block has no content decision to review.
            continue
        if source_markdown.strip() and source_markdown_fallback_enabled(
            batch.strategy_code, document.metadata_json or {}
        ):
            _apply_source_markdown_fallback(
                document,
                batch.strategy_code,
                source_markdown=source_markdown,
                source_metadata=source_metadata,
                source_chunking=source_chunking,
            )
        else:
            document.retryable = False
            document.error_code = "MODEL_FALLBACK_SOURCE_EMPTY"
            document.error_message = (
                "模型处理失败且当前策略未启用源 Markdown 降级"
                if source_markdown.strip()
                else "模型处理失败且没有可入库的清洗源 Markdown"
            )
    for file_id in touched_files:
        _refresh_file_state(session, file_id, commit=False)
    pending_ids: list[str] = []
    shard_ids: list[str] = []
    if batch.strategy_code in POST_STRATEGIES:
        shard_ids = _plan_post_publication(session, batch_id)
    else:
        first_document_by_file: dict[str, str] = {}
        for document in documents:
            if document.status == "pending":
                first_document_by_file.setdefault(str(document.file_id), str(document.id))
        pending_ids = list(first_document_by_file.values())
    _finish_batch(session, batch_id)
    return True, pending_ids, shard_ids


def _handle_terminal_batch_result_error(
    session,
    task: ModelCleaningTask,
    batch: CleaningBatch,
    exc: Exception,
) -> tuple[list[str], list[str]]:
    """Close a terminal Batch whose output cannot be parsed or reconciled."""

    from .cleaning import _finish_batch, _refresh_file_state

    pending_ids: list[str] = []
    shard_ids: list[str] = []
    fallback_applied, pending_ids, shard_ids = _fallback_failed_model_documents(
        session,
        batch.id,
        reason_code="MODEL_BATCH_RESULT_INVALID",
        reason_message="百炼 Batch 结果无法解析或未通过 custom_id 守恒校验",
    )
    if not fallback_applied:
        touched_files: set[str] = set()
        for document in _iter_documents_for_batch(session, batch.id):
            _mark_contract_failure(
                document,
                exc,
                final=True,
            )
            document.error_code = "MODEL_BATCH_RESULT_INVALID"
            touched_files.add(str(document.file_id))
        for file_id in touched_files:
            _refresh_file_state(session, file_id, commit=False)
        _finish_batch(session, batch.id)
    else:
        batch.status = "processing"

    documents = list(
        session.scalars(
            select(CleaningDocument).join(CleaningFile).where(CleaningFile.batch_id == batch.id)
        )
    )
    previous = {
        key: value
        for key, value in (task.result_counts or {}).items()
        if key != "provider_terminal_batches"
    }
    task.result_counts = {
        **previous,
        "candidate_count": task.candidate_count,
        "succeeded": int(previous.get("succeeded") or 0),
        "excluded": int(previous.get("excluded") or 0),
        "review": int(previous.get("review") or 0),
        "fallback": sum(
            1
            for document in documents
            if (document.audit_json or {}).get("source_markdown_fallback", {}).get("applied")
        ),
        "failed": sum(1 for document in documents if document.status == "failed"),
    }
    task.provider_batch_id = None
    task.provider_batch_ids = []
    task.provider_input_file_ids = []
    task.provider_output_file_ids = []
    task.provider_error_file_ids = []
    task.status = "failed"
    task.last_error = (
        "百炼Batch结果解析失败，已停止轮询：" + safe_exception_message(exc, limit=1800)
    )[:2000]
    return pending_ids, shard_ids


def _queue_publication_outputs(
    pending_document_ids: Iterable[str], shard_ids: Iterable[str]
) -> None:
    for document_id in pending_document_ids:
        from .cleaning import process_cleaning_document

        process_cleaning_document.apply_async(args=[document_id], queue="ai_publication")
    for shard_id in shard_ids:
        publish_dify_shard.apply_async(args=[shard_id], queue="ai_publication")


def _validate_shard_structure(structure: dict[str, Any], *, item_count: int) -> None:
    """Allow Dify to split an oversized source item without losing any item.

    Each source item is separated before publication.  Dify may legitimately
    split that item again at its configured parent-token limit, so the remote
    parent count is a lower-bound check, never an equality check.
    """

    parent_count = int(structure.get("parent_count") or 0)
    if parent_count < item_count:
        raise ValueError(f"Dify父块数量不足：{parent_count} < {item_count}")


def _finish_model_task(task_id: str, lease_handle: LeaseHandle | None = None) -> None:
    with SessionLocal() as session:
        lease = WorkerLease(lease_handle, SessionLocal) if lease_handle is not None else None
        if lease is not None:
            lease.bind(session)
        try:
            _finish_model_task_bound(session, task_id)
        finally:
            if lease is not None:
                lease.unbind(session)


def _finish_model_task_bound(session, task_id: str) -> None:
    from ...cleaning import _assert_reopen_capacity

    task_id_row = session.scalar(select(ModelCleaningTask).where(ModelCleaningTask.id == task_id))
    if task_id_row is None:
        return
    _assert_reopen_capacity(session, task_id_row.batch_id)
    task = session.scalar(
        select(ModelCleaningTask).where(ModelCleaningTask.id == task_id).with_for_update()
    )
    if task is None:
        return
    if task.status == "cancelled":
        return
    batch = session.get(CleaningBatch, task.batch_id)
    task.status = "completed"
    task.last_error = ""
    # Model completion changes document statuses directly.  Refresh every
    # source file before aggregating the batch so a normal strategy with a
    # review-required document cannot remain falsely in awaiting_model /
    # processing after the model task is terminal.
    from .cleaning import _finish_batch, _refresh_file_state

    file_ids = list(
        session.scalars(select(CleaningFile.id).where(CleaningFile.batch_id == task.batch_id))
    )
    for file_id in file_ids:
        _refresh_file_state(session, str(file_id), commit=False)
    if (
        batch
        and batch.strategy_code == "course_route_catalog"
        and settings.course_catalog_auto_publish
    ):
        catalog_documents = list(
            session.scalars(
                select(CleaningDocument).join(CleaningFile).where(CleaningFile.batch_id == batch.id)
            )
        )
        if any(item.status == "failed" for item in catalog_documents):
            # A catalogue source is atomic.  Successful candidates must
            # not be published when a sibling model result failed.
            for item in catalog_documents:
                if item.status not in {"failed", "excluded"}:
                    item.status = "failed"
                    item.stage = "failed"
                    item.error_code = "CATALOG_AUTO_PUBLISH_BLOCKED"
                    item.error_message = "同源课程目录存在模型失败条目，整文件未发布"
                    item.retryable = False
            # The first refresh ran before the atomic sibling failure was
            # applied, so refresh again to prevent a terminal failed
            # catalogue from being left at file-level ``processing``.
            for file_id in file_ids:
                _refresh_file_state(session, str(file_id), commit=False)
            _finish_batch(session, batch.id)
            session.commit()
            return
    if batch and batch.strategy_code in POST_STRATEGIES:
        # A batch can contain a publishable post file and an all-review
        # file.  Refresh every file before queuing shards so the latter
        # never remains falsely stuck in awaiting_model.
        def finish_post_batch(shard_ids: list[str]) -> None:
            if shard_ids:
                batch.status = "partially_completed"
            else:
                _finish_batch(session, batch.id)

        shard_ids = _plan_post_publication(session, batch.id, before_commit=finish_post_batch)
        for shard_id in shard_ids:
            publish_dify_shard.apply_async(args=[shard_id], queue="ai_publication")
    elif batch:
        pending_documents = list(
            session.execute(
                select(CleaningDocument.file_id, CleaningDocument.id)
                .join(CleaningFile)
                .where(
                    CleaningFile.batch_id == batch.id,
                    CleaningFile.dedupe_released_at.is_(None),
                    CleaningDocument.status == "pending",
                )
                .order_by(
                    CleaningFile.created_at,
                    CleaningDocument.sequence,
                )
            )
        )
        first_document_by_file: dict[str, str] = {}
        for file_id, document_id in pending_documents:
            first_document_by_file.setdefault(str(file_id), str(document_id))
        if first_document_by_file:
            publication_document_ids = list(first_document_by_file.values())
        else:
            publication_document_ids = []
        has_pending = bool(first_document_by_file)
        if has_pending:
            batch.status = "processing"
        else:
            remaining = session.scalar(
                select(CleaningDocument.id)
                .join(CleaningFile)
                .where(
                    CleaningFile.batch_id == batch.id,
                    CleaningDocument.status.in_(
                        (
                            "awaiting_model",
                            "model_processing",
                            "pending",
                            "processing",
                            "staged",
                        )
                    ),
                )
                .limit(1)
            )
            if remaining is None:
                from .cleaning import _finish_batch

                _finish_batch(session, batch.id)
        session.commit()
        if publication_document_ids:
            from .cleaning import process_cleaning_document

            for document_id in publication_document_ids:
                process_cleaning_document.apply_async(args=[document_id], queue="ai_publication")


def _terminalize_disabled_model_task(
    session, task: ModelCleaningTask, batch: CleaningBatch
) -> None:
    """Close retired course work without touching provider state."""

    task.status = "failed"
    task.last_error = "STRATEGY_DISABLED"
    task.lease_token = None
    task.lease_expires_at = None
    for file_row in session.scalars(select(CleaningFile).where(CleaningFile.batch_id == batch.id)):
        for document in session.scalars(
            select(CleaningDocument).where(CleaningDocument.file_id == file_row.id)
        ):
            if document.status not in {"succeeded", "completed", "excluded"}:
                document.status = "failed"
                document.stage = "failed"
                document.error_code = "STRATEGY_DISABLED"
                document.error_message = "课程与学习路线清洗入口已关闭"
                document.retryable = False
        from .cleaning import _refresh_file_state

        _refresh_file_state(session, file_row.id, commit=False)
    from .cleaning import _finish_batch

    _finish_batch(session, batch.id)


@celery_app.task(
    name="ai_management.process_realtime_model_task",
    bind=True,
    autoretry_for=(),
    acks_late=True,
)
def process_realtime_model_task(self, task_id: str) -> bool:
    client: BailianClient | None = None
    lease: WorkerLease | None = None
    lease_handle: LeaseHandle | None = None
    fallback_pending_ids: list[str] = []
    fallback_shard_ids: list[str] = []
    try:
        with SessionLocal() as session:
            task = session.get(ModelCleaningTask, task_id)
            if task is None or task.status not in {"queued", "running"}:
                return False
            batch = session.get(CleaningBatch, task.batch_id)
            if batch is None:
                return False
            from ...cleaning import is_disabled_course_scope

            if is_disabled_course_scope(
                strategy_code=batch.strategy_code,
                knowledge_base_code=batch.knowledge_base_code,
            ):
                _terminalize_disabled_model_task(session, task, batch)
                session.commit()
                return False
            client = _client()
            now = datetime.now(timezone.utc)
            token = uuid.uuid4().hex
            claimed = session.execute(
                update(ModelCleaningTask)
                .where(ModelCleaningTask.id == task_id)
                .where(ModelCleaningTask.status.in_(["queued", "running"]))
                .where(
                    (ModelCleaningTask.lease_expires_at.is_(None))
                    | (ModelCleaningTask.lease_expires_at < now)
                )
                .values(
                    status="running",
                    attempts=ModelCleaningTask.attempts + 1,
                    lease_token=token,
                    lease_expires_at=now + timedelta(minutes=30),
                )
            ).rowcount
            if claimed != 1:
                return False
            task = session.get(ModelCleaningTask, task_id)
            if task is None:
                return False
            session.commit()
            lease_handle = LeaseHandle(
                ModelCleaningTask,
                task_id,
                token,
                timedelta(minutes=30),
                frozenset({"running"}),
            )
            lease = WorkerLease(lease_handle, SessionLocal, heartbeat_interval=300.0)
            lease.start()
            lease.bind(session)
            counts = {"succeeded": 0, "excluded": 0, "review": 0, "failed": 0}
            usage = {"input_tokens": 0, "output_tokens": 0}
            from ...cleaning import lock_live_source

            for page in _iter_realtime_document_pages(session, batch.id):
                for document in page:
                    if not lock_live_source(session, document.file_id):
                        continue
                    document.status = "model_processing"
                    document.stage = "model_running"
                    source_markdown = document.cleaned_markdown
                    source_metadata = dict(document.metadata_json or {})
                    source_chunking = dict(document.chunking_json or {})
                    audit = dict(document.audit_json or {})
                    retry_generation = int(audit.get("_realtime_retry_generation") or 0)
                    audit.pop("consultation_answer_gate", None)
                    audit["model_attempts"] = 1
                    document.audit_json = audit
                    session.commit()
                    payload: dict[str, Any] | None = None
                    repaired = False
                    try:
                        request = _request(document, batch.strategy_code)
                        _store_model_review_request_context(
                            document,
                            request,
                            model_name=task.model,
                            prompt_version=task.prompt_version,
                        )
                        session.commit()
                        payload, item_usage = _realtime_chat(
                            client,
                            request,
                            model=task.model,
                            session=session,
                            model_task=task,
                            generation=retry_generation,
                            ordinal=document.sequence,
                        )
                        coverage_warnings: list[str] = []
                        checked_payload = _check_live_consultation_answers(
                            request,
                            payload,
                            client=client,
                            task=task,
                            session=session,
                            ordinal=document.sequence,
                            generation=retry_generation,
                            item_usage=item_usage,
                            coverage_warnings=coverage_warnings,
                        )
                        _record_consultation_coverage_warnings(document, coverage_warnings)
                        _apply_model_payload(
                            document,
                            batch.strategy_code,
                            request,
                            checked_payload,
                            session=session,
                            model_name=task.model,
                            prompt_version=task.prompt_version,
                        )
                        _finalize_model_document(document, strategy_code=batch.strategy_code)
                        _apply_source_markdown_fallback(
                            document,
                            batch.strategy_code,
                            source_markdown=source_markdown,
                            source_metadata=source_metadata,
                            source_chunking=source_chunking,
                        )
                        usage["input_tokens"] += item_usage["input_tokens"]
                        usage["output_tokens"] += item_usage["output_tokens"]
                    except ModelNoResponseError:
                        audit = dict(document.audit_json or {})
                        audit["model_attempts"] = 2
                        document.audit_json = audit
                        try:
                            request = _request(document, batch.strategy_code)
                            _store_model_review_request_context(
                                document,
                                request,
                                model_name=task.model,
                                prompt_version=task.prompt_version,
                            )
                            session.commit()
                            payload, item_usage = _realtime_chat(
                                client,
                                request,
                                model=task.model,
                                session=session,
                                model_task=task,
                                generation=retry_generation,
                                ordinal=document.sequence,
                            )
                            coverage_warnings = []
                            checked_payload = _check_live_consultation_answers(
                                request,
                                payload,
                                client=client,
                                task=task,
                                session=session,
                                ordinal=document.sequence,
                                generation=retry_generation,
                                item_usage=item_usage,
                                coverage_warnings=coverage_warnings,
                            )
                            _record_consultation_coverage_warnings(document, coverage_warnings)
                            _apply_model_payload(
                                document,
                                batch.strategy_code,
                                request,
                                checked_payload,
                                session=session,
                                model_name=task.model,
                                prompt_version=task.prompt_version,
                            )
                            _finalize_model_document(document, strategy_code=batch.strategy_code)
                            _apply_source_markdown_fallback(
                                document,
                                batch.strategy_code,
                                source_markdown=source_markdown,
                                source_metadata=source_metadata,
                                source_chunking=source_chunking,
                            )
                            usage["input_tokens"] += item_usage["input_tokens"]
                            usage["output_tokens"] += item_usage["output_tokens"]
                        except Exception as retry_exc:
                            _mark_contract_failure(
                                document,
                                retry_exc,
                                final=True,
                                auto_fail=(
                                    batch.strategy_code == "course_route_catalog"
                                    and settings.course_catalog_auto_publish
                                ),
                                review_on_final=(
                                    batch.strategy_code == "course_route_catalog"
                                    and not settings.course_catalog_auto_publish
                                ),
                            )
                            _apply_source_markdown_fallback(
                                document,
                                batch.strategy_code,
                                source_markdown=source_markdown,
                                source_metadata=source_metadata,
                                source_chunking=source_chunking,
                            )
                    except LeaseLost:
                        raise
                    except Exception as original_exc:
                        contract_exc = original_exc
                        repaired = False
                        repair_hint = ""
                        if isinstance(payload, dict) and not isinstance(
                            contract_exc,
                            (
                                ConsultationAnswerCheckError,
                                ModelDispatchBlocked,
                                LegacyReconciliationRequired,
                                ModelPriceWindowError,
                            ),
                        ):
                            if (
                                batch.strategy_code == "personal_business_consultation"
                                and str(payload.get("schema_version") or "")
                                == "consultation-rag-v1"
                            ):
                                repair_hint = (
                                    "只修复 consultation-rag-v1 的 JSON/证据契约；"
                                    "每个案例的 evidence_refs 必须至少包含 kind=problem 的原文编号"
                                    "（有 relevant_background 时还须包含 kind=background 编号），"
                                    "retrieval_queries 必须为 3~6 条简体中文问法；"
                                    "建议是纪要中对具体问题的原文回答，可无行动；查缺漏和错归，不能替会议作答。"
                                    "不要改变事实、不要新增案例或人物。\n"
                                    + _model_contract_retry_hint(contract_exc)
                                )
                            elif batch.strategy_code in POST_STRATEGIES:
                                policy = source_metadata.get("_cleaning_review_policy") or {}
                                if (
                                    isinstance(policy, dict)
                                    and policy.get("post_contract_retry_enabled") is True
                                ):
                                    repair_hint = _post_evidence_retry_hint(
                                        contract_exc, batch.strategy_code
                                    )
                        if repair_hint:
                            # One budgeted correction; do not send the rejected result.
                            try:
                                audit = dict(document.audit_json or {})
                                audit["model_attempts"] = 2
                                audit["model_repair_attempted"] = True
                                document.audit_json = audit
                                request = _request(document, batch.strategy_code)
                                _store_model_review_request_context(
                                    document,
                                    request,
                                    model_name=task.model,
                                    prompt_version=task.prompt_version,
                                    repair_hint=repair_hint,
                                )
                                session.commit()
                                payload, item_usage = _realtime_chat(
                                    client,
                                    request,
                                    model=task.model,
                                    repair_hint=repair_hint,
                                    session=session,
                                    model_task=task,
                                    generation=retry_generation + 1,
                                    ordinal=document.sequence,
                                )
                                coverage_warnings = []
                                checked_payload = _check_live_consultation_answers(
                                    request,
                                    payload,
                                    client=client,
                                    task=task,
                                    session=session,
                                    ordinal=document.sequence,
                                    generation=retry_generation + 1,
                                    item_usage=item_usage,
                                    coverage_warnings=coverage_warnings,
                                )
                                _record_consultation_coverage_warnings(document, coverage_warnings)
                                _apply_model_payload(
                                    document,
                                    batch.strategy_code,
                                    request,
                                    checked_payload,
                                    session=session,
                                    model_name=task.model,
                                    prompt_version=task.prompt_version,
                                    repair_hint=repair_hint,
                                )
                                _finalize_model_document(
                                    document, strategy_code=batch.strategy_code
                                )
                                _apply_source_markdown_fallback(
                                    document,
                                    batch.strategy_code,
                                    source_markdown=source_markdown,
                                    source_metadata=source_metadata,
                                    source_chunking=source_chunking,
                                )
                                usage["input_tokens"] += item_usage["input_tokens"]
                                usage["output_tokens"] += item_usage["output_tokens"]
                                repaired = True
                            except LeaseLost:
                                raise
                            except Exception as repair_exc:
                                contract_exc = repair_exc
                        if not repaired:
                            _mark_contract_failure(
                                document,
                                contract_exc,
                                final=True,
                                auto_fail=(
                                    batch.strategy_code == "course_route_catalog"
                                    and settings.course_catalog_auto_publish
                                ),
                                review_on_final=(
                                    batch.strategy_code == "course_route_catalog"
                                    and not settings.course_catalog_auto_publish
                                ),
                            )
                            _apply_source_markdown_fallback(
                                document,
                                batch.strategy_code,
                                source_markdown=source_markdown,
                                source_metadata=source_metadata,
                                source_chunking=source_chunking,
                            )
                    _count_model_result(counts, document)
                    _apply_realtime_receipts(session, task, document, retry_generation)
                    session.commit()
            task.result_counts = counts
            task.actual_usage = usage
            session.commit()
        _finish_model_task(task_id, lease_handle)
        return True
    except LeaseLost:
        return False
    except Exception as exc:
        logger.exception("realtime model cleaning task failed")
        if lease is not None and lease.lost.is_set():
            return False
        with SessionLocal() as session:
            if lease is not None:
                lease.bind(session)
            task = session.get(ModelCleaningTask, task_id)
            if task is not None:
                task.status = "failed"
                task.last_error = safe_exception_message(exc, limit=2000)
                batch = session.get(CleaningBatch, task.batch_id)
                if (
                    batch is not None
                    and batch.strategy_code == "course_route_catalog"
                    and settings.course_catalog_auto_publish
                ):
                    _fail_catalog_auto_run(session, batch, "模型任务执行异常")
                elif batch is not None:
                    _, fallback_pending_ids, fallback_shard_ids = _fallback_failed_model_documents(
                        session,
                        batch.id,
                        reason_code="MODEL_TASK_FAILED",
                        reason_message="模型任务执行失败，已使用清洗源 Markdown 继续入库",
                    )
                    if fallback_pending_ids or fallback_shard_ids:
                        batch.status = "processing"
                record_event(
                    level="ERROR",
                    category="task",
                    component="model_cleaning_worker",
                    event_code="MODEL_TASK_FAILED",
                    status="failed",
                    message="模型清洗任务失败",
                    resource_type="model_cleaning_task",
                    resource_id=task_id,
                    details=exception_details(
                        exc,
                        phase="realtime_model_task",
                        task_id=task_id,
                        batch_id=task.batch_id,
                        strategy_code=(batch.strategy_code if batch else ""),
                    ),
                    session=session,
                )
                try:
                    session.commit()
                except LeaseLost:
                    session.rollback()
                    return False
        _queue_publication_outputs(fallback_pending_ids, fallback_shard_ids)
        return False
    finally:
        if lease is not None:
            lease.stop(release=True, release_session_factory=SessionLocal)
        if client:
            client.close()


def _write_batch_files(
    directory: Path,
    task: ModelCleaningTask,
    batch: CleaningBatch,
    documents: Iterable[CleaningDocument],
    *,
    repair_hints: dict[str, str] | None = None,
) -> list[Path]:
    paths: list[Path] = []
    handle = None
    request_count = 0
    current_bytes = 0
    try:
        for document in documents:
            request = _request(document, batch.strategy_code)
            repair_hint = (repair_hints or {}).get(document.id, "")
            _store_model_review_request_context(
                document,
                request,
                model_name=task.model,
                prompt_version=task.prompt_version,
                repair_hint=repair_hint,
            )
            line = batch_request_line(
                request,
                prompt_version=task.prompt_version,
                model=task.model,
                repair_hint=repair_hint,
            )
            if len(line) > 1_000_000:
                raise ValueError("单条Batch请求超过1MB")
            if handle is None or (
                request_count >= settings.cleaning_batch_max_requests
                or current_bytes + len(line) > settings.cleaning_batch_max_bytes
            ):
                if handle is not None:
                    handle.close()
                path = directory / f"batch-{len(paths) + 1:04d}.jsonl"
                paths.append(path)
                handle = path.open("wb")
                request_count = 0
                current_bytes = 0
            handle.write(line)
            request_count += 1
            current_bytes += len(line)
    finally:
        if handle is not None:
            handle.close()
    return paths


def _resume_plan_matches(session, task, descriptors) -> bool:
    """A retry may fill missing slots, never borrow an ID or resize a frozen shard."""
    counts = task.result_counts or {}
    previous = counts.get("batch_artifacts")
    inputs = list(task.provider_input_file_ids or [])
    batches = get_provider_batch_ids(task)
    if previous is None:
        return not inputs and not batches and not counts.get("batch_artifacts_complete")
    if (
        not isinstance(previous, dict)
        or counts.get("batch_artifacts_complete") is not True
        or type(counts.get("batch_artifact_count")) is not int
        or counts["batch_artifact_count"] != len(descriptors)
        or previous.keys() != descriptors.keys()
        or not len(batches) <= len(inputs) <= len(descriptors)
    ):
        return False
    for key, expected in descriptors.items():
        saved = previous[key]
        if not isinstance(saved, dict) or any(
            (field != "custom_ids_sha256" or field in saved) and saved.get(field) != value
            for field, value in expected.items()
        ):
            return False
    for kind, refs in (("bailian_file_upload", inputs), ("bailian_batch_create", batches)):
        for ordinal, remote in enumerate(refs):
            if not session.scalar(
                select(CleaningOperation.id).where(
                    CleaningOperation.owner_type == "model_task",
                    CleaningOperation.owner_id == task.id,
                    CleaningOperation.batch_id == task.batch_id,
                    CleaningOperation.provider == "bailian",
                    CleaningOperation.kind == kind,
                    CleaningOperation.ordinal == ordinal,
                    CleaningOperation.request_fingerprint
                    == descriptors[str(ordinal)]["fingerprint"],
                    CleaningOperation.state == "succeeded",
                    CleaningOperation.provider_resource_id == remote,
                )
            ):
                return False
    return True


def _recover_created_provider_batches(
    task_id: str,
    provider_batch_ids: list[str],
    provider_input_file_ids: list[str],
    reason: str,
    lease_handle: LeaseHandle | None = None,
) -> bool | str:
    """Persist remote IDs after a commit failure in the create window."""
    if not provider_batch_ids:
        return False
    with SessionLocal() as session:
        recovery_lease = WorkerLease(lease_handle, SessionLocal) if lease_handle else None
        if recovery_lease is not None:
            recovery_lease.bind(session)
            recovery_lease.fence(session)
        task = session.scalar(
            select(ModelCleaningTask).where(ModelCleaningTask.id == task_id).with_for_update()
        )
        if task is None:
            return False
        batch = session.get(CleaningBatch, task.batch_id)
        if task.status == "cancelled":
            # The remote create may have completed after the cancelling
            # request committed.  Persist the IDs without reviving the local
            # task; the submitter will cancel these exact IDs before return.
            task.provider_batch_ids = list(provider_batch_ids)
            task.provider_batch_id = provider_batch_ids[0]
            task.provider_input_file_ids = list(provider_input_file_ids)
            task.last_error = reason[:2000]
            session.commit()
            if recovery_lease is not None:
                recovery_lease.unbind(session)
            return "cancelled"
        task.provider_batch_ids = list(provider_batch_ids)
        task.provider_batch_id = provider_batch_ids[0]
        task.provider_input_file_ids = list(provider_input_file_ids)
        task.provider_output_file_ids = []
        task.provider_error_file_ids = []
        result_counts = dict(task.result_counts or {})
        result_counts.pop("provider_terminal_batches", None)
        task.result_counts = result_counts
        task.status = "batch_running"
        task.last_error = reason[:2000]
        if batch is not None:
            batch.status = "model_batch_running"
        for document in _iter_documents_for_batch(session, task.batch_id):
            document.status = "model_processing"
            document.stage = "model_batch_running"
        session.commit()
        if recovery_lease is not None:
            recovery_lease.unbind(session)
    return True


@celery_app.task(
    name="ai_management.submit_batch_model_task",
    bind=True,
    autoretry_for=(),
    acks_late=True,
)
def submit_batch_model_task(self, task_id: str) -> bool:
    client: BailianClient | None = None
    lease: WorkerLease | None = None
    lease_handle: LeaseHandle | None = None
    created_batch_ids: list[str] = []
    created_input_ids: list[str] = []
    fallback_pending_ids: list[str] = []
    fallback_shard_ids: list[str] = []
    try:
        with SessionLocal() as session:
            lease_handle = claim_owner(
                session,
                ModelCleaningTask,
                task_id,
                {"approved", "batch_uploading", "batch_running", "validating"},
                ttl=timedelta(minutes=30),
            )
            lease = WorkerLease(lease_handle, SessionLocal, heartbeat_interval=300.0)
            lease.start()
            lease.bind(session)
            task = session.scalar(
                select(ModelCleaningTask).where(ModelCleaningTask.id == task_id).with_for_update()
            )
            if task is None or task.status not in {"approved", "batch_uploading"}:
                return False
            if task.approval_fingerprint != task.candidate_fingerprint:
                raise ValueError("候选集已变化，费用确认失效")
            batch = session.get(CleaningBatch, task.batch_id)
            # Serialize with deletion only until the full candidate set has been claimed.
            # At most one upload batch of source rows is locked, never during provider I/O.
            sources = session.scalars(
                select(CleaningFile.id)
                .where(
                    CleaningFile.batch_id == task.batch_id,
                    CleaningFile.dedupe_released_at.is_(None),
                )
                .order_by(CleaningFile.id)
                .with_for_update()
            ).all()
            candidate_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(CleaningDocument)
                    .join(CleaningFile)
                    .where(
                        CleaningFile.id.in_(sources),
                        CleaningDocument.status.in_(("awaiting_model", "model_processing")),
                    )
                )
                or 0
            )
            if batch is None or candidate_count != task.candidate_count:
                raise ValueError("模型候选数量与审批快照不一致")
            from ...cleaning import is_disabled_course_scope

            if is_disabled_course_scope(
                strategy_code=batch.strategy_code,
                knowledge_base_code=batch.knowledge_base_code,
            ):
                _terminalize_disabled_model_task(session, task, batch)
                session.commit()
                return False
            current_fingerprint = _candidate_fingerprint(
                _iter_documents_for_batch(session, task.batch_id),
                task.prompt_version,
            )
            if current_fingerprint != task.candidate_fingerprint:
                raise ValueError("模型候选内容已变化，费用确认失效")
            previous = get_provider_batch_ids(task)
            if session.scalar(select(unresolved_batch_receipts(task))):
                task.last_error = "供应商回执未确认，禁止重复提交"
                session.commit()
                return False
            if (
                previous
                and "batch_artifacts" not in (task.result_counts or {})
                and not (task.result_counts or {}).get("batch_artifacts_complete")
            ):
                # Legacy rows have no shard manifest and no way to infer missing work.
                created_batch_ids = list(previous)
                created_input_ids = list(task.provider_input_file_ids or [])
                task.status = "batch_running"
                task.last_error = "重复投递已恢复远端 ID 并继续轮询"
                batch.status = "model_batch_running"
                for document in _iter_documents_for_batch(session, task.batch_id):
                    document.status = "model_processing"
                    document.stage = "model_batch_running"
                session.commit()
                poll_batch_model_task.apply_async(
                    args=[task_id], queue="ai_model_batch", countdown=60
                )
                return False
            claimed = session.execute(
                update(CleaningDocument)
                .where(
                    CleaningDocument.file_id.in_(sources),
                    CleaningDocument.status.in_(("awaiting_model", "model_processing")),
                )
                .values(status="model_processing", stage="model_batch_uploading")
            )
            if claimed.rowcount != task.candidate_count:
                raise ValueError("模型候选数量与审批快照不一致")
            task.status = "batch_uploading"
            batch.status = "model_batch_uploading"
            session.commit()
            client = _client()
            with tempfile.TemporaryDirectory(prefix="jx-bailian-") as directory:
                paths = _write_batch_files(
                    Path(directory),
                    task,
                    batch,
                    _iter_documents_for_batch(session, task.batch_id),
                )
                frozen_artifacts = {
                    str(ordinal): _batch_artifact(path, ordinal)
                    for ordinal, path in enumerate(paths)
                }
                if not _resume_plan_matches(session, task, frozen_artifacts):
                    task.last_error = "分片清单或回执不一致，已阻止重发并保留原资源"
                    session.commit()
                    return False
                original_inputs = list(task.provider_input_file_ids or [])
                task.result_counts = {
                    **(task.result_counts or {}),
                    "batch_artifacts": frozen_artifacts,
                    "batch_artifacts_complete": True,
                    "batch_artifact_count": len(frozen_artifacts),
                }
                session.commit()
                input_ids: list[str] = []
                batch_ids: list[str] = []
                for path in paths:
                    task = session.scalar(
                        select(ModelCleaningTask)
                        .where(ModelCleaningTask.id == task_id)
                        .with_for_update()
                    )
                    if task is None or task.status != "batch_uploading":
                        session.rollback()
                        return False
                    descriptor = frozen_artifacts[str(len(input_ids))]
                    artifact_fingerprint = descriptor["fingerprint"]
                    input_ceiling = descriptor["input_token_ceiling"]
                    output_ceiling = descriptor["output_token_ceiling"]
                    upload_operation = prepare_operation(
                        session,
                        kind="bailian_file_upload",
                        provider="bailian",
                        owner_type="model_task",
                        owner_id=task.id,
                        batch_id=task.batch_id,
                        request_fingerprint=artifact_fingerprint,
                        ordinal=len(input_ids),
                        provider_marker=f"batch-upload:{artifact_fingerprint[:32]}",
                        input_token_ceiling=input_ceiling,
                        output_token_ceiling=output_ceiling,
                        **acceptance_run_snapshot(session, task.batch_id),
                    )
                    input_id = _send_provider_operation(
                        session,
                        upload_operation,
                        sender=lambda path=path: client.upload_batch_path(str(path)),
                    )
                    input_ids.append(input_id)
                    created_input_ids.append(input_id)
                    task = session.scalar(
                        select(ModelCleaningTask)
                        .where(ModelCleaningTask.id == task_id)
                        .with_for_update()
                    )
                    if task is None or task.status != "batch_uploading":
                        session.rollback()
                        return False
                    task.provider_input_file_ids = input_ids + original_inputs[len(input_ids) :]
                    mark_business_applied(session, upload_operation)
                    session.commit()
                    task = session.scalar(
                        select(ModelCleaningTask)
                        .where(ModelCleaningTask.id == task_id)
                        .with_for_update()
                    )
                    if task is None or task.status != "batch_uploading":
                        session.rollback()
                        return False
                    version, effective, valid_until, input_price, output_price, discount = (
                        _price_snapshot("batch")
                    )
                    input_price = Decimal(str(input_price)) * Decimal(str(discount))
                    output_price = Decimal(str(output_price)) * Decimal(str(discount))
                    create_operation = prepare_operation(
                        session,
                        kind="bailian_batch_create",
                        provider="bailian",
                        owner_type="model_task",
                        owner_id=task.id,
                        batch_id=task.batch_id,
                        request_fingerprint=artifact_fingerprint,
                        ordinal=len(batch_ids),
                        provider_marker=f"batch-create:{artifact_fingerprint[:32]}",
                        price_model=task.model,
                        price_mode="batch",
                        input_price_per_million=input_price,
                        output_price_per_million=output_price,
                        price_version=version,
                        price_effective_date=effective,
                        price_valid_until=valid_until,
                        input_token_ceiling=input_ceiling,
                        output_token_ceiling=output_ceiling,
                        **acceptance_run_snapshot(session, task.batch_id),
                    )
                    batch_id = _send_provider_operation(
                        session,
                        create_operation,
                        sender=lambda: client.create_batch(input_id),
                    )
                    batch_ids.append(batch_id)
                    created_batch_ids.append(batch_id)
                    task.provider_batch_ids = batch_ids + previous[len(batch_ids) :]
                    task.provider_batch_id = batch_ids[0]
                    session.commit()
            task = session.scalar(
                select(ModelCleaningTask).where(ModelCleaningTask.id == task_id).with_for_update()
            )
            if task is None or task.status != "batch_uploading":
                return False
            task.provider_input_file_ids = input_ids
            task.provider_batch_ids = batch_ids
            task.provider_batch_id = batch_ids[0] if batch_ids else None
            task.status = "batch_running"
            batch.status = "model_batch_running"
            for document in _iter_documents_for_batch(session, task.batch_id):
                document.status = "model_processing"
                document.stage = "model_batch_running"
            session.commit()
        poll_batch_model_task.apply_async(args=[task_id], queue="ai_model_batch", countdown=60)
        return True
    except LeaseLost:
        return False
    except Exception as exc:
        logger.exception("batch model submit failed")
        # The independent receipt survives a local rollback. Never destroy a
        # reusable file, reverse another worker, or poll a partially sent plan.
        with SessionLocal() as check:
            current = check.get(ModelCleaningTask, task_id, with_for_update=True)
            if (
                current is None
                or current.status == "cancelled"
                or lease_handle is None
                or current.lease_token != lease_handle.token
            ):
                return False
            if lease is not None:
                lease.bind(check)
            if check.scalar(select(unresolved_batch_receipts(current))):
                current.last_error = "供应商回执未确认，保留输入、批次和费用预占"
                check.commit()
                return False
            counts = current.result_counts or {}
            if (
                counts.get("batch_artifacts_complete")
                and current.status == "batch_uploading"
                and len(created_batch_ids) != counts.get("batch_artifact_count")
                and (
                    created_input_ids
                    or current.provider_input_file_ids
                    or check.scalar(select(pending_batch_receipts(current).exists()))
                )
            ):
                first_retry = not counts.get("batch_resume_attempts")
                current.result_counts = {**counts, "batch_resume_attempts": 1}
                current.last_error = "分片提交未完成，保留回执待续传"
                check.commit()
                if first_retry:
                    submit_batch_model_task.apply_async(
                        args=[task_id], queue="ai_model_batch", countdown=60
                    )
                return False
        if created_batch_ids:
            try:
                recovered = _recover_created_provider_batches(
                    task_id,
                    created_batch_ids,
                    created_input_ids,
                    "Batch 已在供应商创建，但本地提交失败；已恢复远端 ID 并继续轮询",
                    lease_handle=lease_handle,
                )
            except Exception:
                logger.exception("failed to recover provider batch IDs after commit failure")
                return False
            if recovered is True:
                poll_batch_model_task.apply_async(
                    args=[task_id], queue="ai_model_batch", countdown=60
                )
            return False
        replan_batch_id = ""
        with SessionLocal() as session:
            if lease is not None:
                lease.bind(session)
            task = session.scalar(
                select(ModelCleaningTask).where(ModelCleaningTask.id == task_id).with_for_update()
            )
            if task:
                if (
                    task.status == "cancelled"
                    or not lease_handle
                    or task.lease_token != lease_handle.token
                ):
                    return False
                task.last_error = safe_exception_message(exc, limit=2000)
                batch = session.get(CleaningBatch, task.batch_id)
                if client:
                    pending_batch_ids: set[str] = set()
                    cleanup_file_ids = {
                        str(file_id)
                        for file_id in [
                            *(task.provider_input_file_ids or []),
                            *(task.provider_output_file_ids or []),
                            *(task.provider_error_file_ids or []),
                        ]
                        if file_id
                    }
                    for provider_batch_id in get_provider_batch_ids(task):
                        try:
                            cancelled = client.cancel_batch(provider_batch_id)
                            cleanup_file_ids.update(
                                str(cancelled.get(field) or "")
                                for field in ("output_file_id", "error_file_id")
                                if cancelled.get(field)
                            )
                            if str(cancelled.get("status") or "unknown") not in PROVIDER_TERMINAL:
                                pending_batch_ids.add(provider_batch_id)
                        except Exception:
                            pending_batch_ids.add(provider_batch_id)
                            logger.warning("failed to confirm partial Bailian batch cancellation")
                    task.provider_batch_ids = sorted(pending_batch_ids)
                    task.provider_batch_id = (
                        task.provider_batch_ids[0] if pending_batch_ids else None
                    )
                    if pending_batch_ids:
                        task.cleanup_status = "pending_retry"
                        ensure_bailian_cleanup_tasks(
                            session,
                            task,
                            provider_batch_ids=pending_batch_ids,
                            provider_file_ids=cleanup_file_ids,
                            include_file_tasks=False,
                            last_error="供应商取消尚未确认，保留文件等待重试",
                        )
                    else:
                        _delete_provider_files(client, task, sorted(cleanup_file_ids))
                        task.provider_input_file_ids = []
                        task.provider_output_file_ids = []
                        task.provider_error_file_ids = []
                    if (
                        batch is not None
                        and batch.strategy_code == "course_route_catalog"
                        and settings.course_catalog_auto_publish
                    ):
                        task.status = "failed"
                        _fail_catalog_auto_run(session, batch, "模型批量任务提交异常")
                    else:
                        task.status = "awaiting_approval"
                        task.approval_fingerprint = ""
                        task.approved_at = None
                        if batch:
                            batch.status = "awaiting_model_approval"
                else:
                    if (
                        batch is not None
                        and batch.strategy_code == "course_route_catalog"
                        and settings.course_catalog_auto_publish
                    ):
                        task.status = "failed"
                        _fail_catalog_auto_run(session, batch, "模型批量任务初始化异常")
                    else:
                        task.status = "superseded"
                        replan_batch_id = task.batch_id
                        if batch:
                            batch.status = "processing"
                if not (
                    batch is not None
                    and batch.strategy_code == "course_route_catalog"
                    and settings.course_catalog_auto_publish
                ):
                    for document in _iter_documents_for_batch(session, task.batch_id):
                        document.status = "awaiting_model"
                        document.stage = "model_retry"
                        document.error_code = "MODEL_BATCH_SUBMIT_FAILED"
                        document.error_message = "Batch提交未完成，已进入模型重试"
                    if batch is not None:
                        fallback_applied, fallback_pending_ids, fallback_shard_ids = (
                            _fallback_failed_model_documents(
                                session,
                                batch.id,
                                reason_code="MODEL_BATCH_SUBMIT_FAILED",
                                reason_message="Batch 提交失败，已使用清洗源 Markdown 继续入库",
                            )
                        )
                        if fallback_applied:
                            task.status = "failed"
                            task.approval_fingerprint = ""
                            task.approved_at = None
                            batch.status = "processing"
                session.commit()
        _queue_publication_outputs(fallback_pending_ids, fallback_shard_ids)
        if replan_batch_id and not (fallback_pending_ids or fallback_shard_ids):
            maybe_plan_model_task(replan_batch_id)
        return False
    finally:
        if lease is not None:
            lease.stop(release=True, release_session_factory=SessionLocal)
        if client:
            client.close()


def _parse_provider_output(content: bytes) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for line_number, raw in enumerate(content.splitlines(), start=1):
        if not raw.strip():
            continue
        row = json.loads(raw)
        custom_id = row.get("custom_id")
        if not isinstance(custom_id, str) or not custom_id or custom_id in results:
            raise ValueError(f"Batch结果custom_id缺失或重复：第{line_number}行")
        response = row.get("response") or {}
        body = response.get("body") or {}
        content_text = body["choices"][0]["message"]["content"]
        payload = json.loads(content_text)
        if not isinstance(payload, dict):
            raise ValueError("Batch模型结果必须是JSON对象")
        results[custom_id] = {
            "payload": payload,
            "usage": body.get("usage") or {},
        }
    return results


def _parse_provider_usage(content: bytes) -> tuple[set[str], dict[str, int], bool]:
    """Read usage from either a Batch output or error JSONL file.

    Error rows can still carry billable usage.  A malformed row, duplicate
    custom_id, or missing usage keeps settlement held; it must never be
    converted to zero by the recovery path.
    """

    ids: set[str] = set()
    totals = {"prompt_tokens": 0, "completion_tokens": 0}
    complete = True
    for line_number, raw in enumerate(content.splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except Exception:
            complete = False
            continue
        custom_id = row.get("custom_id") if isinstance(row, dict) else None
        if not isinstance(custom_id, str) or not custom_id or custom_id in ids:
            complete = False
            continue
        ids.add(custom_id)
        response = row.get("response") or {}
        body = response.get("body") or {}
        usage = body.get("usage") or (row.get("error") or {}).get("usage") or {}
        pair = model_usage_pair(usage)
        if not pair:
            complete = False
            continue
        totals["prompt_tokens"] += pair[0]
        totals["completion_tokens"] += pair[1]
    return ids, totals, complete


def _delete_provider_files(
    client: BailianClient,
    task: ModelCleaningTask,
    file_ids: list[str],
) -> list[str]:
    failed: list[str] = []
    for file_id in sorted(set(file_ids)):
        try:
            client.delete_file(file_id)
        except Exception as exc:
            failed.append(file_id)
            ensure_bailian_cleanup_tasks(
                object_session(task),
                task,
                provider_file_ids=[file_id],
                last_error=safe_exception_message(exc, limit=1000),
            )
    if failed:
        task.cleanup_status = "pending_retry"
    elif task.cleanup_status != "pending_retry":
        task.cleanup_status = "completed"
    return failed


def _cleanup_provider_files_for_task(
    client: BailianClient,
    task_id: str,
    file_ids: list[str],
) -> None:
    """Delete provider files only after the local result is durable."""

    if not file_ids:
        return
    with SessionLocal() as session:
        task = session.scalar(
            select(ModelCleaningTask).where(ModelCleaningTask.id == task_id).with_for_update()
        )
        if task is None or task.status in {"cancelled", "validating"}:
            return
        if task.status == "batch_running" and set(file_ids).intersection(
            [
                *(task.provider_input_file_ids or []),
                *(task.provider_output_file_ids or []),
                *(task.provider_error_file_ids or []),
            ]
        ):
            return
        failed_file_ids = _delete_provider_files(client, task, file_ids)
        clear_successful_bailian_file_tasks(
            session,
            [file_id for file_id in file_ids if file_id not in set(failed_file_ids)],
        )
        session.commit()


def _cleanup_cancelled_provider_batches(
    client: BailianClient,
    task_id: str,
    provider_batch_ids: list[str],
    provider_input_file_ids: list[str],
) -> None:
    """Cancel recovered provider Batches and delete their exact files."""

    with SessionLocal() as session:
        task = session.scalar(
            select(ModelCleaningTask).where(ModelCleaningTask.id == task_id).with_for_update()
        )
        if task is None:
            return
        cleanup_file_ids = {str(file_id) for file_id in provider_input_file_ids if file_id}
        pending_batch_ids: set[str] = set()
        terminal_output_ids: set[str] = set()
        terminal_error_ids: set[str] = set()
        cancel_errors: list[str] = []
        for provider_batch_id in provider_batch_ids:
            try:
                cancelled = client.cancel_batch(provider_batch_id)
                provider_status = str(cancelled.get("status") or "unknown")
                returned_output_id = str(cancelled.get("output_file_id") or "")
                returned_error_id = str(cancelled.get("error_file_id") or "")
                if returned_output_id:
                    cleanup_file_ids.add(returned_output_id)
                    terminal_output_ids.add(returned_output_id)
                if returned_error_id:
                    cleanup_file_ids.add(returned_error_id)
                    terminal_error_ids.add(returned_error_id)
                if provider_status not in PROVIDER_TERMINAL:
                    pending_batch_ids.add(provider_batch_id)
                    cancel_errors.append(f"{provider_batch_id}:供应商取消仍处于 {provider_status}")
            except Exception as exc:
                pending_batch_ids.add(provider_batch_id)
                cancel_errors.append(
                    f"{provider_batch_id}:" + safe_exception_message(exc, limit=1000)
                )
        if pending_batch_ids:
            task.cleanup_status = "pending_retry"
            task.last_error = ("取消孤儿 Batch 未终态：" + "；".join(cancel_errors))[:2000]
            task.provider_batch_ids = sorted(pending_batch_ids)
            task.provider_batch_id = sorted(pending_batch_ids)[0]
            task.provider_input_file_ids = sorted(cleanup_file_ids)
            task.provider_output_file_ids = sorted(terminal_output_ids)
            task.provider_error_file_ids = sorted(terminal_error_ids)
            ensure_bailian_cleanup_tasks(
                session,
                task,
                provider_batch_ids=pending_batch_ids,
                provider_file_ids=cleanup_file_ids,
                include_file_tasks=False,
                last_error=task.last_error,
            )
            session.commit()
            return
        failed_file_ids = _delete_provider_files(client, task, sorted(cleanup_file_ids))
        clear_successful_bailian_file_tasks(
            session,
            [file_id for file_id in cleanup_file_ids if file_id not in set(failed_file_ids)],
        )
        if failed_file_ids:
            task.cleanup_status = "pending_retry"
        task.provider_batch_ids = []
        task.provider_batch_id = None
        task.provider_input_file_ids = []
        task.provider_output_file_ids = []
        task.provider_error_file_ids = []
        session.commit()


@celery_app.task(
    name="ai_management.poll_batch_model_task",
    bind=True,
    autoretry_for=(),
    acks_late=True,
)
def poll_batch_model_task(self, task_id: str) -> bool:
    lock_context = cache.lock(f"ai:model-cleaning-poll:{task_id}", ttl=600)
    lock_state = lock_context.__enter__()
    if not lock_state:
        if getattr(lock_state, "available", True) is False:
            reschedule = False
            try:
                with SessionLocal() as session:
                    task = session.get(ModelCleaningTask, task_id)
                    if (
                        task is not None
                        and task.status in {"batch_running", "validating"}
                        and get_provider_batch_ids(task, include_terminal=True)
                    ):
                        task.last_error = "Batch轮询锁后端不可用，已保留活动状态并重试"
                        session.commit()
                        reschedule = True
            except Exception:
                logger.exception("failed to persist unavailable batch poll lock")
            if reschedule:
                poll_batch_model_task.apply_async(
                    args=[task_id], queue="ai_model_batch", countdown=60
                )
        lock_context.__exit__(None, None, None)
        return False
    client: BailianClient | None = None
    lease: WorkerLease | None = None
    lease_handle: LeaseHandle | None = None
    fallback_pending_ids: list[str] = []
    fallback_shard_ids: list[str] = []
    try:
        client = _client()
        with SessionLocal() as session:
            lease_handle = claim_owner(
                session,
                ModelCleaningTask,
                task_id,
                {"approved", "batch_uploading", "batch_running", "validating"},
                ttl=timedelta(minutes=30),
            )
            lease = WorkerLease(lease_handle, SessionLocal, heartbeat_interval=300.0)
            lease.start()
            lease.bind(session)
            task = session.scalar(
                select(ModelCleaningTask).where(ModelCleaningTask.id == task_id).with_for_update()
            )
            if task is None or task.status not in {"batch_running", "validating"}:
                return False
            if (task.result_counts or {}).get("_batch_projected") is True:
                # Projection and cleanup tickets committed together. A crash in
                # local finalization must not download, charge or project again.
                saved_files = [
                    *(task.provider_input_file_ids or []),
                    *(task.provider_output_file_ids or []),
                    *(task.provider_error_file_ids or []),
                ]
                session.rollback()
                _finish_model_task(task_id, lease_handle)
                _cleanup_provider_files_for_task(client, task_id, saved_files)
                return True
            resume = (task.result_counts or {}).get("_repair_resume")
            if resume and session.scalar(select(unresolved_batch_receipts(task))):
                task.last_error = "修复分片回执未确认，保留原始批次与费用预占"
                session.commit()
                return False
            provider_batch_ids = get_provider_batch_ids(task)
            if not provider_batch_ids:
                # A prior poll may have durably moved every provider Batch to
                # terminal while the local result transition was interrupted.
                # Only use the persisted terminal map as a recovery source;
                # normal active polling should not re-query completed Batches.
                provider_batch_ids = get_provider_batch_ids(task, include_terminal=True)
            if not provider_batch_ids:
                task.status = "failed"
                task.last_error = (
                    "Batch轮询失败：batch_running 但没有 provider_batch_ids，无法恢复供应商任务"
                )
                task.result_counts = {
                    **(task.result_counts or {}),
                    "failure_code": "MODEL_BATCH_PROVIDER_IDS_MISSING",
                }
                if batch := session.get(CleaningBatch, task.batch_id):
                    batch.status = "processing"
                session.commit()
                return False
            if task.provider_batch_ids != provider_batch_ids:
                task.provider_batch_ids = provider_batch_ids
                task.provider_batch_id = provider_batch_ids[0]
            batch = session.get(CleaningBatch, task.batch_id)
            previous_terminal = (task.result_counts or {}).get("provider_terminal_batches", {})
            if not isinstance(previous_terminal, dict):
                previous_terminal = {}
            active_batch_ids: list[str] = []
            fetched_statuses: list[dict[str, Any]] = []
            for provider_batch_id in provider_batch_ids:
                cached_status = previous_terminal.get(provider_batch_id)
                if (
                    isinstance(cached_status, dict)
                    and str(cached_status.get("status") or "") in PROVIDER_TERMINAL
                ):
                    status = dict(cached_status)
                else:
                    status = client.get_batch(provider_batch_id)
                status = {**status, "provider_batch_id": provider_batch_id}
                if str(status.get("status") or "") in PROVIDER_TERMINAL:
                    previous_terminal[provider_batch_id] = status
                else:
                    active_batch_ids.append(provider_batch_id)
                    fetched_statuses.append(status)
            terminal_output_ids = {
                str(file_id) for file_id in (task.provider_output_file_ids or []) if file_id
            }
            terminal_error_ids = {
                str(file_id) for file_id in (task.provider_error_file_ids or []) if file_id
            }
            for terminal_status in previous_terminal.values():
                if terminal_status.get("output_file_id"):
                    terminal_output_ids.add(str(terminal_status["output_file_id"]))
                if terminal_status.get("error_file_id"):
                    terminal_error_ids.add(str(terminal_status["error_file_id"]))
            task.provider_output_file_ids = sorted(terminal_output_ids)
            task.provider_error_file_ids = sorted(terminal_error_ids)
            statuses = [*previous_terminal.values(), *fetched_statuses]
            task.result_counts = {**(task.result_counts or {})}
            if previous_terminal:
                # Keep terminal provider IDs until the local result transition
                # is durable.  If the worker crashes in validating/finalize,
                # the watchdog can replay the exact terminal result instead of
                # treating the task as an approval-only orphan.
                task.result_counts["provider_terminal_batches"] = previous_terminal
            retained_batch_ids = sorted(set(active_batch_ids) | set(previous_terminal))
            task.provider_batch_ids = retained_batch_ids
            task.provider_batch_id = retained_batch_ids[0] if retained_batch_ids else None
            state_values = {str(item.get("status") or "") for item in statuses}
            if active_batch_ids:
                # A provider Batch can legitimately remain in progress for its
                # whole completion window.  Persist only aggregate progress so
                # the admin page distinguishes that state from a stalled local
                # worker without retaining provider identifiers or payloads.
                request_totals = {
                    key: sum(
                        int((item.get("request_counts") or {}).get(key) or 0) for item in statuses
                    )
                    for key in ("total", "completed", "failed")
                }
                task.result_counts = {
                    **(task.result_counts or {}),
                    "provider_statuses": sorted(state_values),
                    "provider_request_counts": request_totals,
                }
                session.commit()
                poll_batch_model_task.apply_async(
                    args=[task_id], queue="ai_model_batch", countdown=60
                )
                return True
            output_ids = sorted(terminal_output_ids)
            error_ids = sorted(terminal_error_ids)
            task.provider_output_file_ids = output_ids
            task.provider_error_file_ids = error_ids
            if state_values != {"completed"}:
                cleanup_file_ids = [
                    *(task.provider_input_file_ids or []),
                    *output_ids,
                    *error_ids,
                ]
                task.result_counts = {
                    key: value
                    for key, value in (task.result_counts or {}).items()
                    if key != "provider_terminal_batches"
                }
                task.result_counts["provider_retry_reason"] = sorted(state_values)
                auto_catalog = (
                    batch is not None
                    and batch.strategy_code == "course_route_catalog"
                    and settings.course_catalog_auto_publish
                )
                terminal_task_status = "failed" if auto_catalog else "awaiting_approval"
                task.provider_batch_id = None
                task.provider_batch_ids = []
                task.provider_input_file_ids = []
                task.provider_output_file_ids = []
                task.provider_error_file_ids = []
                task.last_error = (
                    "百炼Batch未成功完成，精确清理后自动流程已阻断："
                    if auto_catalog
                    else "百炼Batch未成功完成，精确清理后等待重新批准："
                ) + f"{sorted(state_values)}"
                if auto_catalog:
                    _fail_catalog_auto_run(
                        session,
                        batch,
                        f"供应商 Batch 状态：{sorted(state_values)}",
                    )
                else:
                    for document in _iter_documents_for_batch(
                        session,
                        task.batch_id,
                    ):
                        document.status = "awaiting_model"
                        document.stage = "model_retry"
                        document.error_code = "MODEL_PROVIDER_RETRY_APPROVAL_REQUIRED"
                        document.error_message = "Batch未完成，需重新确认费用后重试"
                    if batch:
                        batch.status = "awaiting_model_approval"
                fallback_applied = False
                if batch is not None:
                    # Release the task row lock acquired by the polling
                    # snapshot before fallback admission takes the global
                    # admission/batch locks.  Fallback re-reads its batch and
                    # child rows under that lock order.
                    session.commit()
                    fallback_applied, fallback_pending_ids, fallback_shard_ids = (
                        _fallback_failed_model_documents(
                            session,
                            batch.id,
                            reason_code="MODEL_PROVIDER_FAILED",
                            reason_message="百炼 Batch 未成功完成，已使用清洗源 Markdown 继续入库",
                        )
                    )
                    if fallback_applied:
                        batch.status = "processing"
                # Keep the lease's allowed status while committing the
                # terminal provider facts above.  Now that fallback has
                # completed under admission/batch locks, publish the final
                # task transition in the same transaction.
                task.status = terminal_task_status
                if not auto_catalog or fallback_applied:
                    task.approval_fingerprint = ""
                    task.approved_at = None
                session.commit()
                _cleanup_provider_files_for_task(client, task_id, cleanup_file_ids)
                _queue_publication_outputs(fallback_pending_ids, fallback_shard_ids)
                return True
            task.status = "validating"
            if batch:
                batch.status = "model_validating"
            session.commit()

            def abort_if_model_task_cancelled(*, expected_status: str | None = None) -> bool:
                locked_task = session.scalar(
                    select(ModelCleaningTask)
                    .where(ModelCleaningTask.id == task_id)
                    .with_for_update()
                )
                if (
                    locked_task is None
                    or locked_task.status == "cancelled"
                    or (expected_status is not None and locked_task.status != expected_status)
                ):
                    session.rollback()
                    return True
                return False

            results: dict[str, dict[str, Any]] = {}
            output_to_provider = {
                str(status.get("output_file_id")): str(provider_id)
                for provider_id, status in previous_terminal.items()
                if isinstance(status, dict) and status.get("output_file_id")
            }
            error_to_provider = {
                str(status.get("error_file_id")): str(provider_id)
                for provider_id, status in previous_terminal.items()
                if isinstance(status, dict) and status.get("error_file_id")
            }
            batch_usage: dict[str, dict[str, int]] = {}
            batch_usage_complete: dict[str, bool] = {}
            batch_ids_seen: dict[str, set[str]] = {}
            returned_ids: set[str] = set()
            error_fetch_failed = False
            try:
                for output_id in () if resume else output_ids:
                    try:
                        content = client.get_file_content(output_id)
                    except Exception as exc:
                        if abort_if_model_task_cancelled():
                            return False
                        previous_counts = dict(task.result_counts or {})
                        fetch_attempts = (
                            int(previous_counts.get("provider_result_fetch_attempts") or 0) + 1
                        )
                        task.result_counts = {
                            **previous_counts,
                            "provider_result_fetch_attempts": fetch_attempts,
                            "provider_result_fetch_error": safe_exception_message(exc, limit=1800),
                        }
                        task.last_error = (
                            "百炼 Batch 输出文件暂时不可读取，保留供应商结果并重试："
                            + safe_exception_message(exc, limit=1800)
                        )[:2000]
                        task.status = "batch_running"
                        if batch is not None:
                            batch.status = "model_batch_running"
                        session.commit()
                        poll_batch_model_task.apply_async(
                            args=[task_id], queue="ai_model_batch", countdown=60
                        )
                        return True
                    parsed = _parse_provider_output(content)
                    overlap = set(results) & set(parsed)
                    if overlap:
                        raise ValueError(f"Batch跨文件custom_id重复：{sorted(overlap)[:3]}")
                    results.update(parsed)
                    returned_ids.update(parsed)
                    provider_id = output_to_provider.get(str(output_id))
                    if provider_id:
                        totals = batch_usage.setdefault(
                            provider_id, {"prompt_tokens": 0, "completion_tokens": 0}
                        )
                        batch_ids_seen.setdefault(provider_id, set()).update(parsed)
                        complete = True
                        for item in parsed.values():
                            pair = model_usage_pair(item.get("usage"))
                            if not pair:
                                complete = False
                                continue
                            totals["prompt_tokens"] += pair[0]
                            totals["completion_tokens"] += pair[1]
                        batch_usage_complete[provider_id] = complete
                for error_id in () if resume else error_ids:
                    try:
                        content = client.get_file_content(error_id)
                    except Exception as exc:
                        # Error JSONL is part of the exact usage/custom_id
                        # evidence.  Keep terminal IDs and retry polling; do
                        # not project, repair, settle, or enqueue cleanup.
                        error_fetch_failed = True
                        task.last_error = (
                            "百炼 Batch 错误文件暂时不可读取，保留供应商结果并重试："
                            + safe_exception_message(exc, limit=1800)
                        )[:2000]
                        break
                    error_custom_ids, error_totals, complete = _parse_provider_usage(content)
                    overlap = returned_ids & error_custom_ids
                    if overlap:
                        raise ValueError(
                            f"Batch跨输出/错误文件custom_id重复：{sorted(overlap)[:3]}"
                        )
                    returned_ids.update(error_custom_ids)
                    provider_id = error_to_provider.get(str(error_id))
                    if provider_id:
                        batch_ids_seen.setdefault(provider_id, set()).update(error_custom_ids)
                        totals = batch_usage.setdefault(
                            provider_id, {"prompt_tokens": 0, "completion_tokens": 0}
                        )
                        totals["prompt_tokens"] += error_totals["prompt_tokens"]
                        totals["completion_tokens"] += error_totals["completion_tokens"]
                        batch_usage_complete[provider_id] = (
                            batch_usage_complete.get(provider_id, True) and complete
                        )
                if error_fetch_failed:
                    task.status = "batch_running"
                    if batch is not None:
                        batch.status = "model_batch_running"
                    session.commit()
                    poll_batch_model_task.apply_async(
                        args=[task_id], queue="ai_model_batch", countdown=60
                    )
                    return True
                expected_ids = {
                    build_custom_id(_request(document, batch.strategy_code), task.prompt_version)
                    for document in _iter_documents_for_batch(session, task.batch_id)
                }
                unknown_ids = returned_ids - expected_ids
                if unknown_ids:
                    raise ValueError(
                        f"Batch结果包含不属于当前候选集的custom_id：{sorted(unknown_ids)[:3]}"
                    )
            except Exception as exc:
                if abort_if_model_task_cancelled():
                    return False
                # abort_if_model_task_cancelled() locks the task to make the
                # cancellation decision.  Drop that lock before the terminal
                # error transition, whose fallback path acquires admission
                # and batch locks first.
                session.rollback()
                task = session.get(ModelCleaningTask, task_id)
                batch = session.get(CleaningBatch, task.batch_id) if task else None
                if task is None or batch is None:
                    return False
                cleanup_file_ids = [
                    *(task.provider_input_file_ids or []),
                    *output_ids,
                    *error_ids,
                ]
                (
                    fallback_pending_ids,
                    fallback_shard_ids,
                ) = _handle_terminal_batch_result_error(
                    session,
                    task,
                    batch,
                    exc,
                )
                session.commit()
                _cleanup_provider_files_for_task(client, task_id, cleanup_file_ids)
                _queue_publication_outputs(fallback_pending_ids, fallback_shard_ids)
                return True
            counts = {
                "succeeded": 0,
                "excluded": 0,
                "review": 0,
                "fallback": 0,
                "failed": 0,
            }
            usage = dict(task.actual_usage or {})
            usage.setdefault("input_tokens", 0)
            usage.setdefault("output_tokens", 0)
            retry_count = 0
            small_retry_documents: list[CleaningDocument] = []
            retry_hints: dict[str, str] = {}
            if resume:
                counts = resume["counts"]
            for document in _iter_documents_for_batch(session, task.batch_id):
                if resume:
                    ctx = (document.audit_json or {}).get("_model_review_request") or {}
                    hint = resume["hints"].get(ctx.get("repair_hint_sha256"))
                    if not hint:
                        task.last_error = "修复候选与冻结清单不一致，已阻止发送"
                        session.commit()
                        return False
                    retry_hints[document.id] = hint
                    retry_count += 1
                    continue
                source_markdown = document.cleaned_markdown
                source_metadata = dict(document.metadata_json or {})
                source_chunking = dict(document.chunking_json or {})
                request = _request(document, batch.strategy_code)
                custom_id = build_custom_id(request, task.prompt_version)
                if document.status not in {"model_processing", "awaiting_model"}:
                    results.pop(custom_id, None)
                    continue
                item = results.pop(custom_id, None)
                if item is None:
                    _mark_contract_failure(
                        document,
                        ValueError("Batch结果缺少当前条目"),
                        final=False,
                    )
                    document.error_code = "MODEL_BATCH_RESULT_MISSING"
                    retry_hints[document.id] = "请输出完整 JSON，并逐一归类输入 blocks 的全部 key。"
                    retry_count += 1
                    if retry_count < 100:
                        small_retry_documents.append(document)
                    elif retry_count == 100:
                        small_retry_documents.clear()
                    continue
                pair = model_usage_pair(item.get("usage"))
                item_usage = {}
                if pair:
                    usage["input_tokens"] += pair[0]
                    usage["output_tokens"] += pair[1]
                try:
                    coverage_warnings: list[str] = []
                    checked_payload = _check_live_consultation_answers(
                        request,
                        item["payload"],
                        client=client,
                        task=task,
                        session=session,
                        ordinal=document.sequence,
                        generation=0,
                        item_usage=item_usage,
                        coverage_warnings=coverage_warnings,
                    )
                    _record_consultation_coverage_warnings(document, coverage_warnings)
                    _apply_model_payload(
                        document,
                        batch.strategy_code,
                        request,
                        checked_payload,
                        session=session,
                        model_name=task.model,
                        prompt_version=task.prompt_version,
                    )
                    if batch.strategy_code == "personal_business_consultation":
                        usage["input_tokens"] += int(item_usage.get("input_tokens") or 0)
                        usage["output_tokens"] += int(item_usage.get("output_tokens") or 0)
                    _finalize_model_document(document, strategy_code=batch.strategy_code)
                    fallback_applied = _apply_source_markdown_fallback(
                        document,
                        batch.strategy_code,
                        source_markdown=source_markdown,
                        source_metadata=source_metadata,
                        source_chunking=source_chunking,
                    )
                    if fallback_applied:
                        counts["fallback"] += 1
                    else:
                        counts[
                            "excluded"
                            if document.status == "excluded"
                            else ("review" if document.status == "review_required" else "succeeded")
                        ] += 1
                except (
                    ConsultationAnswerCheckError,
                    ModelPriceWindowError,
                    ModelDispatchBlocked,
                    LegacyReconciliationRequired,
                ) as exc:
                    _mark_contract_failure(document, exc, final=True)
                    _apply_source_markdown_fallback(
                        document,
                        batch.strategy_code,
                        source_markdown=source_markdown,
                        source_metadata=source_metadata,
                        source_chunking=source_chunking,
                    )
                    counts["review" if document.status == "review_required" else "failed"] += 1
                except Exception as exc:
                    _mark_contract_failure(document, exc, final=False)
                    retry_hints[document.id] = _model_contract_retry_hint(exc)
                    retry_count += 1
                    if retry_count < 100:
                        small_retry_documents.append(document)
                    elif retry_count == 100:
                        small_retry_documents.clear()
                if item_usage or batch.strategy_code == "personal_business_consultation":
                    _apply_realtime_receipts(session, task, document, 0)
            if resume and (retry_count != resume["n"] or retry_count < 100):
                task.last_error = "修复候选数量已变化，已阻止发送"
                session.commit()
                return False
            task.actual_usage = usage
            for provider_id, provider_usage in batch_usage.items():
                if batch_usage_complete.get(provider_id):
                    receipt = _batch_receipt_for(task, provider_id, batch_ids_seen[provider_id])
                    _settle_batch_provider_operation(receipt, provider_id, provider_usage)
            retry_round = int((task.result_counts or {}).get("retry_round") or 0)
            if retry_count and retry_round < 1:
                old_file_ids = [
                    *(task.provider_input_file_ids or []),
                    *output_ids,
                    *error_ids,
                ]
                if retry_count < 100:
                    for document in small_retry_documents:
                        if document.status not in {"model_processing", "awaiting_model"}:
                            continue
                        source_markdown = document.cleaned_markdown
                        source_metadata = dict(document.metadata_json or {})
                        source_chunking = dict(document.chunking_json or {})
                        request = _request(document, batch.strategy_code)
                        repair_hint = retry_hints.get(document.id, "")
                        _store_model_review_request_context(
                            document,
                            request,
                            model_name=task.model,
                            prompt_version=task.prompt_version,
                            repair_hint=repair_hint,
                        )
                        session.commit()
                        try:
                            if abort_if_model_task_cancelled(expected_status="validating"):
                                return False
                            session.commit()
                            payload, item_usage = _realtime_chat(
                                client,
                                request,
                                model=task.model,
                                repair_hint=repair_hint,
                                session=session,
                                model_task=task,
                                generation=1,
                                ordinal=document.sequence,
                            )
                            if abort_if_model_task_cancelled(expected_status="validating"):
                                return False
                            coverage_warnings = []
                            checked_payload = _check_live_consultation_answers(
                                request,
                                payload,
                                client=client,
                                task=task,
                                session=session,
                                ordinal=document.sequence,
                                generation=1,
                                item_usage=item_usage,
                                coverage_warnings=coverage_warnings,
                            )
                            _record_consultation_coverage_warnings(document, coverage_warnings)
                            _apply_model_payload(
                                document,
                                batch.strategy_code,
                                request,
                                checked_payload,
                                session=session,
                                model_name=task.model,
                                prompt_version=task.prompt_version,
                                repair_hint=repair_hint,
                            )
                            _finalize_model_document(document, strategy_code=batch.strategy_code)
                            fallback_applied = _apply_source_markdown_fallback(
                                document,
                                batch.strategy_code,
                                source_markdown=source_markdown,
                                source_metadata=source_metadata,
                                source_chunking=source_chunking,
                            )
                            usage["input_tokens"] += item_usage["input_tokens"]
                            usage["output_tokens"] += item_usage["output_tokens"]
                            if fallback_applied:
                                counts["fallback"] += 1
                            else:
                                counts[
                                    "excluded"
                                    if document.status == "excluded"
                                    else (
                                        "review"
                                        if document.status == "review_required"
                                        else "succeeded"
                                    )
                                ] += 1
                        except Exception as exc:
                            _mark_contract_failure(
                                document,
                                exc,
                                final=True,
                                auto_fail=(
                                    batch.strategy_code == "course_route_catalog"
                                    and settings.course_catalog_auto_publish
                                ),
                                review_on_final=(
                                    batch.strategy_code == "course_route_catalog"
                                    and not settings.course_catalog_auto_publish
                                ),
                            )
                            fallback_applied = _apply_source_markdown_fallback(
                                document,
                                batch.strategy_code,
                                source_markdown=source_markdown,
                                source_metadata=source_metadata,
                                source_chunking=source_chunking,
                            )
                            if fallback_applied:
                                counts["fallback"] += 1
                            else:
                                counts["failed"] += 1
                        _apply_realtime_receipts(session, task, document, 0)
                    task.actual_usage = usage
                else:
                    with tempfile.TemporaryDirectory(prefix="jx-bailian-retry-") as directory:
                        retry_paths = _write_batch_files(
                            Path(directory),
                            task,
                            batch,
                            _iter_documents_for_batch(session, task.batch_id),
                            repair_hints=retry_hints,
                        )
                        frozen_repair_artifacts = {
                            str(ordinal): _batch_artifact(path, ordinal)
                            for ordinal, path in enumerate(retry_paths)
                        }
                        if resume and frozen_repair_artifacts != (task.result_counts or {}).get(
                            "repair_batch_artifacts"
                        ):
                            task.last_error = "修复分片与冻结清单不一致，已阻止重发"
                            session.commit()
                            return False
                        task.result_counts = {
                            **(task.result_counts or {}),
                            # Only structural correction templates, no document content or ID map.
                            "_repair_resume": {
                                "counts": counts,
                                "n": retry_count,
                                "hints": {
                                    hashlib.sha256(h.encode()).hexdigest(): h
                                    for h in set(retry_hints.values())
                                },
                            },
                            "repair_batch_artifacts": frozen_repair_artifacts,
                            "repair_batch_artifacts_complete": True,
                            "repair_batch_artifact_count": len(frozen_repair_artifacts),
                        }
                        session.commit()
                        retry_input_ids: list[str] = []
                        retry_batch_ids: list[str] = []

                        retry_uploads = []

                        for path in retry_paths:
                            task = session.scalar(
                                select(ModelCleaningTask)
                                .where(ModelCleaningTask.id == task_id)
                                .with_for_update()
                            )
                            if task is None or task.status not in {"batch_running", "validating"}:
                                return False
                            descriptor = frozen_repair_artifacts[str(len(retry_input_ids))]
                            artifact_fingerprint = descriptor["fingerprint"]
                            input_ceiling = descriptor["input_token_ceiling"]
                            output_ceiling = descriptor["output_token_ceiling"]
                            upload_operation = prepare_operation(
                                session,
                                kind="bailian_file_upload",
                                provider="bailian",
                                owner_type="model_task",
                                owner_id=task.id,
                                batch_id=task.batch_id,
                                request_fingerprint=artifact_fingerprint,
                                generation=1,
                                ordinal=len(retry_input_ids),
                                provider_marker=f"repair-upload:{artifact_fingerprint[:32]}",
                                input_token_ceiling=input_ceiling,
                                output_token_ceiling=output_ceiling,
                                **acceptance_run_snapshot(session, task.batch_id),
                            )
                            input_id = _send_provider_operation(
                                session,
                                upload_operation,
                                sender=lambda path=path: client.upload_batch_path(str(path)),
                            )
                            retry_input_ids.append(input_id)
                            retry_uploads.append(upload_operation)
                            task = session.scalar(
                                select(ModelCleaningTask)
                                .where(ModelCleaningTask.id == task_id)
                                .with_for_update()
                                .execution_options(populate_existing=True)
                            )
                            if task is None or task.status not in {"batch_running", "validating"}:
                                return False
                            version, effective, valid_until, input_price, output_price, discount = (
                                _price_snapshot("batch")
                            )
                            input_price = Decimal(str(input_price)) * Decimal(str(discount))
                            output_price = Decimal(str(output_price)) * Decimal(str(discount))
                            create_operation = prepare_operation(
                                session,
                                kind="bailian_batch_create",
                                provider="bailian",
                                owner_type="model_task",
                                owner_id=task.id,
                                batch_id=task.batch_id,
                                request_fingerprint=artifact_fingerprint,
                                generation=1,
                                ordinal=len(retry_batch_ids),
                                provider_marker=f"repair-create:{artifact_fingerprint[:32]}",
                                price_model=task.model,
                                price_mode="batch",
                                input_price_per_million=input_price,
                                output_price_per_million=output_price,
                                price_version=version,
                                price_effective_date=effective,
                                price_valid_until=valid_until,
                                input_token_ceiling=input_ceiling,
                                output_token_ceiling=output_ceiling,
                                **acceptance_run_snapshot(session, task.batch_id),
                            )
                            retry_batch_id = _send_provider_operation(
                                session,
                                create_operation,
                                sender=lambda: client.create_batch(input_id),
                            )
                            retry_batch_ids.append(retry_batch_id)
                            # The operation ledger owns late receipts. Keep the previous
                            # generation intact until the complete repair plan is durable.
                        task = session.scalar(
                            select(ModelCleaningTask)
                            .where(ModelCleaningTask.id == task_id)
                            .with_for_update()
                        )
                        if task is None or task.status not in {
                            "batch_running",
                            "validating",
                        }:
                            return False
                    if not retry_batch_ids:
                        # The preceding provider facts are already durable.
                        # Release the poller's task lock, acquire admission
                        # and batch locks first, then re-lock the task before
                        # mutating child documents.
                        session.rollback()
                        from ...cleaning import _assert_reopen_capacity

                        _assert_reopen_capacity(session, task.batch_id)
                        task = session.scalar(
                            select(ModelCleaningTask)
                            .where(ModelCleaningTask.id == task_id)
                            .with_for_update()
                        )
                        if task is None or task.status not in {
                            "batch_running",
                            "validating",
                        }:
                            return False
                        batch = session.get(CleaningBatch, task.batch_id)
                        if batch is None:
                            return False
                        retry_documents = list(
                            session.scalars(
                                select(CleaningDocument)
                                .join(CleaningFile)
                                .where(CleaningFile.batch_id == task.batch_id)
                            )
                        )
                        for document in retry_documents:
                            if document.status not in {
                                "model_processing",
                                "awaiting_model",
                            }:
                                continue
                            _mark_contract_failure(
                                document,
                                ValueError("Batch修复没有可提交的候选请求"),
                                final=True,
                            )
                            fallback_applied = _apply_source_markdown_fallback(
                                document,
                                batch.strategy_code,
                                source_markdown=document.cleaned_markdown,
                                source_metadata=dict(document.metadata_json or {}),
                                source_chunking=dict(document.chunking_json or {}),
                            )
                            if fallback_applied:
                                counts["fallback"] += 1
                            else:
                                counts["failed"] += 1
                        task.status = "failed"
                        task.result_counts = {
                            **{
                                key: value
                                for key, value in (task.result_counts or {}).items()
                                if key != "provider_terminal_batches"
                            },
                            "candidate_count": task.candidate_count,
                            "succeeded": counts["succeeded"],
                            "excluded": counts["excluded"],
                            "review": counts["review"],
                            "fallback": counts["fallback"],
                            "failed": counts["failed"],
                            "retry_pending": 0,
                        }
                        task.provider_input_file_ids = []
                        task.provider_batch_ids = []
                        task.provider_batch_id = None
                        task.last_error = "Batch修复没有可提交的候选请求"
                        from .cleaning import _refresh_file_state

                        touched_files = {str(document.file_id) for document in retry_documents}
                        for file_id in touched_files:
                            _refresh_file_state(session, file_id, commit=False)
                        batch.status = "processing"
                        if batch.strategy_code in POST_STRATEGIES:
                            fallback_shard_ids = _plan_post_publication(session, task.batch_id)
                        else:
                            fallback_pending_ids = [
                                str(document.id)
                                for document in retry_documents
                                if document.status == "pending"
                            ]
                            session.commit()
                        _cleanup_provider_files_for_task(client, task_id, old_file_ids)
                        _queue_publication_outputs(fallback_pending_ids, fallback_shard_ids)
                        return True
                    for upload in retry_uploads:
                        mark_business_applied(session, upload)
                    ensure_bailian_cleanup_tasks(session, task, provider_file_ids=old_file_ids)
                    task.provider_input_file_ids = retry_input_ids
                    task.provider_output_file_ids = []
                    task.provider_error_file_ids = []
                    task.provider_batch_ids = retry_batch_ids
                    task.provider_batch_id = retry_batch_ids[0] if retry_batch_ids else None
                    result_counts = {
                        key: value
                        for key, value in (task.result_counts or {}).items()
                        if key not in ("provider_terminal_batches", "_repair_resume")
                    }
                    task.result_counts = {
                        **result_counts,
                        "provider_batch_generation": int(
                            result_counts.get("provider_batch_generation") or 0
                        )
                        + 1,
                        "_previous_terminal_ids": sorted(previous_terminal),
                        "retry_round": 1,
                        "retry_candidate_count": retry_count,
                        "candidate_count": task.candidate_count,
                        "prior_succeeded": counts["succeeded"],
                        "prior_excluded": counts["excluded"],
                        "prior_review": counts["review"],
                        "prior_fallback": counts["fallback"],
                        "prior_failed": counts["failed"],
                        "retry_pending": retry_count,
                    }
                    task.cleanup_status = "not_started"
                    task.status = "batch_running"
                    session.commit()
                    _cleanup_provider_files_for_task(client, task_id, old_file_ids)
                    poll_batch_model_task.apply_async(
                        args=[task_id],
                        queue="ai_model_batch",
                        countdown=60,
                    )
                    return True
            elif retry_count:
                for document in _iter_documents_for_batch(session, task.batch_id):
                    if document.status not in {"model_processing", "awaiting_model"}:
                        continue
                    _mark_contract_failure(
                        document,
                        ValueError(document.error_message or "Batch补偿重试仍未得到有效结果"),
                        final=True,
                        auto_fail=(
                            batch.strategy_code == "course_route_catalog"
                            and settings.course_catalog_auto_publish
                        ),
                        review_on_final=(
                            batch.strategy_code == "course_route_catalog"
                            and not settings.course_catalog_auto_publish
                        ),
                    )
                    fallback_applied = _apply_source_markdown_fallback(
                        document,
                        batch.strategy_code,
                        source_markdown=document.cleaned_markdown,
                        source_metadata=dict(document.metadata_json or {}),
                        source_chunking=dict(document.chunking_json or {}),
                    )
                    if fallback_applied:
                        counts["fallback"] += 1
                    else:
                        counts["failed"] += 1
            if abort_if_model_task_cancelled():
                return False
            cleanup_file_ids = [
                *(task.provider_input_file_ids or []),
                *output_ids,
                *error_ids,
            ]
            previous = task.result_counts or {}
            task.result_counts = {
                **{
                    key: value
                    for key, value in previous.items()
                    if key.startswith(("batch_artifact", "repair_batch_artifact"))
                },
                "_batch_projected": True,
                "_previous_terminal_ids": previous.get("_previous_terminal_ids", []),
                "candidate_count": task.candidate_count,
                "succeeded": counts["succeeded"] + int(previous.get("prior_succeeded") or 0),
                "excluded": counts["excluded"] + int(previous.get("prior_excluded") or 0),
                "review": counts["review"] + int(previous.get("prior_review") or 0),
                "fallback": counts["fallback"] + int(previous.get("prior_fallback") or 0),
                "failed": counts["failed"] + int(previous.get("prior_failed") or 0),
                "retry_round": int(previous.get("retry_round") or 0),
                "retry_pending": 0,
            }
            if previous.get("provider_terminal_batches"):
                task.result_counts["provider_terminal_batches"] = previous[
                    "provider_terminal_batches"
                ]
            ensure_bailian_cleanup_tasks(
                session,
                task,
                provider_file_ids=cleanup_file_ids,
            )
            session.commit()
        _finish_model_task(task_id, lease_handle)
        _cleanup_provider_files_for_task(client, task_id, cleanup_file_ids)
        return True
    except LeaseLost:
        return False
    except Exception as exc:
        logger.exception("batch model polling failed")
        # A provider/DB connection failure is not evidence that the remote
        # Batch reached a terminal state.  Keep the task observable and poll
        # again; only an explicit provider terminal status may atomically fail
        # an automatic course catalogue run.  Scheduling is deliberately done
        # outside the database context so a dropped connection cannot orphan
        # the remote Batch by preventing the next poll from being queued.
        reschedule = True
        try:
            with SessionLocal() as session:
                if lease is not None:
                    lease.bind(session)
                task = session.get(ModelCleaningTask, task_id)
                if (
                    task is None
                    or task.status not in {"batch_running", "validating"}
                    or not get_provider_batch_ids(task, include_terminal=True)
                ):
                    reschedule = False
                else:
                    task.last_error = (
                        "Batch轮询暂时失败：" + safe_exception_message(exc, limit=1900)
                    )[:2000]
                    session.commit()
        except Exception:
            logger.exception("failed to persist transient batch polling error")
        if reschedule:
            poll_batch_model_task.apply_async(args=[task_id], queue="ai_model_batch", countdown=60)
        return False
    finally:
        if lease is not None:
            lease.stop(release=True, release_session_factory=SessionLocal)
        if client:
            client.close()
        lock_context.__exit__(None, None, None)


@celery_app.task(
    name="ai_management.publish_dify_shard",
    bind=True,
    autoretry_for=(),
    acks_late=True,
)
def publish_dify_shard(self, shard_id: str) -> bool:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from .cleaning import (
        _compensate_publication_receipt,
        _finish_pending_publication_cleanup,
        _publication_receipt,
    )

    client: DifyKnowledgeClient | None = None
    created_id = ""
    replaced_document_id = ""
    try:
        with SessionLocal() as session:
            from ...cleaning import lock_live_source

            file_id = session.scalar(
                select(DifyPublicationShard.file_id).where(DifyPublicationShard.id == shard_id)
            )
            if not file_id or not lock_live_source(session, file_id):
                return False
            shard = session.scalar(
                select(DifyPublicationShard)
                .where(DifyPublicationShard.id == shard_id)
                .with_for_update()
                .options(
                    selectinload(DifyPublicationShard.file).selectinload(CleaningFile.batch),
                    selectinload(DifyPublicationShard.documents),
                )
            )
            from ...cleaning import is_disabled_course_scope

            if shard is None:
                return False
            if (
                shard.file is not None
                and shard.status not in {"succeeded", "completed", "excluded"}
                and is_disabled_course_scope(
                    strategy_code=shard.file.batch.strategy_code,
                    knowledge_base_code=shard.file.batch.knowledge_base_code,
                )
            ):
                shard.status = "failed"
                shard.last_error = "STRATEGY_DISABLED"
                for document in shard.documents:
                    if document.status not in {"succeeded", "completed", "excluded"}:
                        document.status = "failed"
                        document.stage = "failed"
                        document.error_code = "STRATEGY_DISABLED"
                        document.error_message = "课程与学习路线清洗入口已关闭"
                        document.retryable = False
                session.commit()
                return False
            now_hour = datetime.now(ZoneInfo("Asia/Shanghai")).hour
            if not (
                settings.dify_publish_window_start_hour
                <= now_hour
                < settings.dify_publish_window_end_hour
            ):
                raise self.retry(countdown=900, max_retries=None)
            # Only a pending shard may be claimed.  A second queued delivery
            # must not republish a shard already being indexed; the
            # maintenance watchdog resets genuinely stale indexing rows back
            # to pending after its timeout.
            if shard is None or shard.status != "shard_pending":
                return False
            dataset_id = (
                settings.dify_general_dataset_id
                if shard.file.batch.knowledge_base_code == "general"
                else settings.dify_course_dataset_id
            )
            client = DifyKnowledgeClient(
                settings.knowledge_base_url,
                settings.dify_knowledge_api_key,
                dataset_id,
                timeout=180,
            )
            shard_metadata = dict(shard.metadata_json or {})
            replaced_document_id = str(
                shard_metadata.get("_replacement_document_id") or shard.dify_document_id or ""
            )
            shard.status = "shard_indexing"
            shard.attempts += 1
            for document in shard.documents:
                document.status = "shard_indexing"
                document.stage = "shard_indexing"
            session.commit()
            _finish_pending_publication_cleanup(
                session, client, "publication_shard", shard.id, shard.file.batch_id
            )
            from ...cleaning import finalize_knowledge_markdown

            shard.markdown = finalize_knowledge_markdown(shard.markdown)
            shard.content_bytes = len(shard.markdown.encode("utf-8"))
            shard.content_sha256 = _normalized_publication_digest(shard.markdown)
            from ...cleaning import dify_document_name

            # The source filename is the stable external identity.  Model
            # titles remain content metadata only and must never replace it.
            # Normalize and recalculate the digest before deriving the
            # external name so historical shards cannot retain a legacy
            # pre-normalization digest in Dify.
            source_title = shard.file.original_filename
            remote_name = dify_document_name(
                source_title,
                shard.content_sha256,
                shard.shard_index,
                split=True,
            )
            marker = hashlib.sha256(
                f"dify:{shard.id}:{shard.content_sha256}".encode("utf-8")
            ).hexdigest()[:32]
            remote_name = operation_marker_name(remote_name, marker)
            chunking = dict((shard.metadata_json or {}).get("chunking") or {})
            operation = prepare_operation(
                session,
                kind="dify_document_create",
                provider="dify",
                owner_type="publication_shard",
                owner_id=shard.id,
                batch_id=shard.file.batch_id,
                request_fingerprint=shard.content_sha256,
                provider_marker=marker,
                **acceptance_run_snapshot(session, shard.file.batch_id),
            )
            adopted_id = adopt_dify_operation(session, operation, client)
            if adopted_id:
                response = (adopted_id, "")
            else:
                response = send_admitted_operation(
                    session,
                    operation,
                    daily_limit=Decimal("0"),
                    sender=lambda: client.create_document(
                        remote_name,
                        shard.markdown,
                        doc_form=str(chunking.get("doc_form") or "hierarchical_model"),
                        process_mode=str(chunking.get("process_mode") or "hierarchical"),
                        parent_mode=str(chunking.get("parent_mode") or "paragraph"),
                        parent_separator=chunking.get("parent_separator", "<<<DIFY_PARENT>>>"),
                        parent_max_tokens=int(
                            chunking.get("parent_max_tokens") or settings.dify_parent_max_tokens
                        ),
                        child_separator=chunking.get("child_separator", "<<<DIFY_CHILD>>>"),
                        child_max_tokens=int(chunking.get("child_max_tokens") or 800),
                        parent_chunk_overlap=int(chunking.get("parent_chunk_overlap") or 0),
                        child_chunk_overlap=int(chunking.get("child_chunk_overlap") or 0),
                    ),
                    on_success=lambda result: _provider_operation_success(
                        operation, result, result[0] if isinstance(result, tuple) else None
                    ),
                    on_error=lambda exc: _operation_response_lost(operation, exc),
                )
            if response is None:
                if operation.state != "succeeded" or not operation.provider_resource_id:
                    raise RuntimeError("Dify分片创建操作已被占用且未完成，禁止重复创建")
                document_id, dify_batch_id = operation.provider_resource_id, ""
            else:
                document_id, dify_batch_id = response
            created_id = document_id
            # Keep the previous published ID authoritative until the new
            # document is fully verified.  The pending ID and replacement
            # target are durable local markers, so a worker crash cannot lose
            # either remote cleanup target.
            shard_metadata["_pending_dify_document_id"] = document_id
            if replaced_document_id:
                shard_metadata["_replacement_document_id"] = replaced_document_id
            shard.metadata_json = shard_metadata
            session.commit()
            if dify_batch_id:
                client.wait_for_indexing(
                    dify_batch_id,
                    document_id=document_id,
                    timeout_seconds=1800,
                    interval=2,
                )
            structure = client.verify_document_structure(
                document_id,
                parent_mode="paragraph",
            )
            _validate_shard_structure(structure, item_count=shard.item_count)
            from ...cleaning import STRATEGY_REGISTRY
            from .cleaning import _project_dify_metadata

            strategy = STRATEGY_REGISTRY.get(shard.file.batch.strategy_code)
            remote_metadata = _project_dify_metadata(
                shard_metadata,
                strategy=strategy,
            )
            field_types = getattr(strategy, "dify_metadata_types", None)
            fields = client.ensure_metadata_names(
                sorted(remote_metadata),
                field_types=field_types,
            )
            client.set_document_metadata(
                document_id,
                remote_metadata,
                fields,
                field_types=field_types,
            )
            client.verify_document_metadata(
                document_id,
                remote_metadata,
            )
            shard.dify_document_id = document_id
            shard.dify_batch_id = dify_batch_id
            shard_metadata.pop("_pending_dify_document_id", None)
            shard_metadata.pop("_replacement_document_id", None)
            shard.metadata_json = shard_metadata
            shard.remote_parent_count = int(structure["parent_count"])
            shard.remote_child_count = int(structure["child_count"])
            shard.status = "succeeded"
            shard.last_error = ""
            mark_business_applied(session, operation)
            for document in shard.documents:
                # A model task publishes one remote document per shard.  Keep
                # the local item projection in sync with the actual Dify
                # management name instead of retaining the pre-sharding item
                # name generated during the cleaning phase.
                document.dify_document_name = remote_name
                document.dify_document_id = document_id
                document.dify_batch_id = dify_batch_id
                document.remote_parent_count = int(structure["parent_count"])
                document.remote_child_count = int(structure["child_count"])
                document.status = "succeeded"
                document.stage = "completed"
            if replaced_document_id and replaced_document_id != document_id:
                existing_cleanup = session.scalar(
                    select(ExternalDeletionTask)
                    .where(
                        ExternalDeletionTask.kind == "dify_document",
                        ExternalDeletionTask.external_id == replaced_document_id,
                    )
                    .limit(1)
                )
                if existing_cleanup is None:
                    # Durable cleanup is committed with the successful
                    # replacement before the best-effort immediate delete.
                    session.add(
                        ExternalDeletionTask(
                            kind="dify_document",
                            external_id=replaced_document_id,
                            payload={"dataset_id": dataset_id},
                            attempts=0,
                            last_error="替换旧 Dify 文档，等待确认删除",
                        )
                    )
            session.commit()
            if replaced_document_id and replaced_document_id != document_id:
                try:
                    client.delete_document(replaced_document_id)
                except Exception as exc:
                    try:
                        client.disable_document(replaced_document_id)
                    except Exception:
                        session.add(
                            ExternalDeletionTask(
                                kind="dify_document",
                                external_id=replaced_document_id,
                                payload={"dataset_id": dataset_id},
                                attempts=0,
                                last_error=safe_exception_message(exc, limit=1000),
                            )
                        )
                        session.commit()
            from .cleaning import _finish_batch, _refresh_file_state

            _refresh_file_state(session, shard.file_id, commit=False)
            _finish_batch(session, shard.file.batch_id)
            session.commit()
        return True
    except Exception as exc:
        logger.exception("Dify publication shard failed")
        with SessionLocal() as session:
            shard = session.get(DifyPublicationShard, shard_id)
            if shard:
                if shard.status == "succeeded":
                    return True
                if client and created_id:
                    operation = _publication_receipt(
                        session, "publication_shard", shard.id, shard.file.batch_id, created_id
                    )
                    if operation is not None:
                        _compensate_publication_receipt(session, operation, client)
                # If a new remote document was created and then failed during
                # indexing/metadata, it was compensated above.  Restore the
                # prior remote ID (if any) so the retry can replace it rather
                # than trying to delete the already-compensated new ID.
                shard.dify_document_id = replaced_document_id or None
                if not replaced_document_id:
                    shard.dify_batch_id = None
                metadata = dict(shard.metadata_json or {})
                metadata.pop("_pending_dify_document_id", None)
                shard.metadata_json = metadata
                shard.status = "shard_pending" if shard.attempts < 2 else "failed"
                shard.last_error = safe_exception_message(exc, limit=2000)
                for document in shard.documents:
                    document.status = "shard_pending" if shard.attempts < 2 else "failed"
                    document.stage = "shard_pending" if shard.attempts < 2 else "failed"
                from .cleaning import _finish_batch, _refresh_file_state

                batch_id = session.scalar(
                    select(CleaningFile.batch_id).where(CleaningFile.id == shard.file_id)
                )
                _refresh_file_state(session, shard.file_id, commit=False)
                if batch_id:
                    _finish_batch(session, batch_id)
                session.commit()
                record_event(
                    level="ERROR",
                    category="task",
                    component="dify_publication_worker",
                    event_code="DIFY_PUBLICATION_SHARD_FAILED",
                    status="failed",
                    message="Dify 分片发布失败",
                    resource_type="dify_publication_shard",
                    resource_id=shard_id,
                    details=exception_details(
                        exc,
                        phase="dify_publication_shard",
                        shard_id=shard_id,
                        file_id=shard.file_id,
                        batch_id=batch_id,
                        attempts=shard.attempts,
                    ),
                )
                if shard.attempts < 2:
                    raise self.retry(exc=exc, countdown=60, max_retries=1)
        return False
    finally:
        if client:
            client.close()


__all__ = [
    "maybe_plan_model_task",
    "poll_batch_model_task",
    "process_realtime_model_task",
    "publish_dify_shard",
    "submit_batch_model_task",
]
