"""YS C. Reproduce persistence and admission failures with synthetic rows only."""

import hashlib
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest

from ai_management import cleaning
from ai_management.cleaning_operations import prepare_operation, send_admitted_operation
from ai_management.models import CleaningBatch, CleaningDocument, CleaningFile, CleaningOperation
from ai_management.workers.tasks import cleaning as publisher
from ai_management.workers.tasks import model_cleaning as model


def _source(session, strategy="book"):
    batch = CleaningBatch(strategy_code=strategy, knowledge_base_code="general", status="completed")
    source = CleaningFile(
        batch=batch,
        original_filename="fixture.md",
        storage_filename="test.md",
        source_sha256="0" * 64,
        size_bytes=12,
        extension=".md",
    )
    item = CleaningDocument(
        file=source,
        sequence=1,
        title="Fixture",
        dify_document_name="fixture.md",
        cleaned_markdown="## Fixture\n\ntraced input",
        metadata_json={"record_type": "book"},
        audit_json={"existing": True},
    )
    session.add(batch)
    session.flush()
    return batch, source, item


@pytest.mark.parametrize("old", ["failed", "succeeded", "review_required", "shard_pending"])
def test_deleted_source_outweighs_historical_items(service_db, old):
    with service_db() as db:
        b, f, d = _source(db)
        d.status = old
        f.source_deleted_at = f.dedupe_released_at = datetime.now(timezone.utc)
        f.status = f.outcome = "excluded"
        f.stage = "source_deleted"
        db.commit()
        answer = cleaning._serialize_batch(b)
        assert answer["files"][0]["outcome"] == "excluded"
        assert answer["file_counts"]["excluded"] == 1 and not answer["all_succeeded"]
        assert answer["files"][0]["items"][0]["status"] == old


def test_source_expiry_is_not_an_explicit_dataset_deletion(service_db):
    with service_db() as db:
        b, f, d = _source(db)
        f.source_deleted_at = datetime.now(timezone.utc)
        f.status = f.outcome = d.status = "succeeded"
        f.stage = "completed"
        d.dify_document_id = "remote"
        db.commit()
        assert cleaning._serialize_batch(b)["all_succeeded"]


@pytest.mark.parametrize("staged", [True, False])
def test_publication_receipt_survives_new_session(service_db, monkeypatch, staged):
    client = Mock()
    client.iter_documents.return_value = iter([])
    client.create_document.return_value = ("remote", "task")
    client.verify_document_structure.return_value = {"parent_count": 1, "child_count": 3}
    monkeypatch.setattr(publisher, "_knowledge_client", lambda _: client)
    with service_db() as db:
        b, f, d = _source(db)
        assert publisher._publish_document(db, d, b, f, stage_only=staged)
        key = d.id
        payload = client.create_document.call_args.args[1]
    with service_db() as again:
        doc = again.get(CleaningDocument, key)
        audit = doc.audit_json
        assert audit["existing"]
        assert audit["publication_input"] == {
            "content_format": "markdown",
            "content_bytes": len(payload.encode()),
            "markdown_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "local_markdown_sha256": hashlib.sha256(doc.cleaned_markdown.encode()).hexdigest(),
        }
        assert audit[
            "publication_content_sha256"
        ] == cleaning.normalized_publication_content_sha256(payload)
        assert doc.dify_document_id == "remote"
        assert doc.remote_child_count == 3


def test_repair_can_correct_dropped_evidence_once_without_sending_bad_result():
    hint = model._post_evidence_retry_hint(ValueError("knowledge_unit只能引用keep来源块"))
    assert "keep_block_ids" in hint and "drop_block_ids" in hint
    assert not model._post_evidence_retry_hint(ValueError("unrelated failure"))


