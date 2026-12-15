import httpx
import pytest

from ai_management.cleaning import _preflight_local_duplicates, is_batch_active
from ai_management.models import CleaningBatch, CleaningFile, CleaningOperation
from knowledge_cleaner.dify import DifyKnowledgeClient


def _batch(session, status="completed"):
    batch = CleaningBatch(
        strategy_code="standard_document",
        knowledge_base_code="general",
        status=status,
    )
    session.add(batch)
    session.flush()
    return batch


@pytest.mark.parametrize(
    "kind,state,cost,active",
    [
        ("bailian_realtime_call", "prepared", "none", False),
        ("bailian_realtime_call", "unknown", "none", True),
        ("bailian_realtime_call", "prepared", "held", True),
        ("dify_document_create", "prepared", "none", True),
    ],
)
def test_batch_slot_after_never_sent_model_attempt(service_db, kind, state, cost, active):
    with service_db() as session:
        batch = _batch(session)
        session.add(
            CleaningOperation(
                operation_key="c" * 64,
                operation_token="model-check",
                kind=kind,
                owner_type="model_task",
                owner_id="task",
                batch_id=batch.id,
                request_fingerprint="d" * 64,
                state=state,
                cost_state=cost,
            )
        )
        session.flush()
        assert is_batch_active(session, batch) is active


@pytest.mark.parametrize(
    "old_state, expected",
    [
        ("review_required", "pending"),
        ("excluded", "pending"),
        ("processing", "excluded"),
        ("succeeded", "excluded"),
    ],
)
def test_failed_review_does_not_block_upload(service_db, old_state, expected):
    with service_db() as session:
        old, new = _batch(session), _batch(session, "pending")
        for batch, status in ((old, old_state), (new, "pending")):
            row = CleaningFile(
                batch_id=batch.id,
                original_filename="sample.md",
                storage_filename="sample.md",
                extension=".md",
                size_bytes=32,
                source_sha256="e" * 64,
                status=status,
                stage="upload",
            )
            session.add(row)
        session.flush()
        _preflight_local_duplicates(session=session, knowledge_base_code="general", rows=[row])
        assert row.status == expected


@pytest.mark.parametrize("always_fails", [False, True])
def test_index_poll_retries_same_read_once(always_fails):
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if always_fails or len(calls) == 1:
            raise httpx.RemoteProtocolError("disconnected", request=request)
        return httpx.Response(200, json={"indexing_status": "completed"})

    client = DifyKnowledgeClient(
        "https://dify.example/v1",
        "fixture",
        "dataset",
        transport=httpx.MockTransport(handler),
    )
    try:
        if always_fails:
            with pytest.raises(httpx.RemoteProtocolError):
                client.wait_for_indexing(document_id="doc", timeout_seconds=2, interval=0)
        else:
            client.wait_for_indexing(document_id="doc", timeout_seconds=2, interval=0)
    finally:
        client.close()
    assert calls == [("GET", "/v1/datasets/dataset/documents/doc")] * 2


def test_expired_price_blocks_send_and_is_not_a_model_contract_error(service_db):
    from decimal import Decimal

    from ai_management.cleaning_operations import ModelPriceWindowError, send_admitted_operation
    from ai_management.models import CleaningDocument
    from ai_management.workers.tasks.model_cleaning import (
        _apply_source_markdown_fallback,
        _mark_contract_failure,
    )

    with service_db() as session:
        batch = _batch(session)
        op = CleaningOperation(
            operation_key="1" * 64,
            operation_token="expired-price",
            kind="bailian_realtime_call",
            owner_type="model_task",
            owner_id="task",
            batch_id=batch.id,
            request_fingerprint="4" * 64,
            price_model="example",
            price_mode="realtime",
            price_version="fixture",
            price_effective_date="2000-01-01",
            price_valid_until="2000-01-02",
            input_price_per_million=Decimal("1"),
            output_price_per_million=Decimal("1"),
        )
        session.add(op)
        session.flush()
        with pytest.raises(ModelPriceWindowError) as raised:
            send_admitted_operation(
                session,
                op,
                daily_limit=Decimal("4"),
                sender=lambda: pytest.fail("unadmitted operation must not call the provider"),
            )
        assert (op.sent_at, op.cost_state) == (None, "none")
        document = CleaningDocument()
        _mark_contract_failure(document, raised.value, final=True)
        assert not _apply_source_markdown_fallback(
            document,
            "zsxq_post",
            source_markdown="source",
            source_metadata={},
            source_chunking={},
        )
        assert (document.status, document.error_code) == ("failed", "MODEL_PRICE_WINDOW_INVALID")


