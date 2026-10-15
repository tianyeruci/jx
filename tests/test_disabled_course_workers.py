from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from ai_management.models import (
    CleaningBatch,
    CleaningDocument,
    CleaningFile,
    DifyPublicationShard,
    ModelCleaningTask,
)
from ai_management.workers.tasks import model_cleaning


def _seed_disabled_model_rows(service_db, *, task_status: str = "queued"):
    with service_db() as session:
        batch = CleaningBatch(
            strategy_code="course_route_catalog",
            knowledge_base_code="course",
            status="model_validating",
        )
        session.add(batch)
        session.flush()
        file_row = CleaningFile(
            batch_id=batch.id,
            original_filename="course.md",
            storage_filename="course.md",
            extension=".md",
            source_sha256="s" * 64,
            size_bytes=10,
            status="processing",
            stage="model_running",
            lease_token="file-lease",
            lease_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        session.add(file_row)
        session.flush()
        document = CleaningDocument(
            file_id=file_row.id,
            sequence=1,
            title="course",
            dify_document_name="course.md",
            status="model_processing",
            stage="model_running",
            cleaned_markdown="# course",
        )
        session.add(document)
        task = ModelCleaningTask(
            batch_id=batch.id,
            mode="realtime",
            prompt_version="test",
            status=task_status,
            candidate_fingerprint="f" * 64,
            candidate_count=1,
            lease_token="model-lease",
            lease_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        session.add(task)
        session.flush()
        shard = DifyPublicationShard(
            file_id=file_row.id,
            shard_index=1,
            status="shard_pending",
            content_sha256="c" * 64,
            markdown="# course",
        )
        session.add(shard)
        session.commit()
        return task.id, shard.id


def test_disabled_realtime_terminalizes_before_client_or_enqueue(service_db, monkeypatch):
    task_id, _ = _seed_disabled_model_rows(service_db)
    monkeypatch.setattr(model_cleaning, "_client", lambda: (_ for _ in ()).throw(AssertionError()))
    assert model_cleaning.process_realtime_model_task.run(task_id) is False
    with service_db() as session:
        task = session.get(ModelCleaningTask, task_id)
        document = session.scalar(select(CleaningDocument))
        assert task.status == "failed"
        assert task.last_error == "STRATEGY_DISABLED"
        assert task.lease_token is None and task.lease_expires_at is None
        assert document.error_code == "STRATEGY_DISABLED"


def test_disabled_batch_submit_does_not_create_provider_resources(service_db, monkeypatch):
    task_id, _ = _seed_disabled_model_rows(service_db, task_status="approved")
    with service_db() as session:
        task = session.get(ModelCleaningTask, task_id)
        task.mode = "batch"
        task.approval_fingerprint = task.candidate_fingerprint
        session.commit()
    monkeypatch.setattr(model_cleaning, "_client", lambda: (_ for _ in ()).throw(AssertionError()))
    assert model_cleaning.submit_batch_model_task.run(task_id) is False


def test_disabled_shard_terminalizes_before_publish_window_retry(service_db, monkeypatch):
    _, shard_id = _seed_disabled_model_rows(service_db)
    monkeypatch.setattr(
        model_cleaning,
        "DifyKnowledgeClient",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError()),
    )
    assert model_cleaning.publish_dify_shard.run(shard_id) is False
    with service_db() as session:
        assert session.get(DifyPublicationShard, shard_id).status == "failed"


def test_disabled_scope_predicate_is_shared_by_strategy_or_knowledge_base():
    from ai_management.cleaning import is_disabled_course_scope

    assert is_disabled_course_scope(strategy_code="other", knowledge_base_code="course")
    assert is_disabled_course_scope(
        strategy_code="learning_route", knowledge_base_code="general"
    )
    assert not is_disabled_course_scope(strategy_code="other", knowledge_base_code="general")