def _admit(db, b, reason):
    settings = dict(
        kind="bailian_realtime_call",
        provider="bailian",
        owner_type="model_task",
        owner_id="task",
        batch_id=b.id,
        request_fingerprint="1" * 64,
        price_version="test",
        price_mode="realtime",
        price_model="qwen-plus",
        input_price_per_million=Decimal("1"),
        output_price_per_million=Decimal("2"),
        price_effective_date="2001-01-01",
        price_valid_until="2099-01-01",
        input_token_ceiling=100,
        output_token_ceiling=100,
    )
    if reason in {"zero", "version", "budget"}:
        if reason == "zero":
            settings["input_price_per_million"] = Decimal(0)
        if reason == "version":
            settings["price_version"] = ""
        ticket = prepare_operation(db, **settings)
        return send_admitted_operation(
            db, ticket, daily_limit=Decimal("0"), sender=lambda: pytest.fail("no budget")
        )
    db.add(
        CleaningOperation(
            operation_key="2" * 64,
            operation_token="previous",
            kind="legacy_owner_guard" if reason == "legacy" else "bailian_realtime_call",
            owner_type="model_task",
            owner_id="task",
            batch_id=b.id,
            request_fingerprint="3" * 64,
            state="unknown" if reason == "legacy" else reason,
            cost_state="held",
        )
    )
    db.commit()
    return prepare_operation(db, **settings)


@pytest.mark.parametrize(
    "reason,code",
    [
        ("budget", "MODEL_BUDGET_EXCEEDED"),
        ("zero", "MODEL_PRICE_WINDOW_INVALID"),
        ("version", "MODEL_PRICE_WINDOW_INVALID"),
        ("legacy", "MODEL_RETRY_RECONCILIATION_REQUIRED"),
        ("unknown", "MODEL_RETRY_RECONCILIATION_REQUIRED"),
        ("sending", "MODEL_RETRY_RECONCILIATION_REQUIRED"),
    ],
)
def test_unsent_items_never_become_content_reviews(service_db, monkeypatch, reason, code):
    artifact = Mock(return_value="no-file")
    monkeypatch.setattr(model, "_save_model_review_artifact", artifact)
    with service_db() as db:
        b, f, d = _source(db, "xiaobot_post")
        with pytest.raises((ValueError, RuntimeError)) as e:
            _admit(db, b, reason)
        model._mark_contract_failure(d, e.value, final=True)
        assert not model._apply_source_markdown_fallback(
            d,
            b.strategy_code,
            source_markdown=d.cleaned_markdown,
            source_metadata=d.metadata_json,
            source_chunking={},
        )
        assert (d.status, d.stage, d.error_code, d.retryable) == ("failed", "failed", code, False)
        assert not artifact.called
        assert d.dify_document_id is None


@pytest.mark.parametrize("at_file", [True, False])
@pytest.mark.parametrize(
    "kind",
    [
        "MODEL_BUDGET_EXCEEDED",
        "MODEL_DAILY_BUDGET_EXCEEDED",
        "MODEL_RETRY_RECONCILIATION_REQUIRED",
        "MODEL_PRICE_WINDOW_INVALID",
        "source_deleted",
    ],
)
def test_ordinary_retry_cannot_publish_unverified_or_deleted_source(
    service_db, monkeypatch, at_file, kind
):
    enqueued = Mock()
    monkeypatch.setattr(cleaning, "_enqueue_cleaning_document", enqueued)
    monkeypatch.setattr(cleaning, "_enqueue_cleaning_file", enqueued)
    with service_db() as db:
        b, f, d = _source(db, "personal_business_consultation")
        d.status = f.status = f.outcome = "failed"
        d.error_code = kind
        if kind == "source_deleted":
            f.outcome = f.status = "excluded"
            f.stage = "source_deleted"
            f.source_deleted_at = f.dedupe_released_at = datetime.now(timezone.utc)
        db.commit()
        with pytest.raises(cleaning.ServiceError) as e:
            if at_file:
                cleaning.retry_cleaning_file(b.id, f.id, db)
            else:
                cleaning.retry_cleaning_item(b.id, f.id, d.id, db)
        assert e.value.status_code == 409
        assert d.status == "failed" and not enqueued.called


