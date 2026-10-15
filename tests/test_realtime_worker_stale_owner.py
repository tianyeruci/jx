"""Ignored real process_realtime_model_task stale-owner checks."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

pytest_plugins = ["tests.conftest"]

from ai_management.db import SessionLocal  # noqa: E402
from ai_management.models import (  # noqa: E402
    CleaningBatch,
    CleaningDocument,
    CleaningFile,
    CleaningOperation,
    ModelCleaningTask,
)
from ai_management.workers.tasks import model_cleaning as worker  # noqa: E402


def _seed(service_db):
    with service_db() as session:
        batch = CleaningBatch(
            strategy_code="personal_business_consultation",
            knowledge_base_code="general",
            upload_mode="cleaned",
            status="processing",
            build_version="stale-owner-test",
        )
        session.add(batch)
        session.flush()
        file_row = CleaningFile(
            batch_id=batch.id,
            original_filename="input.md",
            storage_filename="input.md",
            extension=".md",
            source_sha256="a" * 64,
            size_bytes=12,
            status="processing",
            stage="model_running",
        )
        session.add(file_row)
        session.flush()
        document = CleaningDocument(
            file_id=file_row.id,
            sequence=1,
            title="source",
            dify_document_name="source.md",
            document_key="source-key",
            status="awaiting_model",
            stage="model_queued",
            content_sha256="b" * 64,
            metadata_json={"record_type": "article"},
            chunking_json={},
            audit_json={"model_blocks": {"b0001": "source block"}},
            warnings_json=[],
            cleaned_markdown="source body",
        )
        session.add(document)
        session.flush()
        task = ModelCleaningTask(
            batch_id=batch.id,
            mode="realtime",
            model="qwen-plus",
            prompt_version="stale-owner-v1",
            status="queued",
            candidate_fingerprint="c" * 64,
            candidate_count=1,
        )
        session.add(task)
        session.commit()
        return task.id, document.id


class SuccessorTakingClient:
    def __init__(self, task_id, document_id, *, fail=False):
        self.task_id = task_id
        self.document_id = document_id
        self.fail = fail
        self.calls = 0

    def chat_json(self, messages, *, model):
        self.calls += 1
        with SessionLocal() as successor:
            task = successor.get(ModelCleaningTask, self.task_id)
            task.lease_token = "successor-token"
            task.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=30)
            task.status = "running"
            document = successor.get(CleaningDocument, self.document_id)
            document.audit_json = {"successor": True}
            document.status = "model_processing"
            successor.commit()
        if self.fail:
            raise RuntimeError("provider synthetic failure after successor takeover")
        return {"records": []}, {"usage_complete": True, "input_tokens": 10, "output_tokens": 20}

    def close(self):
        return None


@pytest.mark.parametrize("fail", [False, True])
def test_realtime_worker_stale_owner_does_not_overwrite_successor(service_db, monkeypatch, fail):
    task_id, document_id = _seed(service_db)
    fake = SuccessorTakingClient(task_id, document_id, fail=fail)
    monkeypatch.setattr(worker, "_client", lambda: fake)
    monkeypatch.setattr(worker.model_rate_limiter, "acquire", lambda **_: 0)
    monkeypatch.setattr(worker.settings, "cleaning_daily_budget_yuan", Decimal("10"))
    monkeypatch.setattr(worker.settings, "cleaning_realtime_price_version", "test-v1")
    monkeypatch.setattr(worker.settings, "cleaning_realtime_price_effective_date", "2026-01-01")
    monkeypatch.setattr(worker.settings, "cleaning_realtime_price_valid_until", "2099-01-01")
    monkeypatch.setattr(worker.settings, "cleaning_realtime_input_price_per_million", 1.0)
    monkeypatch.setattr(worker.settings, "cleaning_realtime_output_price_per_million", 2.0)
    monkeypatch.setattr(worker, "_apply_model_payload", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker, "_finalize_model_document", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        worker,
        "_queue_publication_outputs",
        lambda *args, **kwargs: pytest.fail("stale owner queued output"),
    )

    assert worker.process_realtime_model_task.run(task_id) is False
    with service_db() as session:
        task = session.get(ModelCleaningTask, task_id)
        document = session.get(CleaningDocument, document_id)
        operation = session.scalar(
            select(CleaningOperation).where(CleaningOperation.owner_id == task_id)
        )
        assert fake.calls == 1
        assert task.lease_token == "successor-token"
        assert task.status == "running"
        assert document.audit_json == {"successor": True}
        assert operation is not None
        if fail:
            assert operation.state == "unknown"
        else:
            assert operation.state == "succeeded"
            assert operation.cost_state == "settled"
            assert operation.business_applied_at is None
