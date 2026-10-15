"""Ignored integration checks for process_cleaning_file lease fencing."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

pytest_plugins = ["tests.conftest"]

from ai_management.cleaning import CleanedDocument  # noqa: E402
from ai_management.db import SessionLocal  # noqa: E402
from ai_management.models import CleaningBatch, CleaningDocument, CleaningFile  # noqa: E402
from ai_management.workers.tasks import cleaning as worker  # noqa: E402


class FakeStrategy:
    def __init__(self, successor):
        self.successor = successor

    def clean(self, target, filename):
        # The old worker has already committed its initial ownership. A
        # separate session simulates the expired lease being claimed by a
        # successor and the successor committing a durable document.
        with SessionLocal() as successor_session:
            row = successor_session.scalar(
                select(CleaningFile).where(CleaningFile.id == self.successor.file_id)
            )
            row.lease_token = "successor-token"
            row.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=30)
            row.status = "processing"
            successor_session.add(
                CleaningDocument(
                    file_id=row.id,
                    sequence=1,
                    title="successor",
                    dify_document_name="successor",
                    document_key="successor-key",
                    status="pending",
                    stage="pending",
                    cleaned_markdown="successor body",
                )
            )
            successor_session.commit()
        return [CleanedDocument(markdown="old body", title="old")]


def _seed(service_db, tmp_path):
    with service_db() as session:
        batch = CleaningBatch(
            strategy_code="c2_lease_strategy",
            knowledge_base_code="general",
            upload_mode="cleaned",
            status="processing",
            build_version="lease-test",
        )
        session.add(batch)
        session.flush()
        folder = tmp_path / batch.id
        folder.mkdir(parents=True)
        (folder / "input.md").write_text("source", encoding="utf-8")
        row = CleaningFile(
            batch_id=batch.id,
            original_filename="input.md",
            storage_filename="input.md",
            extension=".md",
            source_sha256="a" * 64,
            size_bytes=6,
            status="pending",
            stage="upload",
        )
        session.add(row)
        session.commit()
        return row.id, batch.id


def test_process_file_old_worker_cannot_overwrite_successor(service_db, monkeypatch, tmp_path):
    monkeypatch.setattr(worker.settings, "upload_root", tmp_path)
    file_id, batch_id = _seed(service_db, tmp_path)
    successor = type("Successor", (), {"file_id": file_id})()
    monkeypatch.setitem(worker.STRATEGY_REGISTRY, "c2_lease_strategy", FakeStrategy(successor))
    monkeypatch.setattr(
        worker.process_cleaning_document,
        "apply_async",
        lambda **_: pytest.fail("old worker enqueued successor"),
    )
    result = worker.process_cleaning_file.run(file_id)
    assert result is False
    with service_db() as session:
        row = session.get(CleaningFile, file_id)
        assert row.lease_token == "successor-token"
        assert row.status == "processing"
        docs = list(
            session.scalars(select(CleaningDocument).where(CleaningDocument.file_id == file_id))
        )
        assert [item.title for item in docs] == ["successor"]
        assert session.get(CleaningBatch, batch_id).status == "processing"


class NormalStrategy:
    def clean(self, target, filename):
        return [CleanedDocument(markdown="normal body", title="normal")]


def test_process_file_normal_terminal_releases_own_lease(service_db, monkeypatch, tmp_path):
    monkeypatch.setattr(worker.settings, "upload_root", tmp_path)
    file_id, _ = _seed(service_db, tmp_path)
    monkeypatch.setitem(worker.STRATEGY_REGISTRY, "c2_lease_strategy", NormalStrategy())
    monkeypatch.setattr(worker.process_cleaning_document, "apply_async", lambda **_: None)
    assert worker.process_cleaning_file.run(file_id) is True
    with service_db() as session:
        row = session.get(CleaningFile, file_id)
        assert row.lease_token is None
        assert row.lease_expires_at is None
