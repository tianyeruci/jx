from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from ai_management.cleaning_operations import (
    LegacyReconciliationRequired,
    _advisory_lock,
    _legacy_proxy,
    admit_operation,
    conservative_cost,
    mark_response_lost,
    mark_succeeded,
    prepare_operation,
    send_admitted_operation,
)
from ai_management.model_cleaning import build_model_request_body
from ai_management.models import CleaningBatch, CleaningOperation, ModelCleaningTask


def test_operation_prepare_is_stable_and_unknown_keeps_hold(service_db):
    with service_db() as session:
        operation = prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-1",
            batch_id="batch-1",
            request_fingerprint="f" * 64,
            input_price_per_million=Decimal("1"),
            output_price_per_million=Decimal("2"),
            price_model="qwen-plus",
            price_mode="realtime",
            price_version="v1",
            price_effective_date="2026-01-01",
            price_valid_until="2026-12-31",
            input_token_ceiling=100,
            output_token_ceiling=200,
        )
        again = prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-1",
            batch_id="batch-1",
            request_fingerprint="f" * 64,
            input_price_per_million=Decimal("99"),
            output_price_per_million=Decimal("99"),
            input_token_ceiling=1,
            output_token_ceiling=1,
        )
        assert operation.id == again.id
        admit_operation(session, operation, daily_limit=Decimal("10"))
        assert operation.state == "sending"
        assert operation.cost_state == "held"
        mark_response_lost(session, operation, error_code="TRANSPORT_UNKNOWN")
        session.commit()
        row = session.scalar(select(CleaningOperation).where(CleaningOperation.id == operation.id))
        assert row.state == "unknown"
        assert row.cost_state == "held"


def test_conservative_cost_rounds_up_and_legacy_guard_blocks_resend(service_db):
    assert conservative_cost(
        input_tokens=1,
        output_tokens=1,
        input_rate=Decimal("0.000001"),
        output_rate=Decimal("0.000001"),
    ) == Decimal("0.000001")
    with service_db() as session:
        session.add(
            CleaningOperation(
                operation_key="k" * 64,
                operation_token="legacy-token",
                kind="legacy_owner_guard",
                owner_type="cleaning_document",
                owner_id="doc-1",
                request_fingerprint="",
                state="legacy_guarded",
            )
        )
        session.commit()
        with pytest.raises(LegacyReconciliationRequired):
            prepare_operation(
                session,
                kind="dify_document_create",
                provider="dify",
                owner_type="cleaning_document",
                owner_id="doc-1",
                batch_id=None,
                request_fingerprint="d" * 64,
            )


def test_canonical_model_body_has_bounded_output_cap_and_fixed_thinking():
    body = build_model_request_body([{"role": "user", "content": "x"}])
    assert body["max_tokens"] == 12000
    assert body["enable_thinking"] is False
    assert body["seed"] == 1234


def test_advisory_lock_uses_integer_postgres_key():
    class Dialect:
        name = "postgresql"

    class Bind:
        dialect = Dialect()

    class Session:
        bind = Bind()

        def __init__(self):
            self.calls = []

        def execute(self, statement, params):
            self.calls.append((statement, params))

    session = Session()
    _advisory_lock(session, "daily:2026-10-15")
    assert len(session.calls) == 1
    assert isinstance(session.calls[0][1]["lock_id"], int)


def test_stale_operation_cannot_receive_second_admission(service_db):
    with service_db() as first, service_db() as second:
        operation = prepare_operation(
            first,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-cas",
            batch_id="batch-cas",
            request_fingerprint="c" * 64,
            price_model="qwen-plus",
            price_mode="realtime",
            price_version="v1",
            price_effective_date="2026-01-01",
            price_valid_until="2026-12-31",
            input_price_per_million=Decimal("1"),
            output_price_per_million=Decimal("1"),
            input_token_ceiling=100,
            output_token_ceiling=100,
        )
        first.commit()
        stale = second.scalar(select(CleaningOperation).where(CleaningOperation.id == operation.id))
        assert admit_operation(
            first,
            operation,
            now=datetime(2026, 10, 15, tzinfo=timezone.utc),
            daily_limit=Decimal("10"),
        ).acquired
        first.commit()
        result = admit_operation(
            second,
            stale,
            now=datetime(2026, 10, 15, tzinfo=timezone.utc),
            daily_limit=Decimal("10"),
        )
        assert not result.acquired
        second.rollback()