def test_current_length_rule_does_not_replace_explicit_review(monkeypatch):
    from ai_management.cleaning import content_review_reason, review_policy_snapshot

    strategy = "xiaobot_post"
    policy = review_policy_snapshot(strategy)
    policy.update(enabled=True, review_required_enabled=True, min_chars=200, force_review=False)
    metadata = {"_cleaning_review_policy": policy}
    assert content_review_reason("Short, substantive example", strategy, metadata) is None
    policy["force_review"] = True
    assert content_review_reason("Short, substantive example", strategy, metadata)[0] == (
        "CONFIG_REVIEW_REQUIRED"
    )


@pytest.mark.parametrize(
    "reason,force,expected",
    [
        ("ambiguous_evidence", False, "shard_pending"),
        ("ambiguous_evidence", True, "failed"),
        ("privacy_uncertain", False, "failed"),
    ],
)
def test_validated_post_soft_label_is_not_a_second_block(reason, force, expected):
    from ai_management.model_cleaning import PromptRequest
    from ai_management.models import CleaningDocument
    from ai_management.workers.tasks.model_cleaning import (
        _apply_model_payload,
        _apply_source_markdown_fallback,
    )

    metadata = {
        "_cleaning_review_policy": {
            "enabled": True,
            "review_required_enabled": True,
            "length_is_advisory": True,
            "force_review": force,
            "min_chars": 200,
        }
    }
    document = CleaningDocument(
        id="doc",
        file_id="file",
        sequence=1,
        title="Customer interview",
        status="model_processing",
        metadata_json=metadata,
        audit_json={},
    )
    request = PromptRequest(
        strategy_code="zsxq_post",
        item_id="doc",
        content_sha256="a" * 64,
        title=document.title,
        blocks={"b001": "Interview customers before changing positioning."},
    )
    payload = {
        "disposition": "review",
        "business_relevance": "ambiguous",
        "reason_code": reason,
        "keep_block_ids": ["b001"],
        "drop_block_ids": [],
        "topic": "",
        "time_sensitive": False,
        "confidence": 0.4,
        "knowledge_units": [
            {
                "unit_id": "u001",
                "title": "Customer interview",
                "topic": "",
                "problem": "Unclear positioning",
                "conclusion": "Interview customers first",
                "reasoning": "The source orders the actions.",
                "applicable_conditions": [],
                "actions": ["Interview customers"],
                "risks_or_limits": [],
                "source_block_ids": ["b001"],
            }
        ],
    }
    _apply_model_payload(document, "zsxq_post", request, payload)
    assert document.status == expected
    if not force and reason == "ambiguous_evidence":
        assert not _apply_source_markdown_fallback(
            document,
            "zsxq_post",
            source_markdown="original",
            source_metadata=metadata,
            source_chunking={},
        )
        assert document.status == "shard_pending"
        assert document.audit_json["validated_post_review_accepted"]


def test_consultation_retry_hint_requires_literal_source_quote():
    from ai_management.workers.tasks.model_cleaning import _model_contract_retry_hint

    hint = _model_contract_retry_hint(ValueError("咨询案例1存在无法回溯的证据引用"))
    assert "evidence.quote" in hint and "逐字" in hint