@pytest.mark.parametrize("lost", [False, True])
def test_conflicting_or_unknown_provider_call_is_not_a_content_error(service_db, monkeypatch, lost):
    from ai_management.models import ModelCleaningTask

    with service_db() as db:
        b, f, d = _source(db, "xiaobot_post")
        task = ModelCleaningTask(
            batch_id=b.id,
            mode="realtime",
            prompt_version="fixture",
            status="running",
            candidate_fingerprint="9" * 64,
        )
        db.add(task)
        db.commit()
        monkeypatch.setattr(model.model_rate_limiter, "acquire", lambda **_: 0)
        monkeypatch.setattr(
            model, "_price_snapshot", lambda _: ("test", "2001-01-01", "2099-01-01", 1, 2, 1)
        )

        def reject(*_, **kw):
            if lost:
                err = model.ModelNoResponseError("fixture")
                kw["on_error"](err)
                raise err
            return None

        callback = Mock()
        monkeypatch.setattr(model, "_operation_response_lost", callback)
        monkeypatch.setattr(model, "send_admitted_operation", reject)
        with pytest.raises(Exception) as raised:
            model._realtime_chat(
                Mock(),
                Mock(item_id=d.id),
                model="qwen-plus",
                session=db,
                model_task=task,
                messages_override=[{"role": "user", "content": "json fixture"}],
            )
        model._mark_contract_failure(d, raised.value, final=True)
        assert d.error_code == "MODEL_RETRY_RECONCILIATION_REQUIRED"
        assert callback.call_count == int(lost)


def test_late_refresh_does_not_resurrect_deleted_file(service_db):
    with service_db() as db:
        b, f, d = _source(db)
        f.stage = "source_deleted"
        f.status = f.outcome = "excluded"
        d.status = "succeeded"
        f.source_deleted_at = f.dedupe_released_at = datetime.now(timezone.utc)
        db.commit()
        assert publisher._refresh_file_state(db, f.id) == "excluded"
        assert f.stage == "source_deleted" and f.status == "excluded"


def test_review_cannot_revive_deleted_source(service_db, monkeypatch):
    unexpected = Mock()
    monkeypatch.setattr(cleaning, "_enqueue_cleaning_document", unexpected)
    with service_db() as db:
        b, f, d = _source(db)
        f.stage = "source_deleted"
        f.status = f.outcome = "excluded"
        d.status = "review_required"
        f.source_deleted_at = f.dedupe_released_at = datetime.now(timezone.utc)
        db.commit()
        with pytest.raises(cleaning.ServiceError) as e:
            cleaning.review_cleaning_item(
                b.id,
                f.id,
                d.id,
                action="approve",
                expected_revision=0,
                reason="fixture",
                metadata_patch={},
                markdown_text=None,
                session=db,
            )
        assert e.value.status_code == 409
        assert not unexpected.called and d.status == "review_required"


def _task(session, strategy):
    from ai_management.models import ModelCleaningTask

    b, f, d = _source(session, strategy)
    b.status = "model_validating"
    b.upload_mode = "cleaned"
    d.status = "awaiting_model"
    d.stage = "model_queued"
    d.content_sha256 = "f" * 64
    d.metadata_json = {
        "record_type": "article",
        "_cleaning_review_policy": {"post_contract_retry_enabled": True},
    }
    t = ModelCleaningTask(
        batch_id=b.id,
        mode="realtime",
        model="qwen-plus",
        prompt_version="test",
        status="queued",
        candidate_fingerprint="a" * 64,
        candidate_count=1,
        estimated_input_tokens=100,
        estimated_output_tokens=100,
    )
    session.add(t)
    session.commit()
    return t, d