def test_free_operation_does_not_require_price_and_expired_paid_price_is_rejected(service_db):
    with service_db() as session:
        free = prepare_operation(
            session,
            kind="dify_document_create",
            provider="dify",
            owner_type="cleaning_document",
            owner_id="doc-free",
            batch_id=None,
            request_fingerprint="d" * 64,
        )
        assert admit_operation(session, free, daily_limit=Decimal("0")).acquired
        expired = prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-expired",
            batch_id=None,
            request_fingerprint="e" * 64,
            price_model="qwen-plus",
            price_mode="realtime",
            price_version="v1",
            price_effective_date="2025-01-01",
            price_valid_until="2025-12-31",
            input_price_per_million=Decimal("1"),
            output_price_per_million=Decimal("1"),
        )
        with pytest.raises(ValueError, match="有效期"):
            admit_operation(
                session,
                expired,
                now=datetime(2026, 10, 15, tzinfo=timezone.utc),
                daily_limit=Decimal("10"),
            )


def test_callbacks_are_idempotent_and_settle_actual_cost(service_db):
    with service_db() as session:
        operation = prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-callback",
            batch_id=None,
            request_fingerprint="a" * 64,
            price_model="qwen-plus",
            price_mode="realtime",
            price_version="v1",
            price_effective_date="2026-01-01",
            price_valid_until="2026-12-31",
            input_price_per_million=Decimal("1"),
            output_price_per_million=Decimal("1"),
            input_token_ceiling=100,
            output_token_ceiling=100,
        )
        assert admit_operation(session, operation, daily_limit=Decimal("10")).acquired
        assert mark_response_lost(session, operation, error_code="UNKNOWN")
        assert mark_succeeded(session, operation, provider_resource_id="remote-1", actual_cost=Decimal("0.25"))
        assert not mark_response_lost(session, operation, error_code="OLD")
        assert not mark_succeeded(session, operation, provider_resource_id="remote-2", actual_cost=Decimal("0.50"))
        session.commit()
        row = session.scalar(select(CleaningOperation).where(CleaningOperation.id == operation.id))
        assert row.state == "succeeded"
        assert row.actual_cost == Decimal("0.250000")
        assert row.reserved_cost_high != row.actual_cost


def test_acceptance_identity_requires_pair_and_preserves_limit(service_db):
    with service_db() as session:
        with pytest.raises(ValueError, match="成对"):
            prepare_operation(
                session,
                kind="bailian_realtime_call",
                provider="bailian",
                owner_type="model_task",
                owner_id="task-run-bad",
                batch_id=None,
                request_fingerprint="b" * 64,
                acceptance_run_id="run-1",
            )
        operation = prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-run",
            batch_id=None,
            request_fingerprint="b" * 64,
            acceptance_run_id="run-1",
            acceptance_run_fingerprint="f" * 64,
            acceptance_run_limit=Decimal("1"),
            price_model="qwen-plus",
            price_mode="realtime",
            price_version="v1",
            price_effective_date="2026-01-01",
            price_valid_until="2026-12-31",
            input_price_per_million=Decimal("1"),
            output_price_per_million=Decimal("1"),
        )
        with pytest.raises(ValueError, match="服务端预算限制"):
            admit_operation(session, operation, daily_limit=Decimal("10"), acceptance_run_limit=Decimal("2"))


def test_manual_legacy_absence_releases_daily_proxy(service_db):
    with service_db() as session:
        batch = CleaningBatch(
            id="batch-legacy",
            strategy_code="wechat_public_account_cognition",
            knowledge_base_code="general",
        )
        task = ModelCleaningTask(
            id="task-legacy",
            batch_id=batch.id,
            mode="realtime",
            model="qwen-plus",
            prompt_version="v1",
            status="completed",
            candidate_fingerprint="f" * 64,
            estimated_cost_high="1.25",
            created_at=datetime(2026, 10, 15, tzinfo=timezone.utc),
        )
        guard = CleaningOperation(
            operation_key="g" * 64,
            operation_token="guard-token",
            kind="legacy_owner_guard",
            owner_type="model_task",
            owner_id=task.id,
            request_fingerprint=task.candidate_fingerprint,
            resolution="manual_verified_absent",
            state="legacy_guarded",
        )
        session.add_all([batch, task, guard])
        session.commit()
        assert _legacy_proxy(session, datetime(2026, 10, 15).date()) == Decimal("0")


def test_send_admitted_operation_marks_transport_loss_unknown(service_db):
    with service_db() as session:
        operation = prepare_operation(
            session,
            kind="dify_document_create",
            provider="dify",
            owner_type="cleaning_document",
            owner_id="doc-unknown",
            batch_id=None,
            request_fingerprint="u" * 64,
        )

        def fail_send():
            raise TimeoutError("offline transport")

        with pytest.raises(TimeoutError):
            send_admitted_operation(
                session,
                operation,
                daily_limit=Decimal("0"),
                sender=fail_send,
            )
        row = session.scalar(select(CleaningOperation).where(CleaningOperation.id == operation.id))
        assert row.state == "unknown"
        assert row.cost_state == "none"