def test_poll_recovers_independent_disconnects_without_recreating():
    events = iter(["reset", "indexing", "reset", "completed"])
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        event = next(events)
        if event == "reset":
            raise httpx.ReadError("reset", request=request)
        return httpx.Response(200, json={"indexing_status": event})

    client = DifyKnowledgeClient(
        "https://dify.example/v1", "fixture", "ds", transport=httpx.MockTransport(handler)
    )
    try:
        client.wait_for_indexing(document_id="same", timeout_seconds=2, interval=0)
    finally:
        client.close()
    assert seen == [("GET", "/v1/datasets/ds/documents/same")] * 4


def test_post_prompt_constrains_long_sources_before_retry():
    from ai_management.model_cleaning import PromptRequest, build_prompt_messages

    blocks = {f"b{i:03d}": "来源" for i in range(1, 103)}
    request = PromptRequest("xiaobot_post", "item", "a" * 64, "测试", blocks)
    messages = build_prompt_messages(request)
    assert "最多 50" in messages[0]["content"]
    assert "阿拉伯数字" in messages[0]["content"]
    assert "b001..b102" in messages[0]["content"]
    assert "102 个来源块" in messages[1]["content"]
    assert "b102" in messages[1]["content"]


@pytest.mark.parametrize(
    ("key", "value"),
    [("conclusion", "1"), ("title", "999"), ("reasoning", "2"), ("problem", "15")],
)
def test_post_numbers_require_whole_evidence_tokens(key, value):
    from ai_management.model_cleaning import validate_semantic_response

    unit = {"unit_id": "u", "title": "访谈", "source_block_ids": ["b"], "conclusion": "访谈"}
    payload = {
        "disposition": "keep",
        "business_relevance": "direct",
        "reason_code": "method",
        "keep_block_ids": ["b"],
        "drop_block_ids": [],
        "time_sensitive": False,
        "confidence": 0.9,
        "knowledge_units": [unit],
    }
    source = {"b": "访谈上限为10次，预算为2.5元，增长15%。"}
    unit[key] = f"上限{value}次"
    with pytest.raises(ValueError, match="未支持的数字"):
        validate_semantic_response(
            "xiaobot_post", payload, available_block_ids=set(source), source_blocks=source
        )
    unit[key] = source["b"]
    validate_semantic_response(
        "xiaobot_post", payload, available_block_ids=set(source), source_blocks=source
    )


@pytest.mark.parametrize(
    ("keep", "drop", "cited", "ok"),
    [
        (["b001..b003", "b005"], ["b004"], ["b002"], True),
        (["b001", "b002", "b003", "b005"], ["b004"], ["b002"], True),
        (["b001..b003"], ["b004"], ["b002"], False),
        (["b001..b003"], ["b003..b005"], ["b002"], False),
        (["b001..b005"], [], ["b001..b003"], False),
        (["b001..b003", "b005"], ["b004"], ["b004"], False),
        (["b003..b001", "b005"], ["b004"], ["b002"], False),
        (["b001..b999999999"], [], ["b002"], False),
    ],
)
def test_post_partition_ranges_are_lossless_and_not_evidence(keep, drop, cited, ok):
    from ai_management.model_cleaning import validate_semantic_response

    blocks = {f"b{i:03d}": "核对客户意愿" for i in range(1, 6)}
    unit = {
        "unit_id": "u",
        "title": "访谈",
        "conclusion": "核对客户意愿",
        "source_block_ids": cited,
    }
    payload = {
        "disposition": "keep",
        "business_relevance": "direct",
        "reason_code": "method",
        "keep_block_ids": keep,
        "drop_block_ids": drop,
        "time_sensitive": False,
        "confidence": 0.9,
        "knowledge_units": [unit],
    }

    def run():
        return validate_semantic_response(
            "xiaobot_post", payload, available_block_ids=set(blocks), source_blocks=blocks
        )

    if ok:
        assert run().keep_block_ids == ["b001", "b002", "b003", "b005"]
        assert payload["keep_block_ids"] == keep
        del blocks["b002"]
    with pytest.raises(ValueError):
        run()


