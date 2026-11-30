from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from ai_management.cleaning import _assert_reopen_capacity, is_batch_active
from ai_management.cleaning_operations import (
    acceptance_run_limit,
    acceptance_run_snapshot,
    prepare_operation,
)
from ai_management.errors import ServiceError
from ai_management.models import (
    CleaningBatch,
    CleaningFile,
    CleaningOperation,
    DifyPublicationShard,
)


def test_server_owned_run_snapshot_is_strict_and_private(service_db):
    with service_db() as session:
        batch = CleaningBatch(
            id="c4-run-batch",
            strategy_code="standard_document",
            knowledge_base_code="general",
            common_metadata={
                "_acceptance_run": {
                    "id": "cleaning-" + "a" * 32,
                    "fingerprint": "b" * 64,
                    "limit_yuan": "3.5",
                }
            },
        )
        session.add(batch)
        session.commit()
        snapshot = acceptance_run_snapshot(session, batch.id)
        assert snapshot["acceptance_run_id"] == "cleaning-" + "a" * 32
        assert snapshot["acceptance_run_fingerprint"] == "b" * 64
        assert snapshot["acceptance_run_limit"] == Decimal("3.5")
        batch.common_metadata = {
            **batch.common_metadata,
            "_acceptance_run": {
                **batch.common_metadata["_acceptance_run"],
                "limit_yuan": "-1",
            },
        }
        session.commit()
        with pytest.raises(ValueError):
            acceptance_run_snapshot(session, batch.id)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), -1.0])
def test_upload_rejects_non_finite_or_negative_server_budget_before_batch_creation(
    monkeypatch, value
):
    from ai_management import cleaning

    settings = cleaning.get_settings()
    monkeypatch.setattr(settings, "acceptance_cleaning_budget_max_yuan", value)
    with pytest.raises(cleaning.ServiceError, match="验收预算上限非法"):
        __import__("asyncio").run(
            cleaning.create_cleaning_batch(
                strategy_code="standard_document",
                knowledge_base_code="general",
                upload_mode="cleaned",
                common_metadata="{}",
                acceptance_run_id=None,
                acceptance_run_fingerprint=None,
                files=[],
                session=object(),
            )
        )


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "-0.1"])
def test_acceptance_run_limit_helper_is_finite_and_non_negative(value):
    with pytest.raises(ValueError):
        acceptance_run_limit(value)


def test_free_operation_keeps_run_identity_without_paid_cost(service_db):
    with service_db() as session:
        batch = CleaningBatch(
            id="c4-free-batch",
            strategy_code="standard_document",
            knowledge_base_code="general",
            common_metadata={
                "_acceptance_run": {
                    "id": "cleaning-" + "c" * 32,
                    "fingerprint": "d" * 64,
                    "limit_yuan": "1",
                }
            },
        )
        session.add(batch)
        session.flush()
        snapshot = acceptance_run_snapshot(session, batch.id)
        operation = CleaningOperation(
            operation_key="e" * 64,
            operation_token="c4-free-token",
            kind="dify_document_create",
            provider="dify",
            owner_type="cleaning_document",
            owner_id="doc-c4-free",
            batch_id=batch.id,
            request_fingerprint="f" * 64,
            **snapshot,
        )
        session.add(operation)
        session.commit()
        assert operation.acceptance_run_id.startswith("cleaning-")
        assert operation.reserved_cost_high == Decimal("0")


def test_prepare_operation_inherits_server_run_when_caller_is_null(service_db):
    with service_db() as session:
        batch = CleaningBatch(
            id="c4-inherit-batch",
            strategy_code="standard_document",
            knowledge_base_code="general",
            common_metadata={
                "_acceptance_run": {
                    "id": "cleaning-" + "e" * 32,
                    "fingerprint": "f" * 64,
                    "limit_yuan": "2",
                }
            },
        )
        session.add(batch)
        session.flush()
        operation = prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-inherit",
            batch_id=batch.id,
            request_fingerprint="a" * 64,
        )
        assert operation.acceptance_run_id == "cleaning-" + "e" * 32
        assert operation.acceptance_run_fingerprint == "f" * 64
        assert operation.acceptance_run_limit == Decimal("2")