@pytest.mark.parametrize("mode", ["missing_input", "price", "answer_blocked", "bad_reference"])
def test_realtime_worker_separates_request_and_evidence_errors(service_db, monkeypatch, mode):
    from ai_management.cleaning_operations import ModelPriceWindowError
    from ai_management.models import ModelCleaningTask

    with service_db() as db:
        t, d = _task(
            db, "personal_business_consultation" if mode == "answer_blocked" else "xiaobot_post"
        )
        if mode != "missing_input":
            d.audit_json = {"model_blocks": {"b0001": "first", "b0002": "second"}}
        db.commit()
        tid, did = t.id, d.id
    calls = []

    def send(client, request, **kwargs):
        calls.append(kwargs.get("repair_hint", ""))
        if mode == "price":
            raise ModelPriceWindowError("outside test window")
        return {"schema_version": "consultation-rag-v1" if mode == "answer_blocked" else "test"}, {
            "input_tokens": 1,
            "output_tokens": 1,
        }

    def check(request, payload, **kwargs):
        if mode == "answer_blocked":
            raise ModelPriceWindowError("outside test window")
        return payload

    saved = Mock(return_value="local")
    monkeypatch.setattr(model, "_client", Mock)
    monkeypatch.setattr(model, "_realtime_chat", send)
    monkeypatch.setattr(model, "_check_live_consultation_answers", check)
    monkeypatch.setattr(
        model,
        "_apply_model_payload",
        Mock(side_effect=ValueError("knowledge_unit只能引用keep来源块")),
    )
    monkeypatch.setattr(model, "_save_model_review_artifact", saved)
    monkeypatch.setattr(model, "_finish_model_task", Mock())
    assert model.process_realtime_model_task.run(tid)
    with service_db() as db:
        d, t = db.get(CleaningDocument, did), db.get(ModelCleaningTask, tid)
        assert d.dify_document_id is None
        if mode in {"price", "answer_blocked"}:
            assert len(calls) == 1
            assert (d.status, d.error_code, d.retryable) == (
                "failed",
                "MODEL_PRICE_WINDOW_INVALID",
                False,
            )
            assert t.result_counts["failed"] == 1 and not saved.called
        else:
            assert (d.status, d.error_code) == ("review_required", "MODEL_CONTRACT_INVALID")
            assert t.result_counts["review"] == 1 and saved.call_count == 1
            if mode == "missing_input":
                assert not calls
            else:
                assert len(calls) == 2 and "keep_block_ids" in calls[1]
                assert not calls[0] and "test" not in calls[1]


def _deletion(monkeypatch, tmp_path):
    from ai_management.api.routers import knowledge_admin as admin

    client = Mock()
    client.iter_documents.return_value = iter([])
    client.create_document.return_value = ("new-remote", "index")
    client.verify_document_structure.return_value = {"parent_count": 1, "child_count": 3}
    monkeypatch.setattr(publisher, "_knowledge_client", lambda _: client)
    monkeypatch.setattr(admin, "_client", lambda _: client)
    monkeypatch.setattr(admin, "record_event", Mock())
    monkeypatch.setattr(admin, "get_settings", lambda: Mock(upload_root=tmp_path))
    monkeypatch.setattr(model, "DifyKnowledgeClient", Mock(return_value=client))
    monkeypatch.setattr(model.settings, "dify_publish_window_start_hour", 0)
    monkeypatch.setattr(model.settings, "dify_publish_window_end_hour", 24)
    return admin, client


def _delete(admin, db, f):
    return admin.delete_uploaded_source(
        "general", f.id, admin.DeleteDocumentRequest(confirm_name=f.original_filename), session=db
    )


@pytest.mark.parametrize("stage", ["pending", "shard_pending", "awaiting_model", "unplanned"])
def test_source_deletion_stops_queued_work(service_db, monkeypatch, tmp_path, stage):
    admin, client = _deletion(monkeypatch, tmp_path)
    with service_db() as db:
        b, f, d = _source(db, "book" if stage == "pending" else "xiaobot_post")
        d.status = "shard_pending" if stage == "unplanned" else stage
        d.cleaned_markdown = "## Fixture\n\n" + "data " * 52
        db.commit()
        if stage == "shard_pending":
            (shard,) = model._plan_post_publication(db, b.id)
        did, bid = d.id, b.id
        _delete(admin, db, f)
    with service_db() as db:
        if stage == "pending":
            assert not publisher.process_cleaning_document.run(did)
        elif stage == "shard_pending":
            assert not model.publish_dify_shard.run(shard)
        elif stage == "awaiting_model":
            assert list(model._iter_realtime_document_pages(db, bid)) == []
            assert list(model._iter_documents_for_batch(db, bid)) == []
        else:
            assert model._plan_post_publication(db, bid) == []
        assert not client.create_document.called
        item = db.get(CleaningDocument, did)
        assert item.status == "excluded" and not item.dify_document_id
        assert item.file.stage == "source_deleted"
        assert not cleaning.is_batch_active(db, item.file.batch)


@pytest.mark.parametrize("stage", ["processing", "model_processing", "staged", "shard_indexing"])
def test_source_delete_while_publication_or_model_is_in_flight(
    service_db, monkeypatch, tmp_path, stage
):
    admin, client = _deletion(monkeypatch, tmp_path)
    with service_db() as db:
        b, f, d = _source(db)
        d.status = stage
        d.dify_document_id = "active"
        db.commit()
        with pytest.raises(cleaning.ServiceError) as blocked:
            _delete(admin, db, f)
        assert blocked.value.status_code == 409
        assert not client.delete_document.called and f.dedupe_released_at is None


