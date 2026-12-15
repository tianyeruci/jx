"""Receipt and cancellation races against a synthetic Batch transport."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from ai_management import model_cleaning as models_api
from ai_management.api.routers import knowledge_admin
from ai_management.models import (
    CleaningBatch,
    CleaningDocument,
    CleaningFile,
    CleaningOperation,
    ExternalDeletionTask,
    ModelCleaningTask,
)
from ai_management.workers.tasks import maintenance
from ai_management.workers.tasks import model_cleaning as worker


class Restart(BaseException):
    """Simulate loss of the submitter, outside the normal retry handler."""


class BatchProbe:
    def __init__(self, sessions, monkeypatch, n=1):
        self.sessions = sessions
        self.events = []
        self.queued = []
        self.timing = ""
        self.receipt = {"status": "cancelled"}
        self.action = None
        self.results = {}
        self.errors = {}
        self.lines = []
        self.totals = {}
        for name, value in [
            ("cleaning_price_version", "fixture"),
            ("cleaning_price_effective_date", "2026-01-01"),
            ("cleaning_price_valid_until", "2099-01-01"),
            ("cleaning_input_price_per_million", 1),
            ("cleaning_output_price_per_million", 1),
        ]:
            monkeypatch.setattr(worker.settings, name, value)
        monkeypatch.setattr(knowledge_admin, "_dataset_id", lambda _: "fixture")
        monkeypatch.setattr(worker, "_client", lambda: self)
        monkeypatch.setattr(models_api, "BailianClient", lambda **_: self)
        monkeypatch.setattr(maintenance, "BailianClient", lambda **_: self)
        monkeypatch.setattr(
            worker.poll_batch_model_task, "apply_async", lambda **kw: self.queued.append(kw)
        )

        with sessions() as db:
            b = CleaningBatch(
                strategy_code="zsxq_post",
                knowledge_base_code="general",
                upload_mode="cleaned",
                status="awaiting_model_approval",
            )
            f = CleaningFile(
                batch=b,
                original_filename="fixture.md",
                storage_filename="fixture.md",
                extension=".md",
                source_sha256="a" * 64,
                size_bytes=10,
                status="awaiting_model",
                outcome="processing",
                stage="awaiting_model",
            )
            db.add(b)
            db.add(f)
            db.flush()
            docs = []
            for i in range(n):
                doc = CleaningDocument(
                    file_id=f.id,
                    sequence=i + 1,
                    title="回执测试",
                    dify_document_name=f"fixture-{i}.md",
                    document_key=f"fixture-{i}",
                    status="awaiting_model",
                    stage="model_queued",
                    content_sha256=f"{i + 1:064x}",
                    metadata_json={"record_type": "article"},
                    chunking_json={},
                    audit_json={"model_blocks": {"b0001": f"合成内容{i}。"}},
                    warnings_json=[],
                    cleaned_markdown=f"合成内容{i}。",
                )
                docs.append(doc)
                db.add(doc)
            db.flush()
            fingerprint = worker._candidate_fingerprint(docs, "test-v1")
            t = ModelCleaningTask(
                batch_id=b.id,
                mode="batch",
                model="qwen-plus",
                prompt_version="test-v1",
                status="approved",
                candidate_fingerprint=fingerprint,
                approval_fingerprint=fingerprint,
                candidate_count=n,
                estimated_input_tokens=100 * n,
                estimated_output_tokens=100 * n,
            )
            db.add(t)
            db.commit()
            self.tid, self.bid = t.id, b.id

    def allow_realtime(self, monkeypatch):
        # The two price windows are independent. Keep both transports synthetic.
        for k in (
            "price_version",
            "price_effective_date",
            "price_valid_until",
            "input_price_per_million",
            "output_price_per_million",
        ):
            monkeypatch.setattr(
                worker.settings, "cleaning_realtime_" + k, getattr(worker.settings, "cleaning_" + k)
            )
        monkeypatch.setattr(worker.model_rate_limiter, "acquire", lambda **kwargs: 0)

        def answer(*args, **kwargs):
            self.run_during("chat")
            return {}, {"input_tokens": 3, "output_tokens": 1, "usage_complete": True}

        monkeypatch.setattr(self, "chat_json", answer, raising=False)

    def cancel(self):
        with self.sessions() as db:
            result = knowledge_admin.cancel_model_task("general", self.bid, self.tid, db)
            assert result["status"] == "cancelled"

    def run_during(self, key):
        if self.timing == key:
            if self.action:
                self.action()
            else:
                self.cancel()

    def upload_batch_path(self, path):
        self.events.append("upload")
        self.lines.append(
            [
                json.loads(line)["custom_id"]
                for line in Path(path).read_bytes().splitlines()
                if line.strip()
            ]
        )
        self.run_during("upload")
        return f"file-{len(self.lines)}"

    def create_batch(self, file_id):
        self.events.append("create")
        number = file_id.split("-")[-1]
        self.run_during("create")
        return "batch-" + number

    def get_batch(self, batch):
        result = {
            "status": "completed",
            "output_file_id": batch + "-output",
            "request_counts": {
                "total": self.totals[batch],
                "completed": self.totals[batch],
                "failed": 0,
            },
        }
        if batch in self.errors:
            result["error_file_id"] = batch + "-error"
        return result

    def get_file_content(self, key):
        if key.endswith("-output"):
            return self.results[key.removesuffix("-output")]
        return self.errors[key.removesuffix("-error")]

    def cancel_batch(self, batch):
        self.events.append("cancel:" + batch)
        return self.receipt

    def delete_file(self, key):
        self.events.append("delete:" + key)

    def close(self):
        pass

    def maintain(self, n=3):
        for _ in range(n):
            maintenance._retry_external_deletions()

    def snapshot(self):
        with self.sessions() as db:
            task = db.get(ModelCleaningTask, self.tid)
            tickets = list(db.scalars(select(ExternalDeletionTask)))
            ops = list(
                db.scalars(
                    select(CleaningOperation).order_by(
                        CleaningOperation.kind, CleaningOperation.ordinal
                    )
                )
            )
            return task, tickets, ops


@pytest.mark.parametrize("timing", ["normal", "upload", "create"])
def test_cancel_during_send_reconciles_only_exact_confirmed_resources(
    service_db, monkeypatch, timing
):
    probe = BatchProbe(service_db, monkeypatch)
    probe.timing = timing
    worker.submit_batch_model_task.run(probe.tid)
    if timing == "normal":
        probe.cancel()
    else:
        assert not any(e.startswith("delete:") for e in probe.events)
    probe.maintain()
    task, tickets, ops = probe.snapshot()
    assert task.status == "cancelled" and task.cleanup_status == "completed"
    assert not tickets and not task.provider_input_file_ids and not task.provider_batch_ids
    expected = ["upload"] if timing == "upload" else ["upload", "create", "cancel:batch-1"]
    assert probe.events == expected + ["delete:file-1"]
    assert len(ops) == (1 if timing == "upload" else 2)
    assert all(op.state == "succeeded" and op.business_applied_at for op in ops)
    assert all(
        op.cost_state == "held" and op.actual_cost is None
        for op in ops
        if op.kind == "bailian_batch_create"
    )


def test_cancel_after_create_waits_for_provider_terminal(service_db, monkeypatch):
    p = BatchProbe(service_db, monkeypatch)
    p.timing = "create"
    p.receipt = {"status": "cancelling", "output_file_id": "extra"}
    worker.submit_batch_model_task.run(p.tid)
    p.maintain()
    task, tickets, _ = p.snapshot()
    assert task.status == "cancelled" and task.cleanup_status == "pending_retry"
    assert [t.external_id for t in tickets] == ["batch-1"]
    assert "file-1" in tickets[0].payload["file_ids"] and "extra" in tickets[0].payload["file_ids"]
    assert p.events == ["upload", "create", "cancel:batch-1"]
    with service_db() as db:
        db.get(ExternalDeletionTask, tickets[0].id).next_attempt_at = datetime.now(
            timezone.utc
        ) - timedelta(seconds=1)
        db.commit()
    p.receipt = {"status": "cancelled"}
    p.maintain()
    task, tickets, _ = p.snapshot()
    assert p.events == [
        "upload",
        "create",
        "cancel:batch-1",
        "cancel:batch-1",
        "delete:extra",
        "delete:file-1",
    ]
    assert not tickets and task.cleanup_status == "completed"


def test_pending_cancel_with_unknown_outcome_cannot_drop_inputs(service_db, monkeypatch):
    p = BatchProbe(service_db, monkeypatch)

    def no_receipt():
        p.cancel()
        p.maintain()
        raise TimeoutError("lost receipt")

    p.timing = "create"
    p.action = no_receipt
    worker.submit_batch_model_task.run(p.tid)
    p.maintain()
    task, _, ops = p.snapshot()
    assert task.status == "cancelled" and task.cleanup_status == "pending_retry"
    assert p.events == ["upload", "create"] and task.provider_input_file_ids == ["file-1"]
    assert any(op.state == "unknown" and op.cost_state == "held" for op in ops)


def test_replacement_lease_does_not_authorize_cleanup(service_db, monkeypatch):
    p = BatchProbe(service_db, monkeypatch)

    def replace():
        with service_db() as db:
            task = db.get(ModelCleaningTask, p.tid)
            task.lease_token = "replacement"
            task.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=30)
            db.commit()

    p.timing = "create"
    p.action = replace
    worker.submit_batch_model_task.run(p.tid)
    p.maintain()
    task, tickets, ops = p.snapshot()
    assert task.lease_token == "replacement" and task.status == "batch_uploading"
    assert not tickets and p.events == ["upload", "create"]
    assert any(op.state == "succeeded" and op.provider_resource_id == "batch-1" for op in ops)


@pytest.mark.parametrize("step", ["before_create", "after_create"])
def test_resume_reuses_upload_and_create_receipts_without_deleting_them(
    service_db, monkeypatch, step
):
    p = BatchProbe(service_db, monkeypatch)
    prepare = worker.prepare_operation
    send = worker._send_provider_operation

    def before(*a, **kw):
        if kw["kind"] == "bailian_batch_create":
            raise Restart()
        return prepare(*a, **kw)

    def after(session, operation, **kw):
        value = send(session, operation, **kw)
        if operation.kind == "bailian_batch_create":
            raise Restart()
        return value

    with monkeypatch.context() as patch:
        if step == "before_create":
            patch.setattr(worker, "prepare_operation", before)
        else:
            patch.setattr(worker, "_send_provider_operation", after)
        with pytest.raises(Restart):
            worker.submit_batch_model_task.run(p.tid)
    worker.submit_batch_model_task.run(p.tid)
    p.maintain()
    task, tickets, ops = p.snapshot()
    assert task.status == "batch_running" and not tickets
    assert p.events == ["upload", "create"] and len(p.queued) == 1
    assert task.provider_batch_ids == ["batch-1"] and task.provider_input_file_ids == ["file-1"]
    assert len(ops) == 2 and all(t.state == "succeeded" for t in ops)


def test_restart_between_chunks_submits_only_missing_part(service_db, monkeypatch):
    p = BatchProbe(service_db, monkeypatch, n=2)
    monkeypatch.setattr(worker.settings, "cleaning_batch_max_requests", 1)
    prepare = worker.prepare_operation

    def interrupt(*a, **kw):
        if kw["kind"] == "bailian_file_upload" and kw["ordinal"] == 1:
            raise Restart()
        return prepare(*a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "prepare_operation", interrupt)
        with pytest.raises(Restart):
            worker.submit_batch_model_task.run(p.tid)
    assert p.events == ["upload", "create"]
    worker.submit_batch_model_task.run(p.tid)
    task, tickets, ops = p.snapshot()
    assert p.events == ["upload", "create", "upload", "create"]
    assert task.provider_batch_ids == ["batch-1", "batch-2"] and len(ops) == 4
    assert len(p.queued) == 1 and not tickets and task.status == "batch_running"


def payload(custom_id, prompt=20, completion=10):
    usage = {"prompt_tokens": prompt, "completion_tokens": completion}
    body = {"usage": usage, "choices": [{"message": {"content": "{}"}}]}
    return json.dumps({"custom_id": custom_id, "response": {"body": body}}).encode() + b"\n"


def error_line(custom_id, prompt=20, completion=10):
    return (
        json.dumps(
            {
                "custom_id": custom_id,
                "error": {"usage": {"prompt_tokens": prompt, "completion_tokens": completion}},
            }
        ).encode()
        + b"\n"
    )


def submit_for_usage(service_db, monkeypatch, n, limit=100):
    p = BatchProbe(service_db, monkeypatch, n=n)
    monkeypatch.setattr(worker.settings, "cleaning_batch_max_requests", limit)
    monkeypatch.setattr(worker, "_finish_model_task", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_apply_model_payload", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_finalize_model_document", lambda *a, **kw: None)
    assert worker.submit_batch_model_task.run(p.tid)
    for num, ids in enumerate(p.lines, 1):
        bid = f"batch-{num}"
        p.results[bid] = b"".join(payload(i) for i in ids)
        p.totals[bid] = len(ids)
    with service_db() as db:
        task = db.get(ModelCleaningTask, p.tid)
        task.result_counts = {**task.result_counts, "retry_round": 1}
        db.commit()
    return p


@pytest.mark.parametrize(
    "issue",
    [
        "complete",
        "empty",
        "partial",
        "bool",
        "negative",
        "negative_offset",
        "bad_error",
        "both_files",
        "wrong_count",
        "wrong_descriptor",
        "error_only",
        "zero_prompt",
        "swapped",
        "mixed",
    ],
)
def test_per_batch_cost_needs_full_exact_numeric_evidence(service_db, monkeypatch, issue):
    p = submit_for_usage(service_db, monkeypatch, 2, 1 if issue in {"swapped", "mixed"} else 100)
    a, b = [item for group in p.lines for item in group]
    first = "batch-1"
    if issue == "empty":
        p.results[first] = b""
    if issue == "partial":
        p.results[first] = payload(a)
    if issue == "bool":
        p.results[first] = payload(a, False, False) + payload(b)
    if issue == "negative":
        p.results[first] = payload(a, -20, 1) + payload(b)
    if issue == "negative_offset":
        p.results[first] = payload(a, -1, 1) + payload(b)
    if issue == "zero_prompt":
        p.results[first] = payload(a, 0, 0) + payload(b)
    if issue == "wrong_count":
        p.totals[first] = 3
    if issue == "wrong_descriptor":
        with service_db() as db:
            t = db.get(ModelCleaningTask, p.tid)
            frozen = t.result_counts["batch_artifacts"]["0"]
            t.result_counts = {
                **t.result_counts,
                "batch_artifacts": {"0": {**frozen, "fingerprint": "f" * 64}},
            }
            db.commit()
    if issue in {"bad_error", "both_files", "error_only"}:
        p.results[first] = payload(a)
        p.errors[first] = error_line(b, False, 1) if issue == "bad_error" else error_line(b)
    if issue == "error_only":
        p.results[first] = b""
        p.errors[first] += error_line(a)
    if issue == "swapped":
        p.results[first], p.results["batch-2"] = p.results["batch-2"], p.results[first]
    if issue == "mixed":
        p.results[first] = b""
    worker.poll_batch_model_task.run(p.tid)
    task, _, ops = p.snapshot()
    bills = [o for o in ops if o.kind == "bailian_batch_create"]
    assert len(bills) == len(p.lines)
    for op in bills:
        verified = issue in {"complete", "both_files", "error_only"} or (
            issue == "mixed" and op.provider_resource_id == "batch-2"
        )
        assert op.reserved_cost_high > 0
        if verified:
            assert op.cost_state == "settled" and op.actual_cost > 0 and op.business_applied_at
        else:
            assert op.cost_state == "held" and op.actual_cost is None and not op.business_applied_at


def test_validating_task_does_not_lose_files_when_finalize_crashes(service_db, monkeypatch):
    p = submit_for_usage(service_db, monkeypatch, 1)
    attempts = []

    def finish(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("finalization not durable")
        with service_db() as db:
            db.get(ModelCleaningTask, p.tid).status = "completed"
            db.commit()

    monkeypatch.setattr(worker, "_finish_model_task", finish)
    worker.poll_batch_model_task.run(p.tid)
    assert attempts == [1]
    p.maintain()
    task, tickets, _ = p.snapshot()
    assert task.status == "validating" and tickets
    assert p.events == ["upload", "create"]
    worker.poll_batch_model_task.run(p.tid)
    assert len(attempts) == 2
    p.maintain()
    task, tickets, _ = p.snapshot()
    assert task.status == "completed" and not tickets
    assert p.events.count("delete:file-1") == p.events.count("delete:batch-1-output") == 1


@pytest.mark.parametrize("mode", ["timeout", "watchdog", "new_plan", "interrupted"])
def test_partial_upload_cannot_be_mistaken_for_a_complete_plan(service_db, monkeypatch, mode):
    p = BatchProbe(service_db, monkeypatch, 2)
    monkeypatch.setattr(worker.settings, "cleaning_batch_max_requests", 1)
    submit = []
    monkeypatch.setattr(
        worker.submit_batch_model_task, "apply_async", lambda **kw: submit.append(kw)
    )
    prepare = worker.prepare_operation

    def stop(*a, **kw):
        if kw["kind"] == "bailian_file_upload" and kw["ordinal"] == 1:
            if mode == "interrupted":
                raise RuntimeError("second chunk interrupted")
            if mode == "timeout":
                p.timing = "create"
                p.action = lambda: (_ for _ in ()).throw(TimeoutError("no receipt"))
            else:
                raise Restart()
        return prepare(*a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "prepare_operation", stop)
        if mode in {"interrupted", "timeout"}:
            worker.submit_batch_model_task.run(p.tid)
        else:
            with pytest.raises(Restart):
                worker.submit_batch_model_task.run(p.tid)
    if mode == "watchdog" or mode == "timeout":
        with service_db() as db:
            t = db.get(ModelCleaningTask, p.tid)
            t.updated_at = datetime.now(timezone.utc) - timedelta(hours=7)
            db.commit()
        maintenance._terminalize_stale_model_tasks()
    if mode in {"watchdog", "interrupted"}:
        assert len(submit) == 1 and submit[0]["args"] == [p.tid] and not p.queued
        worker.submit_batch_model_task.run(p.tid)
        assert p.events == ["upload", "create"] * 2 and len(p.queued) == 1
    else:
        if mode == "new_plan":
            monkeypatch.setattr(worker.settings, "cleaning_batch_max_requests", 2)
        worker.submit_batch_model_task.run(p.tid)
        p.maintain()
        t, tickets, ops = p.snapshot()
        assert not p.queued and not tickets and not submit
        assert t.status != "batch_running" and t.provider_batch_ids == ["batch-1"]
        assert p.events == ["upload", "create"] * (2 if mode == "timeout" else 1)
        assert all(o.cost_state == "held" for o in ops if o.kind == "bailian_batch_create")


@pytest.mark.parametrize("wrong", [True, False])
def test_repair_receipt_uses_its_own_manifest(service_db, monkeypatch, wrong):
    p = submit_for_usage(service_db, monkeypatch, 1)
    with service_db() as db:
        t = db.get(ModelCleaningTask, p.tid)
        o = db.scalar(
            select(CleaningOperation).where(CleaningOperation.kind == "bailian_batch_create")
        )
        o.generation = 1
        o.provider_marker = "repair-create:" + o.request_fingerprint[:32]
        rc = t.result_counts
        actual = rc["batch_artifacts"]
        bad = {"0": {**actual["0"], "fingerprint": "f" * 64}}
        t.result_counts = {
            **rc,
            "repair_batch_artifacts": bad if wrong else actual,
            "repair_batch_artifacts_complete": True,
            "repair_batch_artifact_count": 1,
            "batch_artifacts": actual if wrong else bad,
        }
        db.commit()
    worker.poll_batch_model_task.run(p.tid)
    _, _, ops = p.snapshot()
    bill = next(o for o in ops if o.kind == "bailian_batch_create")
    assert (
        (bill.cost_state == "held" and bill.business_applied_at is None)
        if wrong
        else (bill.cost_state == "settled" and bill.business_applied_at)
    )


@pytest.mark.parametrize("timing", ["upload", "create"])
def test_cancel_in_gap_after_success_before_local_projection(service_db, monkeypatch, timing):
    p = BatchProbe(service_db, monkeypatch)
    send = worker._send_provider_operation

    def gap(session, op, **kwargs):
        value = send(session, op, **kwargs)
        if op.kind.endswith(timing):
            p.cancel()
        return value

    monkeypatch.setattr(worker, "_send_provider_operation", gap)
    worker.submit_batch_model_task.run(p.tid)
    p.maintain()
    t, tickets, ops = p.snapshot()
    assert t.status == "cancelled" and t.cleanup_status == "completed" and not tickets
    assert all(o.business_applied_at for o in ops)
    assert p.events == (
        ["upload"] if timing == "upload" else ["upload", "create", "cancel:batch-1"]
    ) + ["delete:file-1"]


def test_cancel_with_terminal_evidence_skips_remote_cancel(service_db, monkeypatch):
    p = BatchProbe(service_db, monkeypatch)
    worker.submit_batch_model_task.run(p.tid)
    with service_db() as db:
        t = db.get(ModelCleaningTask, p.tid)
        t.result_counts = {
            **t.result_counts,
            "provider_terminal_batches": {
                "batch-1": {"status": "completed", "output_file_id": "outfile"}
            },
        }
        db.commit()
    p.cancel()
    p.maintain()
    assert p.events == ["upload", "create", "delete:file-1", "delete:outfile"]
    t, tickets, ops = p.snapshot()
    assert (
        t.cleanup_status == "completed"
        and not tickets
        and all(op.business_applied_at for op in ops)
    )


@pytest.mark.parametrize("mode", ["interrupt", "cancel", "lost", "complete"])
def test_repair_plan_is_committed_only_when_all_shards_exist(service_db, monkeypatch, mode):
    p = submit_for_usage(service_db, monkeypatch, 101, 51)
    for bid in p.results:
        p.results[bid] = b""
    with service_db() as db:
        t = db.get(ModelCleaningTask, p.tid)
        t.result_counts = {**t.result_counts, "retry_round": 0}
        db.commit()
    original = {"file-1", "file-2", "batch-1-output", "batch-2-output"}
    prepare = worker.prepare_operation

    def prepare_with_gap(*a, **kw):
        if (
            kw["kind"] == "bailian_file_upload"
            and kw["ordinal"] == 1
            and kw["generation"] == 1
            and mode == "interrupt"
        ):
            raise Restart()
        return prepare(*a, **kw)

    if mode in {"cancel", "lost"}:
        p.timing = "create"
        if mode == "lost":

            def fail():
                p.cancel()
                raise TimeoutError("lost")

            p.action = fail
    with monkeypatch.context() as patch:
        patch.setattr(worker, "prepare_operation", prepare_with_gap)
        if mode == "interrupt":
            with pytest.raises(Restart):
                worker.poll_batch_model_task.run(p.tid)
            p.maintain()
            assert p.events == ["upload", "create"] * 3
            t, _, _ = p.snapshot()
            assert t.provider_batch_ids == ["batch-1", "batch-2"]
        else:
            worker.poll_batch_model_task.run(p.tid)
    if mode == "interrupt":
        worker.poll_batch_model_task.run(p.tid)
    p.maintain()
    task, tickets, ops = p.snapshot()
    deletions = [e[7:] for e in p.events if e.startswith("delete:")]
    if mode in {"cancel", "lost"}:
        assert task.status == "cancelled"
        if mode == "lost":
            assert not deletions and task.cleanup_status == "pending_retry"
            assert any(op.state == "unknown" for op in ops)
        else:
            assert sorted(deletions) == sorted(original | {"file-3"}) and not tickets
            assert [e for e in p.events if e.startswith("cancel:")] == ["cancel:batch-3"]
        return
    assert task.status == "batch_running" and task.result_counts["retry_round"] == 1
    assert task.provider_batch_ids == ["batch-3", "batch-4"] and task.provider_input_file_ids == [
        "file-3",
        "file-4",
    ]
    assert sorted(deletions) == sorted(original) and not tickets
    assert p.events.count("create") == p.events.count("upload") == 4
    assert len(ops) == 8


def test_finalization_retry_never_reprojects_or_redownloads_committed_rows(service_db, monkeypatch):
    p = submit_for_usage(service_db, monkeypatch, 1)
    count = []

    def finish(*a, **kwargs):
        count.append(1)
        if len(count) == 1:
            raise RuntimeError("final step interrupted")
        with service_db() as db:
            db.get(ModelCleaningTask, p.tid).status = "completed"
            db.commit()

    def project(document, **kw):
        document.status = "excluded"

    monkeypatch.setattr(worker, "_finish_model_task", finish)
    monkeypatch.setattr(worker, "_finalize_model_document", project)
    worker.poll_batch_model_task.run(p.tid)
    p.results.clear()
    worker.poll_batch_model_task.run(p.tid)
    assert len(count) == 2
    t, tickets, ops = p.snapshot()
    assert t.status == "completed" and t.result_counts["excluded"] == 1 and not tickets
    assert sum(op.cost_state == "settled" for op in ops if op.kind == "bailian_batch_create") == 1


def test_internal_receipt_fields_are_not_in_model_task_status(service_db, monkeypatch):
    from ai_management.cleaning import _serialize_model_task

    p = submit_for_usage(service_db, monkeypatch, 1)
    t, _, _ = p.snapshot()
    t.result_counts = {
        **t.result_counts,
        "batch_resume_attempts": 1,
        "_batch_projected": True,
        "_repair_resume": {"a": 1},
    }
    public = _serialize_model_task(t)["result_counts"]
    assert "batch_resume_attempts" not in public and "_batch_projected" not in public
    assert "_repair_resume" not in public and "custom_ids_sha256" not in json.dumps(public)
    assert t.result_counts.get("_batch_projected")


def test_retry_only_the_failed_file_after_local_projection(service_db, monkeypatch):
    p = submit_for_usage(service_db, monkeypatch, 1)

    def finish(*a, **kw):
        with service_db() as db:
            db.get(ModelCleaningTask, p.tid).status = "completed"
            db.commit()

    def delete(key):
        p.events.append("delete:" + key)
        if key == "file-1" and p.events.count("delete:file-1") == 1:
            raise ConnectionError("failed once")

    monkeypatch.setattr(worker, "_finish_model_task", finish)
    monkeypatch.setattr(p, "delete_file", delete)
    success = worker.poll_batch_model_task.run(p.tid)
    task, tickets, _ = p.snapshot()
    assert success and task.cleanup_status == "pending_retry"
    assert [q.external_id for q in tickets] == ["file-1"]
    p.maintain()
    task, tickets, _ = p.snapshot()
    assert task.cleanup_status == "completed" and not tickets
    assert p.events.count("delete:batch-1-output") == 1 and p.events.count("delete:file-1") == 2


@pytest.mark.parametrize("state", ["completed", "active"])
def test_maintenance_considers_queue_owner_after_taking_locks(service_db, monkeypatch, state):
    p = BatchProbe(service_db, monkeypatch)
    worker.submit_batch_model_task.run(p.tid)
    with service_db() as db:
        t = db.get(ModelCleaningTask, p.tid)
        t.cleanup_status = "pending_retry"
        if state == "completed":
            t.status = "completed"
            t.result_counts = {
                **t.result_counts,
                "provider_terminal_batches": {
                    "batch-1": {"status": "completed", "output_file_id": "out"}
                },
            }
        db.add(
            ExternalDeletionTask(
                kind="bailian_file",
                external_id="file-1",
                payload={"model_task_id": p.tid},
                attempts=0,
            )
        )
        db.commit()
    p.maintain()
    if state == "active":
        assert p.events == ["upload", "create"]
    else:
        assert not any(e.startswith("cancel:") for e in p.events)
        assert p.events.count("delete:file-1") == 1


def test_internal_manifest_is_hidden_even_when_polling(service_db, monkeypatch):
    from ai_management.cleaning import _serialize_model_task

    p = submit_for_usage(service_db, monkeypatch, 1)
    t, _, _ = p.snapshot()
    desc = _serialize_model_task(t)["result_counts"]["batch_artifacts"]["0"]
    assert set(desc) == {
        "fingerprint",
        "request_count",
        "ordinal",
        "input_token_ceiling",
        "output_token_ceiling",
    }
    assert t.result_counts["batch_artifacts"]["0"].get("custom_ids_sha256")


@pytest.mark.parametrize(
    "case", ["terminal_file_error", "cancelled", "cancelling", "while_deleting"]
)
def test_admin_and_maintenance_do_not_share_an_active_cleanup_claim(service_db, monkeypatch, case):
    p = BatchProbe(service_db, monkeypatch)
    worker.submit_batch_model_task.run(p.tid)
    if case == "terminal_file_error":
        with service_db() as db:
            task = db.get(ModelCleaningTask, p.tid)
            task.result_counts = {
                **task.result_counts,
                "provider_terminal_batches": {
                    "batch-1": {"status": "completed", "output_file_id": "out"}
                },
            }
            db.commit()

    def cancel(key):
        p.events.append("cancel:" + key)
        if case in {"cancelled", "cancelling"} and p.events.count("cancel:" + key) == 1:
            p.maintain(1)
            return {"status": case, "output_file_id": "out"}
        return {"status": "cancelled", "output_file_id": "out"}

    def delete(key):
        p.events.append("delete:" + key)
        if key == "file-1" and p.events.count("delete:file-1") == 1:
            if case == "terminal_file_error":
                raise ConnectionError("failed once")
            if case == "while_deleting":
                p.maintain(1)

    monkeypatch.setattr(p, "delete_file", delete)
    monkeypatch.setattr(p, "cancel_batch", cancel)
    p.cancel()
    t, tickets, _ = p.snapshot()
    assert t.lease_token is None
    if case == "terminal_file_error":
        assert [q.external_id for q in tickets] == ["file-1"]
        assert not any(x.startswith("cancel:") for x in p.events)
    elif case == "cancelling":
        assert t.cleanup_status == "pending_retry" and len(tickets) == 1
        assert p.events == ["upload", "create", "cancel:batch-1"]
    else:
        assert t.cleanup_status == "completed" and not tickets
    p.maintain()
    t, tickets, _ = p.snapshot()
    assert not tickets and t.cleanup_status == "completed"
    assert p.events.count("cancel:batch-1") == {"terminal_file_error": 0, "cancelling": 2}.get(
        case, 1
    )
    assert p.events.count("delete:file-1") == (2 if case == "terminal_file_error" else 1)
    assert p.events.count("delete:out") == 1


@pytest.mark.parametrize("timing", ["cancel", "file"])
def test_maintenance_releases_expired_admin_claim_only_after_crash(service_db, monkeypatch, timing):
    p = BatchProbe(service_db, monkeypatch)
    worker.submit_batch_model_task.run(p.tid)
    if timing == "file":
        with service_db() as db:
            t = db.get(ModelCleaningTask, p.tid)
            t.result_counts = {
                **t.result_counts,
                "provider_terminal_batches": {"batch-1": {"status": "completed"}},
            }
            db.commit()

    def crash(*a, **kw):
        raise Restart()

    with monkeypatch.context() as patch:
        patch.setattr(p, "cancel_batch" if timing == "cancel" else "delete_file", crash)
        with pytest.raises(Restart):
            p.cancel()
    p.maintain(1)
    t, tickets, _ = p.snapshot()
    assert t.status == "cancelled" and t.lease_token and t.lease_expires_at
    assert p.events == ["upload", "create"] and len(tickets) == 1
    with service_db() as db:
        db.get(ModelCleaningTask, p.tid).lease_expires_at = datetime.now(timezone.utc) - timedelta(
            seconds=5
        )
        db.commit()
    p.maintain()
    t, tickets, _ = p.snapshot()
    assert not tickets and t.cleanup_status == "completed"
    assert t.lease_token is None and t.lease_expires_at is None
    assert p.events.count("delete:file-1") == 1


@pytest.mark.parametrize(
    "moment", ["before", "upload", "create", "running", "expired", "validating"]
)
def test_batch_claim_blocks_source_removal_until_terminal(
    service_db, monkeypatch, tmp_path, moment
):
    from unittest.mock import Mock

    from ai_management.errors import ServiceError

    q = BatchProbe(service_db, monkeypatch)
    monkeypatch.setattr(knowledge_admin, "get_settings", lambda: Mock(upload_root=tmp_path))
    monkeypatch.setattr(knowledge_admin, "record_event", Mock())
    results = []

    def remove():
        with service_db() as db:
            f = db.scalar(select(CleaningFile))
            try:
                knowledge_admin.delete_uploaded_source(
                    "general",
                    f.id,
                    knowledge_admin.DeleteDocumentRequest(confirm_name=f.original_filename),
                    db,
                )
                results.append("removed")
            except ServiceError as exc:
                results.append((exc.status_code, exc.retryable))

    q.timing = moment
    q.action = remove
    if moment == "before":
        remove()
        assert results == ["removed"]
        assert not worker.submit_batch_model_task.run(q.tid)
        assert not q.events and not q.snapshot()[2]
        with service_db() as db:
            assert db.scalar(select(CleaningDocument)).status == "excluded"
        return
    assert worker.submit_batch_model_task.run(q.tid)
    if moment in ("expired", "validating"):
        with service_db() as db:
            if moment == "validating":
                db.get(ModelCleaningTask, q.tid).status = "validating"
            db.scalar(select(CleaningDocument)).updated_at = datetime.now(timezone.utc) - timedelta(
                minutes=46
            )
            db.commit()
        monkeypatch.setattr(worker, "maybe_plan_model_task", Mock())
        maintenance._reconcile_cleaning_pipeline()
    if moment in ("running", "expired", "validating"):
        remove()
    assert q.events == ["upload", "create"] and results == [(409, True)]
    with service_db() as db:
        assert db.scalar(select(CleaningFile)).dedupe_released_at is None
        assert db.scalar(select(CleaningDocument)).status == "model_processing"
    q.cancel()
    remove()
    assert results[-1] == "removed"


@pytest.mark.parametrize("mode", ["normal", "repair", "consultation"])
def test_batch_consumes_related_realtime_receipts(service_db, monkeypatch, mode):
    from ai_management import cleaning

    q = BatchProbe(service_db, monkeypatch)
    q.allow_realtime(monkeypatch)
    calls = []

    def apply(d, *args, **kw):
        calls.append(d.id)
        if mode == "repair" and len(calls) == 1:
            raise ValueError("retry fixture")
        d.status = d.stage = "excluded"

    def verify(request, data, *, client, task, session, ordinal, generation, item_usage, **kw):
        if mode == "consultation":
            _, v = worker._realtime_chat(
                client,
                request,
                model=task.model,
                session=session,
                model_task=task,
                generation=10000 + generation,
                ordinal=ordinal,
            )
            item_usage.update(v)
        return data

    monkeypatch.setattr(worker, "_apply_model_payload", apply)
    monkeypatch.setattr(worker, "_check_live_consultation_answers", verify)
    monkeypatch.setattr(worker, "_finalize_model_document", lambda *args, **kw: None)
    assert worker.submit_batch_model_task.run(q.tid)
    q.results["batch-1"] = payload(q.lines[0][0])
    q.totals["batch-1"] = 1
    assert worker.poll_batch_model_task.run(q.tid)
    task, _, ops = q.snapshot()
    assert task.status == "completed"
    realtime = [o for o in ops if o.kind == "bailian_realtime_call"]
    assert len(realtime) == int(mode != "normal")
    assert all(o.state == "succeeded" and o.cost_state == "settled" for o in realtime)
    with service_db() as db:
        assert db.scalar(select(CleaningDocument)).status == "excluded"
        assert all(o.business_applied_at for o in realtime)
        assert not cleaning.is_batch_active(db, db.get(CleaningBatch, q.bid))


def test_maintenance_recovers_unowned_model_document(service_db, monkeypatch):
    from unittest.mock import Mock

    from ai_management import cleaning

    plan = Mock()
    q = BatchProbe(service_db, monkeypatch)
    monkeypatch.setattr(worker, "maybe_plan_model_task", plan)
    monkeypatch.setattr(cleaning, "source_markdown_fallback_enabled", lambda *_: False)
    with service_db() as db:
        db.get(ModelCleaningTask, q.tid).status = "failed"
        doc = db.scalar(select(CleaningDocument))
        doc.status = "model_processing"
        doc.updated_at = datetime.now(timezone.utc) - timedelta(minutes=46)
        db.commit()
    maintenance._reconcile_cleaning_pipeline()
    with service_db() as db:
        doc = db.scalar(select(CleaningDocument))
        assert doc.status == "awaiting_model" and doc.stage == "model_retry"
        plan.assert_called_once_with(q.bid)
        assert not q.events


@pytest.mark.parametrize("n,when", [(1, "chat"), (100, "upload"), (100, "create")])
def test_source_remains_claimed_during_batch_repairs(service_db, monkeypatch, tmp_path, n, when):
    from unittest.mock import Mock

    from ai_management.errors import ServiceError

    q = BatchProbe(service_db, monkeypatch, n)
    q.allow_realtime(monkeypatch)
    monkeypatch.setattr(knowledge_admin, "record_event", Mock())
    monkeypatch.setattr(knowledge_admin, "get_settings", lambda: Mock(upload_root=tmp_path))
    monkeypatch.setattr(worker.settings, "cleaning_batch_max_requests", 100)

    def invalid(*args, **kwargs):
        raise ValueError("retry fixture")

    monkeypatch.setattr(worker, "_apply_model_payload", invalid)
    assert worker.submit_batch_model_task.run(q.tid)
    q.results["batch-1"] = b"".join(payload(x) for x in q.lines[0])
    q.totals["batch-1"] = n
    outcomes = []

    def remove():
        with service_db() as db:
            file = db.scalar(select(CleaningFile))
            try:
                knowledge_admin.delete_uploaded_source(
                    "general",
                    file.id,
                    knowledge_admin.DeleteDocumentRequest(confirm_name=file.original_filename),
                    db,
                )
                outcomes.append("removed")
            except ServiceError as exc:
                outcomes.append((exc.status_code, exc.retryable))

    q.action = remove
    q.timing = when
    assert worker.poll_batch_model_task.run(q.tid)
    assert outcomes == [(409, True)]
    with service_db() as db:
        assert db.scalar(select(CleaningFile)).dedupe_released_at is None
        if n == 100:
            active = db.get(ModelCleaningTask, q.tid)
            assert active.status == "batch_running"
            assert active.provider_batch_ids == ["batch-2"]
            assert active.provider_input_file_ids == ["file-2"]
            assert q.events[:4] == ["upload", "create"] * 2
            assert sorted(q.events[4:]) == ["delete:batch-1-output", "delete:file-1"]
        else:
            assert db.get(ModelCleaningTask, q.tid).status == "completed"
