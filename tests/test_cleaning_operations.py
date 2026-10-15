from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm.attributes import flag_modified

from ai_management.cleaning_operations import (
    LegacyReconciliationRequired,
    _advisory_lock,
    _legacy_proxy,
    admit_operation,
    adopt_dify_operation,
    conservative_cost,
    mark_business_applied,
    mark_response_lost,
    mark_succeeded,
    prepare_operation,
    send_admitted_operation,
)
from ai_management.model_cleaning import build_model_request_body
from ai_management.models import CleaningBatch, CleaningOperation, ModelCleaningTask
from ai_management.operation_cli import apply_operation_action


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


def test_provider_result_callback_commits_outside_business_session(service_db):
    """Provider outcome survives a later business-session rollback."""

    from ai_management.workers.tasks.model_cleaning import _operation_callback

    with service_db() as session:
        operation = prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-callback",
            batch_id="batch-callback",
            request_fingerprint="c" * 64,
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
        admit_operation(session, operation, daily_limit=Decimal("10"))
        session.commit()
        operation_id = operation.id
        operation_token = operation.operation_token

    _operation_callback(
        operation,
        lambda callback_session, current: mark_succeeded(
            callback_session,
            current,
            actual_cost=Decimal("0.003"),
        ),
    )

    with service_db() as session:
        row = session.get(CleaningOperation, operation_id)
        assert row.operation_token == operation_token
        assert row.state == "succeeded"
        assert row.actual_cost == Decimal("0.003")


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
            input_token_ceiling=100,
            output_token_ceiling=100,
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
        assert mark_succeeded(
            session, operation, provider_resource_id="remote-1", actual_cost=Decimal("0.25")
        )
        assert not mark_response_lost(session, operation, error_code="OLD")
        assert not mark_succeeded(
            session, operation, provider_resource_id="remote-2", actual_cost=Decimal("0.50")
        )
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
        with pytest.raises(ValueError, match="服务端快照"):
            prepare_operation(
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
        # A response-lost operation keeps its full reservation until exact
        # reconciliation; transport failure cannot prove that no charge ran.
        assert row.cost_state == "held"


def test_dify_unknown_adopts_only_a_unique_marker_match(service_db):
    class Client:
        def __init__(self, items):
            self.items = items

        def iter_documents(self, **_kwargs):
            yield from self.items

    with service_db() as session:
        operation = prepare_operation(
            session,
            kind="dify_document_create",
            provider="dify",
            owner_type="cleaning_document",
            owner_id="doc-adopt",
            batch_id=None,
            request_fingerprint="a" * 64,
            provider_marker="b" * 32,
        )
        assert mark_response_lost(session, operation, error_code="TRANSPORT_UNKNOWN") is False
        # A prepared operation cannot be adopted; the helper is intentionally
        # restricted to the response-lost state.
        session.execute(
            update(CleaningOperation)
            .where(CleaningOperation.id == operation.id)
            .values(state="unknown")
        )
        session.flush()
        session.refresh(operation)
        assert (
            adopt_dify_operation(
                session, operation, Client([{"id": "remote-1", "name": "x__op-" + "b" * 32}])
            )
            == "remote-1"
        )
        assert operation.state == "succeeded"
        assert not adopt_dify_operation(
            session,
            operation,
            Client([{"id": "remote-2", "name": "x__op-" + "b" * 32}]),
        )


def test_dify_unknown_does_not_choose_multiple_matches(service_db):
    class Client:
        def iter_documents(self, **_kwargs):
            yield {"id": "remote-1", "name": "x__op-" + "c" * 32}
            yield {"id": "remote-2", "name": "y__op-" + "c" * 32}

    with service_db() as session:
        operation = prepare_operation(
            session,
            kind="dify_document_create",
            provider="dify",
            owner_type="cleaning_document",
            owner_id="doc-multi",
            batch_id=None,
            request_fingerprint="d" * 64,
            provider_marker="c" * 32,
        )
        session.execute(
            update(CleaningOperation)
            .where(CleaningOperation.id == operation.id)
            .values(state="unknown")
        )
        session.flush()
        session.refresh(operation)
        assert adopt_dify_operation(session, operation, Client()) is None
        session.refresh(operation)
        assert operation.state == "unknown"


def test_business_applied_is_idempotent_and_fenced(service_db):
    with service_db() as session:
        operation = prepare_operation(
            session,
            kind="dify_document_create",
            provider="dify",
            owner_type="cleaning_document",
            owner_id="doc-business",
            batch_id=None,
            request_fingerprint="e" * 64,
        )
        session.execute(
            update(CleaningOperation)
            .where(CleaningOperation.id == operation.id)
            .values(state="succeeded")
        )
        session.flush()
        session.refresh(operation)
        assert mark_business_applied(session, operation)
        assert not mark_business_applied(session, operation)


def test_prepared_refresh_preserves_non_cny_snapshot_when_prices_are_omitted(service_db):
    with service_db() as session:
        prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-price-preserve",
            batch_id=None,
            request_fingerprint="p" * 64,
            price_model="qwen-plus",
            price_mode="realtime",
            price_currency="USD",
            input_price_per_million=Decimal("1.25"),
            output_price_per_million=Decimal("2.50"),
            price_version="usd-v1",
            price_effective_date="2026-01-01",
            price_valid_until="2026-12-31",
            input_token_ceiling=100,
            output_token_ceiling=200,
        )
        session.commit()
        refreshed = prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-price-preserve",
            batch_id=None,
            request_fingerprint="p" * 64,
        )
        assert refreshed.price_currency == "USD"
        assert refreshed.price_version == "usd-v1"
        assert refreshed.input_price_per_million == Decimal("1.25000000")
        assert refreshed.input_token_ceiling == 100


