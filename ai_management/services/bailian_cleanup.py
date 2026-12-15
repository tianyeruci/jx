from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy import delete, select

from ..cleaning_operations import mark_business_applied
from ..model_cleaning import get_provider_batch_ids
from ..models import CleaningOperation, ExternalDeletionTask


def pending_batch_receipts(task):
    """Only this task's unprojected upload and create attempts can supply cleanup IDs."""
    return select(CleaningOperation).where(
        CleaningOperation.owner_type == "model_task",
        CleaningOperation.owner_id == task.id,
        CleaningOperation.batch_id == task.batch_id,
        CleaningOperation.provider == "bailian",
        CleaningOperation.kind.in_(("bailian_file_upload", "bailian_batch_create")),
        CleaningOperation.business_applied_at.is_(None),
        CleaningOperation.state.in_(("sending", "unknown", "succeeded")),
    )


def unresolved_batch_receipts(task):
    return (
        pending_batch_receipts(task)
        .where(
            (CleaningOperation.state != "succeeded")
            | CleaningOperation.provider_resource_id.is_(None)
            | (CleaningOperation.provider_resource_id == "")
        )
        .exists()
    )


def cleanup_batch_ids(task) -> list[str]:
    """Polling can retain terminal IDs for replay. Only cancel active batches."""
    terminal = (task.result_counts or {}).get("provider_terminal_batches", {})
    finished = (
        {
            key
            for key, value in terminal.items()
            if isinstance(value, dict)
            and value.get("status") in ("completed", "failed", "expired", "cancelled")
        }
        if isinstance(terminal, dict)
        else set()
    )
    finished.update((task.result_counts or {}).get("_previous_terminal_ids") or [])
    return [key for key in get_provider_batch_ids(task) if key not in finished]


def capture_cancelled_receipts(session, task) -> bool:
    """Called under the owner lock, in the transaction persisting cleanup work.

    Never infer absence from a response timeout. Recording a cancelled resource
    for compensation does not settle the amount reserved for the external call.
    """
    if task.mode != "batch" or task.status != "cancelled":
        return False
    rows = list(
        session.scalars(
            pending_batch_receipts(task).with_for_update().execution_options(populate_existing=True)
        )
    )
    if any(row.state != "succeeded" or not row.provider_resource_id for row in rows):
        task.cleanup_status = "pending_retry"
        return False
    batches = get_provider_batch_ids(task)
    files = list(task.provider_input_file_ids or [])
    for row in rows:
        target = batches if row.kind == "bailian_batch_create" else files
        if row.provider_resource_id not in target:
            target.append(row.provider_resource_id)
        if not mark_business_applied(session, row):
            raise RuntimeError("供应商回执已变化，撤销本次清理")
    task.provider_input_file_ids = files
    task.provider_batch_ids = batches
    task.provider_batch_id = batches[0] if batches else None
    active = cleanup_batch_ids(task)
    task.provider_batch_ids = active
    task.provider_batch_id = active[0] if active else None
    if rows:
        task.cleanup_status = "pending_retry"
    return True


def ensure_bailian_cleanup_tasks(
    session,
    task: Any,
    *,
    provider_batch_ids: Iterable[str] = (),
    provider_file_ids: Iterable[str] = (),
    include_file_tasks: bool = True,
    last_error: str = "",
) -> None:
    """Persist exact Bailian cleanup work before any remote side effect.

    A Batch cleanup owns its files until the provider reports a terminal
    status. Once no active Batch remains, file cleanup tasks may be created
    directly. Repeated callers merge file IDs into the existing work item so
    cancellation and watchdog reconciliation are idempotent.
    """

    batch_ids = sorted({str(item) for item in provider_batch_ids if item})
    file_ids = sorted({str(item) for item in provider_file_ids if item})
    for batch_id in batch_ids:
        existing = session.scalar(
            select(ExternalDeletionTask)
            .where(
                ExternalDeletionTask.kind == "bailian_batch",
                ExternalDeletionTask.external_id == batch_id,
            )
            .limit(1)
        )
        if existing is None:
            session.add(
                ExternalDeletionTask(
                    kind="bailian_batch",
                    external_id=batch_id,
                    payload={"model_task_id": task.id, "file_ids": file_ids},
                    attempts=0,
                    last_error=last_error[:1000],
                )
            )
            continue
        payload = dict(existing.payload or {})
        merged_file_ids = sorted(
            {
                *[str(item) for item in payload.get("file_ids", []) if item],
                *file_ids,
            }
        )
        existing.payload = {
            **payload,
            "model_task_id": task.id,
            "file_ids": merged_file_ids,
        }
        if last_error and not existing.last_error:
            existing.last_error = last_error[:1000]

    if batch_ids or not include_file_tasks:
        return
    for file_id in file_ids:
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
                    payload={"model_task_id": task.id},
                    attempts=0,
                    last_error=last_error[:1000],
                )
            )


def clear_confirmed_batch_tasks(session, owner_id: str, batch_ids: Iterable[str]) -> None:
    """Retire only this owner's exact batches after a provider terminal receipt."""
    ids = sorted({str(item) for item in batch_ids if item})
    if ids:
        session.execute(
            delete(ExternalDeletionTask).where(
                ExternalDeletionTask.kind == "bailian_batch",
                ExternalDeletionTask.payload["model_task_id"].as_string() == owner_id,
                ExternalDeletionTask.external_id.in_(ids),
            )
        )


def clear_successful_bailian_file_tasks(session, file_ids: Iterable[str]) -> None:
    ids = sorted({str(item) for item in file_ids if item})
    if ids:
        session.execute(
            delete(ExternalDeletionTask).where(
                ExternalDeletionTask.kind == "bailian_file",
                ExternalDeletionTask.external_id.in_(ids),
            )
        )