def test_compact_partition_retry_does_not_resend_invalid_ids():
    from ai_management.workers.tasks.model_cleaning import _post_evidence_retry_hint

    hint = _post_evidence_retry_hint(ValueError("来源分类区间越界或重复"), "xiaobot_post")
    assert "区间" in hint and "source_block_ids" in hint


@pytest.mark.parametrize("strategy", ["wechat_public_account_cognition", "zsxq_post"])
def test_range_correction_never_applies_to_other_post_strategies(strategy):
    from ai_management.workers.tasks.model_cleaning import _post_evidence_retry_hint

    error = ValueError("knowledge_unit引用未知来源块：['b001..b002']")
    assert not _post_evidence_retry_hint(error, strategy)
    assert _post_evidence_retry_hint(error, "xiaobot_post")


def test_correction_partition_requires_explicit_exceptions_and_exact_bounds():
    from ai_management.model_cleaning import validate_semantic_response

    blocks = {f"b{i:03d}": "渠道" for i in range(1, 5)}
    payload = {
        "disposition": "keep",
        "business_relevance": "direct",
        "reason_code": "method",
        "keep_block_ids": ["b001..b004!drop"],
        "drop_block_ids": ["b002"],
        "time_sensitive": False,
        "confidence": 0.9,
        "knowledge_units": [
            {"unit_id": "u", "title": "渠道", "conclusion": "渠道", "source_block_ids": ["b003"]}
        ],
    }

    def run(**changes):
        return validate_semantic_response(
            "xiaobot_post",
            {**payload, **changes},
            available_block_ids=set(blocks),
            source_blocks=blocks,
            correction=True,
        )

    with pytest.raises(ValueError):
        validate_semantic_response(
            "xiaobot_post", payload, available_block_ids=set(blocks), source_blocks=blocks
        )
    assert run().keep_block_ids == ["b001", "b003", "b004"]
    with pytest.raises(ValueError):
        run(drop_block_ids=["b001..b004"], knowledge_units=[])
    excluded = run(
        disposition="exclude", keep_block_ids=[], drop_block_ids=["b001..b004"], knowledge_units=[]
    )
    assert excluded.keep_block_ids == []
    assert payload["keep_block_ids"] == ["b001..b004!drop"]
    for drops in (["b005"], ["b002", "b002"], ["b003"], ["b001..b004"]):
        with pytest.raises(ValueError):
            run(drop_block_ids=drops)
    for keep in (["b001..b003!drop"], ["b001..b004!drop", "b003"], ["b001..b004"], ["b003"]):
        with pytest.raises(ValueError):
            run(keep_block_ids=keep)
    del blocks["b004"]
    with pytest.raises(ValueError):
        run()


def test_correction_template_restricts_compact_marker_to_xiaobot_retry():
    from ai_management.model_cleaning import PromptRequest, build_prompt_messages

    for code in ("xiaobot_post", "zsxq_post", "wechat_public_account_cognition"):
        req = PromptRequest(code, "item", "a" * 64, "测试", {"b001": "内容", "b002": "内容"})
        assert "!drop" not in build_prompt_messages(req)[0]["content"]
        prompt = build_prompt_messages(req, repair_hint="证据纠正")[0]["content"]
        assert ("b001..b002!drop" in prompt) == (code == "xiaobot_post")


def test_retry_example_uses_actual_bounds_without_conflicting_flat_list():
    import json

    from ai_management.model_cleaning import PromptRequest, build_prompt_messages

    req = PromptRequest(
        "xiaobot_post", "item", "a" * 64, "测试", {f"b{i:04d}": "内容" for i in range(7, 95)}
    )
    text = build_prompt_messages(req, repair_hint="核对证据")[0]["content"]
    assert text.count("返回格式示例：") == 1
    example = json.loads(text.split("返回格式示例：")[-1])
    assert example["keep_block_ids"] == ["b0007..b0094!drop"]
    assert set(example["knowledge_units"][0]["source_block_ids"]).issubset(req.blocks)
    assert "不写阿拉伯数字" in text