def test_prepared_refresh_free_upload_accepts_token_ceilings_without_paid_price(service_db):
    with service_db() as session:
        prepare_operation(
            session,
            kind="bailian_file_upload",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-free-refresh",
            batch_id=None,
            request_fingerprint="u" * 64,
        )
        session.commit()
        refreshed = prepare_operation(
            session,
            kind="bailian_file_upload",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-free-refresh",
            batch_id=None,
            request_fingerprint="u" * 64,
            input_token_ceiling=321,
            output_token_ceiling=654,
        )
        assert refreshed.input_token_ceiling == 321
        assert refreshed.output_token_ceiling == 654


def test_operation_cli_requires_explicit_absence_then_authorizes_next_generation(service_db):
    with service_db() as session:
        guard = CleaningOperation(
            operation_key="z" * 64,
            operation_token="guard-cli-token",
            kind="legacy_owner_guard",
            owner_type="model_task",
            owner_id="task-cli",
            request_fingerprint="f" * 64,
            state="legacy_guarded",
            resolution="legacy_unreconciled",
        )
        session.add(guard)
        session.commit()
        preview = apply_operation_action(
            session, guard.id, action="manual-absent", evidence="evidence-123", apply=False
        )
        assert preview["dry_run"] is True
        applied = apply_operation_action(
            session, guard.id, action="manual-absent", evidence="evidence-123", apply=True
        )
        assert applied["resolution"] == "manual_verified_absent"
        authorized = apply_operation_action(
            session,
            guard.id,
            action="authorize-next-generation",
            evidence="second-evidence-123",
            apply=True,
            generation=1,
            manifest=[
                {
                    "kind": "bailian_realtime_call",
                    "request_fingerprint": "1" * 64,
                    "ordinal": 0,
                    "provider_marker": "realtime:task-cli:0:0",
                }
            ],
        )
        assert authorized["authorized_generation"] == 1
        session.commit()
        operation = prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-cli",
            batch_id=None,
            request_fingerprint="1" * 64,
            generation=1,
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
        assert operation.generation == 1
        assert operation.state == "prepared"


def test_operation_cli_never_marks_paid_success_as_absent(service_db):
    with service_db() as session:
        operation = prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id="task-paid",
            batch_id=None,
            request_fingerprint="2" * 64,
            price_model="qwen-plus",
            price_mode="realtime",
            price_version="v1",
            price_effective_date="2026-01-01",
            price_valid_until="2026-12-31",
            input_price_per_million=Decimal("1"),
            output_price_per_million=Decimal("1"),
        )
        session.execute(
            update(CleaningOperation)
            .where(CleaningOperation.id == operation.id)
            .values(state="succeeded", cost_state="settled", actual_cost=Decimal("1"))
        )
        session.refresh(operation)
        with pytest.raises(ValueError, match="unknown 或 legacy"):
            apply_operation_action(
                session, operation.id, action="manual-absent", evidence="evidence-123", apply=True
            )


