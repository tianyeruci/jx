from datetime import datetime, timedelta, timezone

import pytest

from ai_management.cleaning_leases import (
    LeaseLost,
    WorkerLease,
    claim_owner,
    fence_file,
    heartbeat_file,
)
from ai_management.models import CleaningBatch, CleaningFile


def test_file_heartbeat_and_fence_require_current_token(service_db):
    now = datetime(2026, 10, 15, tzinfo=timezone.utc)
    with service_db() as session:
        batch = CleaningBatch(strategy_code="lead_magnet", knowledge_base_code="general")
        row = CleaningFile(
            batch=batch,
            original_filename="x.md",
            storage_filename="x.md",
            extension=".md",
            source_sha256="a" * 64,
            size_bytes=1,
            status="processing",
            lease_token="token-a",
            lease_expires_at=now + timedelta(minutes=1),
        )
        session.add(row)
        session.commit()
        heartbeat_file(session, row.id, "token-a", now=now)
        session.refresh(row)
        assert row.lease_expires_at.replace(tzinfo=timezone.utc) == now + timedelta(minutes=30)
        fence_file(session, row.id, "token-a", now=now)
        with pytest.raises(LeaseLost):
            fence_file(session, row.id, "token-b", now=now)


def test_expired_file_cannot_be_renewed(service_db):
    now = datetime(2026, 10, 15, tzinfo=timezone.utc)
    with service_db() as session:
        batch = CleaningBatch(strategy_code="lead_magnet", knowledge_base_code="general")
        row = CleaningFile(
            batch=batch,
            original_filename="x.md",
            storage_filename="x.md",
            extension=".md",
            source_sha256="b" * 64,
            size_bytes=1,
            status="processing",
            lease_token="token-a",
            lease_expires_at=now - timedelta(seconds=1),
        )
        session.add(row)
        session.commit()
        with pytest.raises(LeaseLost):
            heartbeat_file(session, row.id, "token-a", now=now)


def test_fence_does_not_autoflush_dirty_business_state(service_db):
    now = datetime(2026, 10, 15, tzinfo=timezone.utc)
    with service_db() as session:
        batch = CleaningBatch(strategy_code="lead_magnet", knowledge_base_code="general")
        row = CleaningFile(
            batch=batch,
            original_filename="x.md",
            storage_filename="x.md",
            extension=".md",
            source_sha256="c" * 64,
            size_bytes=1,
            status="processing",
            lease_token="token-a",
            lease_expires_at=now + timedelta(minutes=1),
        )
        session.add(row)
        session.commit()
        row.status = "succeeded"
        fence_file(session, row.id, "token-a", now=now)
        with service_db() as other:
            assert other.get(CleaningFile, row.id).status == "processing"
        session.rollback()


def test_claim_owner_and_successor_token_cannot_be_released_by_old_worker(service_db):
    now = datetime(2026, 10, 15, tzinfo=timezone.utc)
    with service_db() as session:
        batch = CleaningBatch(strategy_code="lead_magnet", knowledge_base_code="general")
        row = CleaningFile(
            batch=batch,
            original_filename="x.md",
            storage_filename="x.md",
            extension=".md",
            source_sha256="d" * 64,
            size_bytes=1,
            status="processing",
        )
        session.add(row)
        session.commit()
        first = claim_owner(
            session, CleaningFile, row.id, {"processing"}, ttl=timedelta(minutes=1), now=now
        )
        with pytest.raises(LeaseLost):
            claim_owner(
                session, CleaningFile, row.id, {"processing"}, ttl=timedelta(minutes=1), now=now
            )
        session.execute(
            CleaningFile.__table__.update()
            .where(CleaningFile.id == row.id)
            .values(lease_expires_at=now - timedelta(seconds=1))
        )
        session.commit()
        successor = claim_owner(
            session, CleaningFile, row.id, {"processing"}, ttl=timedelta(minutes=1), now=now
        )
        assert not WorkerLease(first, service_db).release()
        session.refresh(row)
        current = session.get(CleaningFile, row.id)
        assert current.lease_token == successor.token


def test_bound_commit_rejects_successor_token_and_unbinds(service_db):
    now = datetime(2026, 10, 15, tzinfo=timezone.utc)
    with service_db() as session:
        batch = CleaningBatch(strategy_code="lead_magnet", knowledge_base_code="general")
        row = CleaningFile(
            batch=batch,
            original_filename="x.md",
            storage_filename="x.md",
            extension=".md",
            source_sha256="e" * 64,
            size_bytes=1,
            status="processing",
        )
        session.add(row)
        session.commit()
        handle = claim_owner(
            session, CleaningFile, row.id, {"processing"}, ttl=timedelta(minutes=1), now=now
        )
        lease = WorkerLease(handle, service_db)
        # A successor token makes the bound business flush fail closed.
        session.execute(
            CleaningFile.__table__.update()
            .where(CleaningFile.id == row.id)
            .values(lease_token="successor-token", lease_expires_at=now + timedelta(minutes=1))
        )
        session.commit()
        with lease.bound(session):
            row.status = "succeeded"
            with pytest.raises(LeaseLost):
                session.flush()
            session.rollback()
        session.add(CleaningBatch(strategy_code="lead_magnet", knowledge_base_code="general"))
        session.commit()


def test_bound_terminal_flush_and_commit_reuse_same_fence(service_db):
    now = datetime.now(timezone.utc)
    with service_db() as session:
        batch = CleaningBatch(strategy_code="lead_magnet", knowledge_base_code="general")
        row = CleaningFile(
            batch=batch,
            original_filename="x.md",
            storage_filename="x.md",
            extension=".md",
            source_sha256="f" * 64,
            size_bytes=1,
            status="processing",
        )
        session.add(row)
        session.commit()
        handle = claim_owner(
            session, CleaningFile, row.id, {"processing"}, ttl=timedelta(minutes=1), now=now
        )
        lease = WorkerLease(handle, service_db)
        with lease.bound(session):
            row.status = "succeeded"
            session.flush()
            session.commit()
        session.refresh(row)
        assert row.status == "succeeded"
