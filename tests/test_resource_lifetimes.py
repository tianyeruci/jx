"""Resource lifetime and retry boundaries, exercised against temporary fixtures."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from ai_management.cache import Cache
from ai_management.models import CleaningBatch, CleaningDocument, CleaningFile, CleaningOperation
from ai_management.privacy import load_public_redaction_rules
from ai_management.workers.tasks import maintenance


@pytest.fixture()
def roots(tmp_path, monkeypatch):
    root = tmp_path / "uploads"
    root.mkdir()
    audit = tmp_path / "audit"
    (audit / "model-review").mkdir(parents=True)
    for k, v in dict(
        upload_root=root,
        audit_root=audit,
        failed_file_retention_hours=24,
        cleaning_status_retention_days=7,
        model_review_retention_days=30,
    ).items():
        monkeypatch.setattr(maintenance.settings, k, v)
    return root, audit / "model-review"


def create_file(db, root, state, *, age=9, until=-1, document=True):
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=age)
    b = CleaningBatch(
        status="completed", knowledge_base_code="general", strategy_code="book", updated_at=old
    )
    f = CleaningFile(
        batch=b,
        status=state,
        outcome=state,
        stage="completed",
        original_filename="test.txt",
        storage_filename="source.txt",
        source_sha256="e" * 64,
        size_bytes=3,
        extension=".txt",
        source_expires_at=now + timedelta(days=until) if until is not None else None,
        updated_at=old,
    )
    db.add(b)
    d = None
    if document:
        d = CleaningDocument(
            file=f,
            sequence=1,
            status=state,
            title="fixture",
            dify_document_name="out.txt",
            cleaned_markdown="小" * 16384,
            audit_json={
                "identity_aliases": {"人物名": "匿名人"},
                "forbidden_public_names": ["隐去名"],
                "other": "甲" * 32768,
            },
        )
        db.add(d)
    db.commit()
    path = root / b.id / f.storage_filename
    path.parent.mkdir()
    path.write_bytes(b"row")
    return b, f, d, path


def test_active_review_material_is_not_deleted_or_allowed_to_break_all_expiry(service_db, roots):
    root, folder = roots
    with service_db() as db:
        _, _, d, _ = create_file(db, root, "review_required")
        active_id = d.id
    files = [
        ("active.json", {"entries": [{"document_id": active_id}]}),
        ("done.json", {"entries": [{"document_id": "retired"}]}),
        ("other.json", []),
        ("building.tmp", {"entries": []}),
    ]
    for name, data in files:
        path = folder / name
        path.write_text(json.dumps(data))
        os.utime(path, (1000, 1000))
    report = maintenance._cleanup_model_review_artifacts()
    assert report["deleted"] == 1
    assert {f.name for f in folder.iterdir()} == {"active.json", "other.json", "building.tmp"}


@pytest.mark.parametrize("state", ["review_required", "mixed", "failed", "excluded", "succeeded"])
def test_expiry_removes_exact_source_without_orphaning_status(service_db, roots, state):
    root, _ = roots
    with service_db() as db:
        b, f, d, path = create_file(db, root, state)
        untouched = path.parent / "unrelated.txt"
        untouched.write_bytes(b"unrelated")
        keep = state in {"review_required", "succeeded", "mixed"}
        if state in {"mixed", "succeeded"}:
            d.dify_document_id = "test-remote"
            d.status = "succeeded"
            db.commit()
        bid, fid = b.id, f.id
    maintenance._cleanup_files_and_stale_tasks()
    maintenance._cleanup_files_and_stale_tasks()
    assert not path.exists() and untouched.read_bytes() == b"unrelated"
    with service_db() as db:
        assert (db.get(CleaningBatch, bid) is not None) == keep
        if keep:
            row = db.get(CleaningFile, fid)
            assert row.source_deleted_at is not None and row.dedupe_released_at is None
            if state == "succeeded":
                assert load_public_redaction_rules(db).replacements.get("人物名") == "匿名人"


def test_source_expiry_does_not_drop_open_accounting_or_active_work(service_db, roots):
    root, _ = roots
    with service_db() as db:
        b, _, d, path = create_file(db, root, "failed")
        db.add(
            CleaningOperation(
                operation_key="k1",
                operation_token="one",
                kind="model",
                owner_type="document",
                owner_id=d.id,
                batch_id=b.id,
                state="unknown",
                cost_state="held",
                request_fingerprint="b" * 64,
            )
        )
        active, _, _, other = create_file(db, root, "pending")
        db.commit()
        old = b.id
        working = active.id
    maintenance._cleanup_files_and_stale_tasks()
    assert not path.exists() and other.exists()
    with service_db() as db:
        assert db.get(CleaningBatch, old) is not None
        assert db.get(CleaningBatch, working) is not None


def test_existing_expiry_date_wins_over_legacy_24_hours(service_db, roots):
    root, _ = roots
    with service_db() as db:
        _, _, _, modern = create_file(db, root, "failed", age=2, until=2)
        _, _, _, legacy = create_file(db, root, "failed", age=2, until=None)
    maintenance._cleanup_files_and_stale_tasks()
    assert modern.exists()
    assert not legacy.exists()


def test_temporary_cache_sweeps_expired_values_without_reading_each_old_key(monkeypatch):
    from ai_management import cache as module

    client = Cache()
    client._client = False
    clock = Mock(return_value=1000.0)
    monkeypatch.setattr(module, "time", Mock(time=clock))
    client.set_json("permanent", {"value": 1})
    for i in range(100):
        client.set_json("expiring-" + str(i), {}, ttl=15)
    clock.return_value = 1300.0
    client.set_json("fresh", {"value": 2}, ttl=60)
    assert not any(k.startswith("expiring-") for k in client._memory)
    assert client.get_json("permanent") == {"value": 1}
    assert client.get_json("fresh") == {"value": 2}


def test_cache_fallback_bounds_volatile_items_without_evicting_locks_or_durable_state():
    client = Cache()
    client._client = False
    client.set_json("permanent", {"value": 1})
    with client.lock("active-lock", ttl=50) as lock:
        assert lock
        for i in range(5000):
            client.set_json("transient-" + str(i), {"n": i}, ttl=300)
        assert len(client._memory) < 5000
        assert client.get_json("permanent") == {"value": 1}
        assert "active-lock" in client._memory


def test_privacy_load_projects_names_and_alias_fields_only(service_db, roots):
    root, _ = roots
    with service_db() as db:
        create_file(db, root, "succeeded")
        statements = []

        def watch(conn, cursor, statement, *args):
            statements.append(statement.lower())

        event.listen(db.bind, "before_cursor_execute", watch)
        try:
            items = load_public_redaction_rules(db).replacements
        finally:
            event.remove(db.bind, "before_cursor_execute", watch)
    assert items.get("隐去名") == "匿名主体"
    assert items.get("人物名") == "匿名人"
    assert "test.txt" in items and "out.txt" in items
    assert all("cleaned_markdown" not in sql for sql in statements)


@pytest.mark.parametrize("attempts", [1, 2])
def test_lost_worker_requeues_once_then_fails_closed(service_db, roots, monkeypatch, attempts):
    root, _ = roots
    work = Mock()
    monkeypatch.setattr(maintenance.process_cleaning_file, "apply_async", work)
    with service_db() as db:
        b, f, _, _ = create_file(db, root, "processing", age=0, until=7, document=False)
        b.status = "processing"
        f.attempts = attempts
        f.stage = "cleaning"
        f.lease_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        f.lease_token = "old"
        db.commit()
        fid = f.id
    maintenance._cleanup_files_and_stale_tasks()
    maintenance._cleanup_files_and_stale_tasks()
    assert work.call_count == int(attempts == 1)
    with service_db() as db:
        row = db.get(CleaningFile, fid)
        assert row.status == ("pending" if attempts == 1 else "failed")
        assert row.lease_token is None and row.lease_expires_at is None


def test_held_review_writer_and_unrelated_file_survive_quota(service_db, roots, monkeypatch):
    from hashlib import sha256

    _, folder = roots
    current = folder / "building.json"
    other = folder / "foreign.json"
    for p, rows in [(current, {"entries": [{"document_id": "new"}]}), (other, {"notes": []})]:
        p.write_text(json.dumps(rows))
        os.utime(p, (1000, 1000))
    monkeypatch.setattr(maintenance.settings, "model_review_max_bytes", 1)
    with maintenance.cache.lock(
        "ai:model-review-artifact:" + sha256(str(current).encode()).hexdigest()
    ) as acquired:
        assert acquired
        assert maintenance._cleanup_model_review_artifacts()["deleted"] == 0
        assert current.exists() and other.exists()
    assert maintenance._cleanup_model_review_artifacts()["deleted"] == 1
    assert not current.exists() and other.exists()


@pytest.mark.parametrize("mode", ["shard", "lease", "source_pending", "model_pending"])
def test_retention_keeps_exact_owner_until_every_child_is_settled(service_db, roots, mode):
    from ai_management.models import DifyPublicationShard, ModelCleaningTask

    root, _ = roots
    with service_db() as db:
        b, f, _, path = create_file(db, root, "failed", until=5 if mode == "source_pending" else -1)
        if mode == "lease":
            f.lease_token = "running"
            f.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=4)
        if mode == "shard":
            db.add(
                DifyPublicationShard(
                    file_id=f.id,
                    shard_index=1,
                    status="succeeded",
                    content_sha256="0" * 64,
                    markdown="article",
                    dify_document_id="remote",
                )
            )
        if mode == "model_pending":
            db.add(
                ModelCleaningTask(
                    batch_id=b.id,
                    status="pending",
                    mode="realtime",
                    prompt_version="test",
                    candidate_fingerprint="0" * 64,
                )
            )
        db.commit()
        bid = b.id
    maintenance._cleanup_files_and_stale_tasks()
    with service_db() as db:
        assert db.get(CleaningBatch, bid)
    if mode in {"lease", "source_pending"}:
        assert path.exists()


def test_retry_after_real_redis_write_does_not_resurrect_an_old_snapshot():
    client = Cache()
    client._client = False
    client.set_json("volatile", {"v": 1}, ttl=600)
    client.atomic_json_swap("durable", {"v": 1})
    redis = Mock()
    client._client = redis
    client.set_json("volatile", {"v": 2}, ttl=600)
    client.atomic_json_swap("durable", {"v": 2})
    assert "durable" not in client._pending_redis_sync
    assert "volatile" not in client._memory and "durable" not in client._memory


@pytest.mark.parametrize(
    "cleanup", ["pending_retry", "not_started", "manual_intervention_required", "completed"]
)
def test_existing_external_work_survives_status_expiry(service_db, roots, cleanup):
    from ai_management.models import ModelCleaningTask

    root, _ = roots
    with service_db() as db:
        batch, _, _, _ = create_file(db, root, "failed")
        task = ModelCleaningTask(
            batch_id=batch.id,
            mode="batch",
            prompt_version="test",
            candidate_fingerprint="x" * 64,
            status="failed",
            provider_input_file_ids=["remote"],
            cleanup_status=cleanup,
        )
        db.add(task)
        db.commit()
        task_id = task.id
    maintenance._cleanup_files_and_stale_tasks()
    with service_db() as db:
        assert bool(db.get(ModelCleaningTask, task_id)) == (cleanup != "completed")


@pytest.mark.parametrize("state", ["failed", "cancelled", "completed"])
@pytest.mark.parametrize("error", ["none", "file", "second_running"])
def test_cleanup_retries_settle_exact_model_owner_without_repeating_success(
    service_db, roots, monkeypatch, state, error
):
    from sqlalchemy import select

    from ai_management.models import ExternalDeletionTask, ModelCleaningTask

    root, _ = roots
    task_calls = []
    file_calls = []

    class Simulated:
        def __init__(self, **kwargs):
            pass

        def cancel_batch(self, key):
            task_calls.append(key)
            if key == "second" and error == "second_running" and task_calls.count("second") == 1:
                return {"status": "cancelling"}
            return {"status": "cancelled"}

        def delete_file(self, key):
            file_calls.append(key)
            if error == "file" and file_calls.count(key) == 1:
                raise ConnectionError("unavailable")

        def close(self):
            pass

    monkeypatch.setattr(maintenance, "BailianClient", Simulated)
    with service_db() as db:
        batch, _, _, _ = create_file(db, root, "failed")
        task = ModelCleaningTask(
            batch_id=batch.id,
            mode="batch",
            prompt_version="test",
            candidate_fingerprint="x" * 64,
            status=state,
            provider_input_file_ids=["shared-input"],
            provider_batch_ids=["first", "second"] if error == "second_running" else ["first"],
            provider_batch_id="first",
            cleanup_status="pending_retry",
        )
        db.add(task)
        db.commit()
        task_id = task.id
    for _ in range(5):
        maintenance._retry_external_deletions()
        with service_db() as db:
            owner = db.get(ModelCleaningTask, task_id)
            remaining = list(db.scalars(select(ExternalDeletionTask)))
            if remaining:
                assert owner.cleanup_status != "completed"
            if error == "second_running" and task_calls.count("second") == 1:
                assert file_calls == []
            for row in remaining:
                row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
    assert task_calls.count("first") == 1
    assert task_calls.count("second") == (2 if error == "second_running" else 0)
    assert file_calls == ["shared-input"] * (2 if error == "file" else 1)
    with service_db() as db:
        assert db.get(ModelCleaningTask, task_id).cleanup_status == "completed"
        assert db.scalar(select(ExternalDeletionTask)) is None


def test_postgres_rule_revision_changes_when_either_row_changes(service_db, roots):
    from ai_management import privacy
    from ai_management.db import engine

    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row-version checks run in the isolated server suite")
    reads = []

    def observe(conn, cursor, statement, *args):
        if "audit_json" in statement:
            reads.append(1)

    root, _ = roots
    with service_db() as db:
        _, f, d, _ = create_file(db, root, "succeeded")
        event.listen(db.bind, "before_cursor_execute", observe)
        try:

            def rules():
                return privacy.load_public_redaction_rules(db).replacements

            assert rules().get("人物名") == "匿名人"
            assert "test.txt" in rules()
            assert len(reads) == 1
            with service_db() as other:
                edit = other.get(CleaningDocument, d.id)
                edit.audit_json = {"identity_aliases": {"更新名": "匿名名"}}
                other.commit()
            assert "人物名" not in rules() and rules()["更新名"] == "匿名名"
            f.original_filename = "new.txt"
            db.commit()
            assert "new.txt" in rules() and "test.txt" not in rules()
            d.status = "excluded"
            db.commit()
            assert not rules()
            d.status = "succeeded"
            db.commit()
            assert "更新名" in rules()
            db.delete(d)
            db.commit()
            assert not rules()
        finally:
            event.remove(db.bind, "before_cursor_execute", observe)


def test_postgres_reuses_a_burst_without_raising_connection_ceiling():
    from contextlib import ExitStack

    from sqlalchemy import text

    from ai_management.db import engine

    if engine.dialect.name != "postgresql":
        pytest.skip("Requires disposable PostgreSQL")

    def backends():
        with ExitStack() as stack:
            connections = [stack.enter_context(engine.connect()) for _ in range(15)]
            return {
                connection.scalar(text("select pg_backend_pid()")) for connection in connections
            }

    burst = backends()
    assert len(burst) == 15
    assert engine.pool.checkedout() == 0
    assert backends() == burst
    assert engine.pool.size() + engine.pool._max_overflow == 15