def test_operation_cli_manifest_conflict_rolls_back_the_whole_generation(service_db):
    with service_db() as session:
        operation = CleaningOperation(
            operation_key="m" * 64,
            operation_token="manifest-owner-token",
            kind="legacy_owner_guard",
            owner_type="model_task",
            owner_id="task-manifest-atomic",
            request_fingerprint="f" * 64,
            state="legacy_guarded",
            resolution="manual_verified_absent",
        )
        session.add(operation)
        session.commit()
        manifest = [
            {
                "kind": "bailian_realtime_call",
                "request_fingerprint": "a" * 64,
                "ordinal": 0,
                "provider_marker": "marker-a",
            },
            {
                "kind": "bailian_realtime_call",
                "request_fingerprint": "b" * 64,
                "ordinal": 1,
                "provider_marker": "marker-b",
            },
        ]
        apply_operation_action(
            session,
            operation.id,
            action="authorize-next-generation",
            evidence="manifest-evidence",
            apply=True,
            generation=1,
            manifest=manifest,
        )
        session.commit()
        with pytest.raises(ValueError, match="manifest 不一致"):
            apply_operation_action(
                session,
                operation.id,
                action="authorize-next-generation",
                evidence="manifest-evidence-2",
                apply=True,
                generation=1,
                manifest=[
                    manifest[0],
                    {**manifest[1], "provider_marker": "changed-marker"},
                ],
            )
        session.rollback()
        assert (
            session.scalar(
                select(CleaningOperation).where(
                    CleaningOperation.owner_id == operation.owner_id,
                    CleaningOperation.generation == 1,
                    CleaningOperation.provider_marker == "changed-marker",
                )
            )
            is None
        )


@pytest.mark.parametrize(
    "phase, source_generation, source_variant",
    [
        ("initial", 0, None),
        ("repair", 1, None),
        ("initial", 0, "wrongphase"),
        ("repair", 1, "wrongphase"),
        ("initial", 0, "extratext"),
        ("repair", 1, "extratext"),
        ("initial", 0, "nonhex"),
        ("repair", 1, "nonhex"),
        ("initial", 0, "badkind"),
        ("repair", 1, "badkind"),
    ],
)
def test_operation_cli_batch_manifest_authorizes_exact_two_file_phase(
    service_db, phase, source_generation, source_variant
):
    with service_db() as session:
        batch = CleaningBatch(strategy_code="zsxq_post", knowledge_base_code="general")
        session.add(batch)
        session.flush()
        task = ModelCleaningTask(
            batch_id=batch.id,
            mode="batch",
            model="qwen-plus",
            prompt_version="test-v1",
            status="batch_running",
            candidate_fingerprint="t" * 64,
            candidate_count=2,
            result_counts={},
        )
        fingerprints = ["a" * 64, "b" * 64]
        map_name = "batch_artifacts" if phase == "initial" else "repair_batch_artifacts"
        task.result_counts = {
            map_name: {
                str(ordinal): {
                    "ordinal": ordinal,
                    "fingerprint": fingerprint,
                    "request_count": 1,
                    "input_token_ceiling": 100,
                    "output_token_ceiling": 200,
                }
                for ordinal, fingerprint in enumerate(fingerprints)
            },
            f"{map_name}_complete": True,
            "batch_artifact_count" if phase == "initial" else "repair_batch_artifact_count": 2,
        }
        session.add(task)
        session.flush()
        source_prefix = "batch-create:" if phase == "initial" else "repair-create:"
        source_fingerprint = "g" * 64 if source_variant == "nonhex" else fingerprints[0]
        source_marker = source_prefix + source_fingerprint[:32]
        if source_variant == "wrongphase":
            source_marker = (
                "repair-create:" if phase == "initial" else "batch-create:"
            ) + source_fingerprint[:32]
        elif source_variant == "extratext":
            source_marker += ":extra"
        source = CleaningOperation(
            operation_key=("s" if phase == "initial" else "r") * 64,
            operation_token="source-token",
            kind=(
                "bailian_realtime_call" if source_variant == "badkind" else "bailian_batch_create"
            ),
            provider="bailian",
            owner_type="model_task",
            owner_id=task.id,
            batch_id=batch.id,
            generation=source_generation,
            ordinal=0,
            request_fingerprint=source_fingerprint,
            provider_marker=source_marker,
            state="settled_absent",
            resolution="manual_verified_absent",
            reconciliation_evidence_sha256="e" * 64,
        )
        session.add(source)
        session.commit()
        manifest = [
            {
                "kind": kind,
                "request_fingerprint": fingerprint,
                "ordinal": ordinal,
                "provider_marker": (
                    ("batch-" if phase == "initial" else "repair-")
                    + ("upload:" if kind == "bailian_file_upload" else "create:")
                    + fingerprint[:32]
                ),
            }
            for ordinal, fingerprint in enumerate(fingerprints)
            for kind in ("bailian_file_upload", "bailian_batch_create")
        ]
        if source_variant is not None:
            with pytest.raises(ValueError):
                apply_operation_action(
                    session,
                    source.id,
                    action="authorize-next-generation",
                    evidence="invalid-source-manifest-evidence",
                    apply=True,
                    generation=source_generation + 1,
                    manifest=manifest,
                )
            session.rollback()
            assert (
                session.scalar(
                    select(CleaningOperation.id).where(
                        CleaningOperation.owner_id == task.id,
                        CleaningOperation.generation == source_generation + 1,
                    )
                )
                is None
            )
            return
        result = apply_operation_action(
            session,
            source.id,
            action="authorize-next-generation",
            evidence="exact-batch-manifest-evidence",
            apply=True,
            generation=source_generation + 1,
            manifest=manifest,
        )
        session.commit()
        assert result["authorized_generation"] == source_generation + 1
        tickets = list(
            session.scalars(
                select(CleaningOperation).where(
                    CleaningOperation.owner_id == task.id,
                    CleaningOperation.generation == source_generation + 1,
                )
            )
        )
        assert len(tickets) == 4
        assert all(ticket.state == "prepared" for ticket in tickets)