@pytest.mark.parametrize("strategy", ["book", "xiaobot_post"])
@pytest.mark.parametrize("deleted", [True, False])
def test_reupload_after_deletion_must_publish_again(
    service_db, monkeypatch, tmp_path, strategy, deleted
):
    from ai_management.models import DifyPublicationShard

    admin, client = _deletion(monkeypatch, tmp_path)
    with service_db() as db:
        b, f, d = _source(db, strategy)
        d.cleaned_markdown = "## Fixture\n\n" + "source " * 45
        if strategy == "xiaobot_post":
            d.status = "shard_pending"
            (sid,) = model._plan_post_publication(db, b.id)
            sh = db.get(DifyPublicationShard, sid)
            sh.status, sh.dify_document_id = "succeeded", "previous"
        d.status, d.dify_document_id = "succeeded", "previous"
        f.status = f.outcome = "succeeded"
        db.commit()
        if deleted:
            _delete(admin, db, f)
        assert client.delete_document.call_count == int(deleted)
        new_b, new_f, new_d = _source(db, strategy)
        new_d.cleaned_markdown = d.cleaned_markdown
        if strategy == "book":
            assert publisher._publish_document(db, new_d, new_b, new_f, stage_only=True)
            assert client.create_document.call_count == int(deleted)
        else:
            new_d.status = "shard_pending"
            db.commit()
            assert len(model._plan_post_publication(db, new_b.id)) == int(deleted)
        assert (new_d.status == "excluded") is (not deleted)


def test_single_document_release_still_permits_exclusion_of_sibling(
    service_db, monkeypatch, tmp_path
):
    admin, client = _deletion(monkeypatch, tmp_path)
    monkeypatch.setattr(admin, "_documents", lambda kb: [{"id": "previous", "name": "fixture.md"}])
    with service_db() as db:
        b, f, d = _source(db)
        d.dify_document_id = "previous"
        d.status = "succeeded"
        other = CleaningDocument(
            file=f,
            sequence=2,
            title="Second",
            dify_document_name="second.md",
            cleaned_markdown="Item",
            status="review_required",
        )
        db.add(other)
        db.commit()
        admin.delete_document(
            "general",
            "previous",
            admin.DeleteDocumentRequest(confirm_name="fixture.md"),
            session=db,
        )
        assert f.dedupe_released_at is not None and f.stage != "source_deleted"
        result = cleaning.review_cleaning_item(
            b.id,
            f.id,
            other.id,
            action="exclude",
            expected_revision=other.review_revision,
            reason="not relevant",
            metadata_patch={},
            markdown_text=None,
            session=db,
        )
        assert result["status"] == "excluded" and not client.create_document.called


@pytest.mark.parametrize(
    "usage",
    [
        ["answer"],
        {"prompt_tokens": "bad", "completion_tokens": 1},
        {"prompt_tokens": 1, "completion_tokens": -1},
        {"prompt_tokens": True, "completion_tokens": 2},
    ],
)
def test_invalid_meter_values_hold_cost_without_rejecting_valid_json(monkeypatch, usage):
    from ai_management.model_cleaning import BailianClient

    client = BailianClient(api_key="test", base_url="https://example.invalid")
    r = Mock()
    r.json.return_value = {"usage": usage, "choices": [{"message": {"content": "{}"}}]}
    monkeypatch.setattr(client, "_request", Mock(return_value=r))
    try:
        data, receipt = client.chat_json([{"role": "user", "content": "json"}])
    finally:
        client.close()
    assert data == {}
    assert receipt == {"input_tokens": 0, "output_tokens": 0, "usage_complete": False}