def test_unknown_partial_children_and_unapplied_operation_keep_capacity_active(service_db):
    with service_db() as session:
        batch = CleaningBatch(
            id="c4-partial-batch",
            strategy_code="standard_document",
            knowledge_base_code="general",
            status="partially_completed",
        )
        session.add(batch)
        session.flush()
        file_row = CleaningFile(
            id="c4-partial-file",
            batch_id=batch.id,
            original_filename="a.md",
            storage_filename="a.md",
            extension=".md",
            source_sha256="a" * 64,
            source_name_key="a.md",
            size_bytes=1,
            status="succeeded",
        )
        session.add(file_row)
        session.flush()
        operation = CleaningOperation(
            operation_key="1" * 64,
            operation_token="c4-held-token",
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-c4-held",
            batch_id=batch.id,
            request_fingerprint="2" * 64,
            state="succeeded",
            cost_state="held",
        )
        session.add(operation)
        session.commit()
        assert is_batch_active(session, batch)


def test_stable_partial_releases_capacity_only_after_all_children_terminal(service_db):
    with service_db() as session:
        batch = CleaningBatch(
            id="c4-stable-partial",
            strategy_code="standard_document",
            knowledge_base_code="general",
            status="partially_completed",
        )
        session.add(batch)
        session.flush()
        file_row = CleaningFile(
            id="c4-stable-file",
            batch_id=batch.id,
            original_filename="a.md",
            storage_filename="a.md",
            extension=".md",
            source_sha256="3" * 64,
            source_name_key="a.md",
            size_bytes=1,
            status="succeeded",
        )
        session.add(file_row)
        session.commit()
        assert not is_batch_active(session, batch)


def test_reopen_rejects_when_active_capacity_is_full(service_db, monkeypatch):
    with service_db() as session:
        active = CleaningBatch(
            id="c4-active",
            strategy_code="standard_document",
            knowledge_base_code="general",
            status="processing",
        )
        target = CleaningBatch(
            id="c4-target",
            strategy_code="standard_document",
            knowledge_base_code="general",
            status="partially_completed",
        )
        session.add_all([active, target])
        session.commit()
        monkeypatch.setattr(
            "ai_management.cleaning.get_settings",
            lambda: type("S", (), {"max_active_cleaning_batches": 1})(),
        )
        with pytest.raises(Exception, match="容量不足"):
            _assert_reopen_capacity(session, target.id)


@pytest.mark.parametrize(
    ("shard_status", "occupies_slot"),
    [("excluded", False), ("shard_pending", True), ("shard_indexing", True), ("unknown", True)],
)
def test_publication_shard_state_controls_batch_capacity(
    service_db, monkeypatch, shard_status, occupies_slot
):
    monkeypatch.setattr(
        "ai_management.cleaning.get_settings",
        lambda: SimpleNamespace(max_active_cleaning_batches=1),
    )
    with service_db() as session:
        existing = CleaningBatch(
            strategy_code="zsxq_post", knowledge_base_code="general", status="completed"
        )
        target = CleaningBatch(
            strategy_code="zsxq_post", knowledge_base_code="general", status="completed"
        )
        session.add_all([existing, target])
        session.flush()
        source = CleaningFile(
            batch_id=existing.id,
            original_filename="sample.md",
            storage_filename="sample.md",
            extension=".md",
            source_sha256="a" * 64,
            size_bytes=1,
            status="excluded",
        )
        session.add(source)
        session.flush()
        session.add(
            DifyPublicationShard(
                file_id=source.id,
                shard_index=1,
                status=shard_status,
                content_sha256="b" * 64,
                markdown="Synthetic post",
            )
        )
        session.commit()

        assert is_batch_active(session, existing) is occupies_slot
        if occupies_slot:
            with pytest.raises(ServiceError) as exc:
                _assert_reopen_capacity(session, target.id)
            assert exc.value.status_code == 429
        else:
            _assert_reopen_capacity(session, target.id)