@pytest.mark.parametrize(
    "case",
    [
        "wrongphase",
        "extratext",
        "nonhex",
        "boolcount",
        "boolceilings",
        "boolartifactcount",
        "zero_key_alias",
        "missing_descriptor",
    ],
)
def test_operation_cli_batch_manifest_rejects_invalid_artifact_without_partial_tickets(
    service_db, case
):
    with service_db() as session:
        batch = CleaningBatch(strategy_code="zsxq_post", knowledge_base_code="general")
        session.add(batch)
        session.flush()
        task = ModelCleaningTask(
            batch_id=batch.id,
            mode="batch",
            model="qwen-plus",
            prompt_version="test-v1",
            status="batch_running",
            candidate_fingerprint="t" * 64,
            candidate_count=2,
            result_counts={
                "batch_artifacts": {
                    "0": {
                        "ordinal": 0,
                        "fingerprint": "a" * 64,
                        "request_count": 1,
                        "input_token_ceiling": 100,
                        "output_token_ceiling": 200,
                    },
                    "1": {
                        "ordinal": 1,
                        "fingerprint": "b" * 64,
                        "request_count": 1,
                        "input_token_ceiling": 100,
                        "output_token_ceiling": 200,
                    },
                },
                "batch_artifacts_complete": True,
                "batch_artifact_count": 2,
            },
        )
        session.add(task)
        session.flush()
        source = CleaningOperation(
            operation_key="q" * 64,
            operation_token="source-invalid-token",
            kind="bailian_batch_create",
            provider="bailian",
            owner_type="model_task",
            owner_id=task.id,
            batch_id=batch.id,
            generation=0,
            ordinal=0,
            request_fingerprint="a" * 64,
            provider_marker="batch-create:" + "a" * 32,
            state="settled_absent",
            resolution="manual_verified_absent",
            reconciliation_evidence_sha256="e" * 64,
        )
        session.add(source)
        session.commit()
        manifest = [
            {
                "kind": kind,
                "request_fingerprint": fingerprint,
                "ordinal": ordinal,
                "provider_marker": "batch-"
                + ("upload:" if kind == "bailian_file_upload" else "create:")
                + fingerprint[:32],
            }
            for ordinal, fingerprint in enumerate(("a" * 64, "b" * 64))
            for kind in ("bailian_file_upload", "bailian_batch_create")
        ]
        if case == "wrongphase":
            manifest[0]["provider_marker"] = "repair-upload:" + "a" * 32
        elif case == "extratext":
            manifest[0]["provider_marker"] += ":extra"
        elif case == "nonhex":
            task.result_counts["batch_artifacts"]["0"]["fingerprint"] = "g" * 64
        elif case == "boolcount":
            task.result_counts["batch_artifacts"]["0"]["request_count"] = True
        elif case == "boolceilings":
            task.result_counts["batch_artifacts"]["0"]["input_token_ceiling"] = True
        elif case == "boolartifactcount":
            task.result_counts["batch_artifact_count"] = True
        elif case == "zero_key_alias":
            descriptor = task.result_counts["batch_artifacts"].pop("0")
            task.result_counts["batch_artifacts"]["00"] = descriptor
        elif case == "missing_descriptor":
            task.result_counts["batch_artifacts"].pop("1")
            task.result_counts["batch_artifact_count"] = 1
        if case in {
            "nonhex",
            "boolcount",
            "boolceilings",
            "boolartifactcount",
            "zero_key_alias",
            "missing_descriptor",
        }:
            flag_modified(task, "result_counts")
        session.commit()
        with pytest.raises(ValueError):
            apply_operation_action(
                session,
                source.id,
                action="authorize-next-generation",
                evidence="invalid-batch-manifest-evidence",
                apply=True,
                generation=1,
                manifest=manifest,
            )
        session.rollback()
        assert (
            session.scalar(
                select(CleaningOperation.id).where(
                    CleaningOperation.owner_id == task.id,
                    CleaningOperation.generation == 1,
                )
            )
            is None
        )