def test_delete_between_loading_retry_and_claim_cannot_restore_processing(
    service_db, monkeypatch, tmp_path
):
    admin, client = _deletion(monkeypatch, tmp_path)
    monkeypatch.setattr(cleaning, "_enqueue_cleaning_document", Mock())
    with service_db() as db:
        b, f, d = _source(db)
        d.status = f.status = f.outcome = "failed"
        db.commit()
        cleaning.retry_cleaning_file(b.id, f.id, db)
        did, fid = d.id, f.id
        assert f.stage == "retrying_items"
    claim = cleaning.lock_live_source

    def racing(db, file_id):
        assert file_id == fid
        with service_db() as second:
            _delete(admin, second, second.get(CleaningFile, fid))
        return claim(db, file_id)

    monkeypatch.setattr(cleaning, "lock_live_source", racing)
    assert not publisher.process_cleaning_document.run(did)
    with service_db() as db:
        f = db.get(CleaningFile, fid)
        assert not client.create_document.called
        assert (f.status, f.outcome, f.stage) == ("excluded", "excluded", "source_deleted")
        assert not cleaning.is_batch_active(db, f.batch)


@pytest.mark.parametrize(
    "state", ["pending", "shard_pending", "shard_indexing", "model_processing"]
)
def test_single_document_delete_cannot_strand_unfinished_siblings(
    service_db, monkeypatch, tmp_path, state
):
    admin, client = _deletion(monkeypatch, tmp_path)
    monkeypatch.setattr(admin, "_documents", lambda kb: [{"id": "old", "name": "test.md"}])
    with service_db() as db:
        b, f, d = _source(db)
        d.dify_document_id = "old"
        d.status = "succeeded"
        other = CleaningDocument(
            file=f,
            sequence=2,
            title="Part",
            dify_document_name="p.md",
            cleaned_markdown="sibling",
            status=state,
        )
        db.add(other)
        db.commit()
        with pytest.raises(cleaning.ServiceError) as busy:
            admin.delete_document(
                "general", "old", admin.DeleteDocumentRequest(confirm_name="test.md"), session=db
            )
        assert busy.value.status_code == 409 and busy.value.retryable
        assert f.dedupe_released_at is None and other.status == state
        assert not client.delete_document.called and d.dify_document_id == "old"


def test_single_document_delete_releases_every_member_of_same_shard(
    service_db, monkeypatch, tmp_path
):
    from ai_management.models import DifyPublicationShard

    admin, client = _deletion(monkeypatch, tmp_path)
    monkeypatch.setattr(admin, "_documents", lambda kb: [{"id": "old", "name": "test.md"}])
    with service_db() as db:
        b, f, d = _source(db, "xiaobot_post")
        sh = DifyPublicationShard(
            file=f,
            shard_index=1,
            status="succeeded",
            content_sha256="3" * 64,
            markdown="test",
            dify_document_id="old",
        )
        other = CleaningDocument(
            file=f,
            sequence=2,
            title="Part",
            dify_document_name="p.md",
            cleaned_markdown="sibling",
            status="succeeded",
            dify_document_id="old",
            publication_shard=sh,
        )
        d.publication_shard = sh
        d.status = "succeeded"
        d.dify_document_id = "old"
        db.add_all([sh, other])
        db.commit()
        admin.delete_document(
            "general", "old", admin.DeleteDocumentRequest(confirm_name="test.md"), session=db
        )
        db.expire_all()
        assert all(
            x.dify_document_id is None and x.remote_deleted_at is not None for x in (d, other, sh)
        )
        assert f.dedupe_released_at is not None
        client.delete_document.assert_called_once_with("old")