def test_legacy_worker_ticket_requires_exact_marker(service_db):
    with service_db() as session:
        guard = CleaningOperation(
            operation_key="n" * 64,
            operation_token="legacy-marker-token",
            kind="legacy_owner_guard",
            owner_type="model_task",
            owner_id="task-marker",
            request_fingerprint="f" * 64,
            state="legacy_guarded",
            resolution="manual_verified_absent",
        )
        session.add(guard)
        session.commit()
        apply_operation_action(
            session,
            guard.id,
            action="authorize-next-generation",
            evidence="marker-evidence",
            apply=True,
            generation=1,
            manifest=[
                {
                    "kind": "bailian_realtime_call",
                    "request_fingerprint": "c" * 64,
                    "ordinal": 0,
                    "provider_marker": "expected-marker",
                }
            ],
        )
        with pytest.raises(LegacyReconciliationRequired, match="SCOPE_MISMATCH"):
            prepare_operation(
                session,
                kind="bailian_realtime_call",
                provider="bailian",
                owner_type="model_task",
                owner_id=guard.owner_id,
                batch_id=None,
                request_fingerprint="c" * 64,
                provider_marker="altered-marker",
            )


def test_cli_ticket_worker_seam_admits_and_sends_only_once(service_db):
    sends: list[str] = []
    with service_db() as session:
        source = CleaningOperation(
            operation_key="p" * 64,
            operation_token="send-once-source",
            kind="bailian_realtime_call",
            owner_type="model_task",
            owner_id="task-send-once",
            request_fingerprint="f" * 64,
            state="settled_absent",
            cost_state="released",
            resolution="manual_verified_absent",
            reconciliation_evidence_sha256="e" * 64,
        )
        session.add(source)
        session.commit()
        apply_operation_action(
            session,
            source.id,
            action="authorize-next-generation",
            evidence="send-once-evidence",
            apply=True,
            generation=1,
            manifest=[
                {
                    "kind": "bailian_realtime_call",
                    "request_fingerprint": "1" * 64,
                    "ordinal": 0,
                    "provider_marker": "send-once-marker",
                }
            ],
        )
        ticket = prepare_operation(
            session,
            kind="bailian_realtime_call",
            provider="bailian",
            owner_type="model_task",
            owner_id=source.owner_id,
            batch_id=None,
            request_fingerprint="1" * 64,
            provider_marker="send-once-marker",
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
        result = send_admitted_operation(
            session,
            ticket,
            daily_limit=Decimal("10"),
            sender=lambda: sends.append("sent") or "ok",
            on_success=lambda value: mark_succeeded(session, ticket),
        )
        assert result == "ok"
        session.refresh(ticket)
        assert ticket.state == "succeeded"
        assert sends == ["sent"]
        assert (
            send_admitted_operation(
                session,
                ticket,
                daily_limit=Decimal("10"),
                sender=lambda: sends.append("duplicate") or "bad",
            )
            is None
        )
        assert sends == ["sent"]


def test_settled_absent_worker_cannot_bypass_ticket_with_new_fingerprint(service_db):
    with service_db() as session:
        source = CleaningOperation(
            operation_key="q" * 64,
            operation_token="settled-source-token",
            kind="bailian_realtime_call",
            owner_type="model_task",
            owner_id="task-settled-source",
            request_fingerprint="f" * 64,
            state="settled_absent",
            cost_state="released",
            resolution="manual_verified_absent",
        )
        session.add(source)
        session.commit()
        with pytest.raises(LegacyReconciliationRequired, match="EXACT_PREPARED"):
            prepare_operation(
                session,
                kind="bailian_realtime_call",
                provider="bailian",
                owner_type="model_task",
                owner_id=source.owner_id,
                batch_id=None,
                request_fingerprint="changed" * 10 + "12",
            )