@pytest.mark.parametrize("at_file", [True, False])
@pytest.mark.parametrize(
    "case",
    [
        "released",
        "overlap",
        "failed_to_succeeded",
        "MODEL_INPUT_TOO_LARGE",
        "MODEL_FALLBACK_SOURCE_EMPTY",
        "MODEL_CONTRACT_INVALID",
        "MODEL_NO_RESPONSE",
        "MODEL_BATCH_RESULT_MISSING",
        "MODEL_PROVIDER_FAILED",
        "MODEL_BATCH_SUBMIT_FAILED",
        "MODEL_TASK_FAILED",
        "DIFY_UNAVAILABLE",
    ],
)
def test_manual_retry_of_failed_source_revalidates_before_queue(
    service_db, monkeypatch, tmp_path, at_file, case
):
    admin, client = _deletion(monkeypatch, tmp_path)
    enqueue = Mock()
    monkeypatch.setattr(cleaning, "_enqueue_cleaning_document", enqueue)
    monkeypatch.setattr(cleaning, "_enqueue_cleaning_file", enqueue)
    monkeypatch.setattr(cleaning, "record_event", Mock())
    with service_db() as db:
        b, f, d = _source(db, "zsxq_post")
        f.status = f.outcome = f.stage = d.status = d.stage = "failed"
        if case.isupper():
            d.error_code = case
        db.commit()
        bid, fid, did = b.id, f.id, d.id
        assert f.documents[0] is d and d.file is f

        def remove():
            with service_db() as separate:
                _delete(admin, separate, separate.get(CleaningFile, fid))

        if case == "released":
            remove()
        elif case == "failed_to_succeeded":
            with service_db() as separate:
                item = separate.get(CleaningDocument, did)
                item.status = item.stage = item.file.status = item.file.outcome = "succeeded"
                separate.commit()
        elif case == "overlap":
            check = cleaning._check_source_action

            def racing(*args, **kwargs):
                check(*args, **kwargs)
                remove()

            monkeypatch.setattr(cleaning, "_check_source_action", racing)

        def retry():
            if at_file:
                return cleaning.retry_cleaning_file(bid, fid, db)
            return cleaning.retry_cleaning_item(bid, fid, did, db)

        if case == "DIFY_UNAVAILABLE":
            assert retry()["status"] == "pending" and enqueue.call_count == 1
        else:
            with pytest.raises(cleaning.ServiceError) as conflict:
                retry()
            assert conflict.value.status_code == 409
            assert not enqueue.called
        db.rollback()
    with service_db() as db:
        assert not client.create_document.called
        if case in {"released", "overlap"}:
            source = db.get(CleaningFile, fid)
            assert source.stage == "source_deleted" and source.dedupe_released_at
            assert not cleaning.is_batch_active(db, source.batch)
        if case == "failed_to_succeeded":
            assert db.get(CleaningDocument, did).status == "succeeded"


@pytest.mark.parametrize("at_file", [True, False])
@pytest.mark.parametrize("held_by", ["source", "retry"])
def test_postgres_retry_uses_the_same_source_lock_as_deletion(
    service_db, monkeypatch, at_file, held_by
):
    from sqlalchemy import event, select
    from sqlalchemy.exc import OperationalError

    from ai_management.db import engine

    if engine.dialect.name != "postgresql":
        pytest.skip("two concurrent PostgreSQL transactions required")
    enqueue = Mock()
    monkeypatch.setattr(cleaning, "_enqueue_cleaning_document", enqueue)
    monkeypatch.setattr(cleaning, "_enqueue_cleaning_file", enqueue)
    monkeypatch.setattr(cleaning, "record_event", Mock())
    with service_db() as db, service_db() as deletion:
        b, f, d = _source(db)
        f.status = f.outcome = f.stage = d.status = d.stage = "failed"
        db.commit()
        bid, fid, did = b.id, f.id, d.id
        lock = select(CleaningFile.id).where(CleaningFile.id == fid).with_for_update(nowait=True)
        seen = []

        def run():
            if at_file:
                return cleaning.retry_cleaning_file(bid, fid, db)
            return cleaning.retry_cleaning_item(bid, fid, did, db)

        if held_by == "source":
            assert deletion.scalar(lock) == fid
            with pytest.raises(cleaning.ServiceError) as err:
                run()
            assert err.value.status_code == 409 and err.value.retryable and not enqueue.called
            db.rollback()
            deletion.rollback()
            assert run()["status"] == "pending"
        else:

            @event.listens_for(db, "before_commit", once=True)
            def another_session(_):
                try:
                    deletion.scalar(lock)
                except OperationalError as exc:
                    seen.append(exc.orig.sqlstate)
                finally:
                    deletion.rollback()

            assert run()["status"] == "pending"
            assert seen == ["55P03"]
        assert enqueue.call_count == 1
        assert deletion.scalar(lock) == fid


@pytest.mark.parametrize(
    "method,removed",
    [
        ("retry", "source"),
        ("replace", "source"),
        ("replace", "document"),
        ("replace", "sibling"),
        ("retry", "local_expiry"),
        ("replace", "local_expiry"),
    ],
)
def test_shard_reopen_does_not_revive_deleted_content(
    service_db, monkeypatch, tmp_path, method, removed
):
    from ai_management.models import DifyPublicationShard

    admin, client = _deletion(monkeypatch, tmp_path)
    monkeypatch.setattr(admin, "_dataset_id", lambda _: "fixture")
    monkeypatch.setattr(admin, "_documents", lambda kb: [{"id": "old", "name": "test.md"}])
    queued = Mock()
    monkeypatch.setattr(model.publish_dify_shard, "apply_async", queued)
    with service_db() as db:
        b, f, d = _source(db, "xiaobot_post")
        f.status = f.outcome = f.stage = d.status = d.stage = (
            "failed" if method == "retry" else "succeeded"
        )
        d.dify_document_id = "old" if method == "replace" else None
        shard = DifyPublicationShard(
            file=f,
            shard_index=1,
            status=d.status,
            content_sha256="3" * 64,
            markdown="test",
            dify_document_id=d.dify_document_id,
        )
        d.publication_shard = shard
        db.add(shard)
        if removed == "sibling":
            db.add(
                CleaningDocument(
                    file=f,
                    sequence=2,
                    title="second",
                    dify_document_name="other.md",
                    cleaned_markdown="second",
                    status="succeeded",
                    dify_document_id="other",
                )
            )
        if removed == "local_expiry":
            f.source_deleted_at = datetime.now(timezone.utc)
        db.commit()
        bid, sid = b.id, shard.id
        reopen = (
            admin.retry_publication_shard if method == "retry" else admin.replace_publication_shard
        )
        if removed == "local_expiry":
            assert reopen("general", bid, sid, db)["status"] == "shard_pending"
            assert queued.call_count == 1
            return
        if removed == "source":
            _delete(admin, db, f)
        else:
            admin.delete_document(
                "general", "old", admin.DeleteDocumentRequest(confirm_name="test.md"), session=db
            )
            if removed == "sibling":
                assert f.dedupe_released_at is None
        db.expire_all()
        with pytest.raises(cleaning.ServiceError) as err:
            reopen("general", bid, sid, db)
        assert err.value.status_code == 409
        assert not queued.called and not client.create_document.called
        assert not cleaning.is_batch_active(db, db.get(CleaningBatch, bid))


@pytest.mark.parametrize(
    "usage,settle",
    [
        ({"prompt_tokens": 0, "completion_tokens": 0}, False),
        ({"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 25}, False),
        ({"prompt_tokens": 3, "completion_tokens": 4, "input_tokens": 12}, False),
        ({"prompt_tokens": 3, "completion_tokens": 4, "output_tokens": 2}, False),
        ({"prompt_tokens": 3, "completion_tokens": 4, "input_tokens": True}, False),
        ({"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}, True),
        ({"prompt_tokens": 2, "completion_tokens": 1, "input_tokens": 2, "output_tokens": 1}, True),
        ({"input_tokens": 2, "output_tokens": 1}, True),
    ],
)
def test_realtime_billing_requires_complete_consistent_usage(
    service_db, monkeypatch, usage, settle
):
    from ai_management.model_cleaning import BailianClient

    client = BailianClient(api_key="test", base_url="https://example.invalid")
    response = Mock()
    response.json.return_value = {"usage": usage, "choices": [{"message": {"content": "{}"}}]}
    monkeypatch.setattr(client, "_request", Mock(return_value=response))
    try:
        with service_db() as db:
            b, _, _ = _source(db)
            op = prepare_operation(
                db,
                kind="bailian_realtime_call",
                provider="bailian",
                owner_type="model_task",
                owner_id="task",
                batch_id=b.id,
                request_fingerprint="1" * 64,
                price_version="test",
                price_mode="realtime",
                price_model="qwen-plus",
                input_price_per_million=Decimal("1"),
                output_price_per_million=Decimal("2"),
                price_effective_date="2001-01-01",
                price_valid_until="2099-01-01",
                input_token_ceiling=100,
                output_token_ceiling=100,
            )
            data, receipt = send_admitted_operation(
                db,
                op,
                daily_limit=Decimal("1"),
                sender=lambda: client.chat_json([{"role": "user", "content": "json"}]),
                on_success=lambda value: model._realtime_operation_success(op, value),
            )
            db.refresh(op)
            assert data == {} and op.state == "succeeded"
            assert receipt["usage_complete"] is settle
            if settle:
                assert op.cost_state == "settled" and op.actual_cost == Decimal("0.000004")
            else:
                assert op.cost_state == "held" and op.actual_cost is None
    finally:
        client.close()
