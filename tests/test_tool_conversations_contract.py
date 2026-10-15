from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from ai_management.main import app
from ai_management.models import ExternalDeletionTask, ToolConversation
from ai_management.schemas import MomentsRunRequest, WritingRunRequest
from ai_management.security import user_hash
from ai_management.services import tool_conversations
from ai_management.services.tool_conversations import is_reset_intent
from ai_management.timeutil import BUSINESS_TIMEZONE

HEADERS = {
    "X-Internal-Token": "test-internal-token",
    "X-User-Id": "tool-contract-user",
}


@pytest.mark.parametrize(
    "payload",
    [
        {"inputs": {"request": "x"}, "bad_top_level": True},
        {"inputs": {"request": "x", "conversation_id": "nested"}, "conversation_id": "local"},
        {"inputs": {"request": "x", "type": "sales"}, "conversation_id": "local"},
    ],
)
def test_moments_run_rejects_unknown_or_control_fields(payload):
    with pytest.raises(ValidationError):
        MomentsRunRequest.model_validate(payload)


@pytest.mark.parametrize(
    "payload",
    [
        {"inputs": {"request": "x"}, "bad_top_level": True, "conversation_id": "local"},
        {"inputs": {"request": "x", "conversation_id": "nested"}, "conversation_id": "local"},
        {"inputs": {"request": "x", "type": "polish"}, "conversation_id": "local"},
        {"inputs": {"request": "x", "format": "公众号"}, "conversation_id": "local"},
        {
            "inputs": {"request": "x", "output_format": "article"},
            "conversation_id": "local",
        },
    ],
)
def test_writing_run_rejects_unknown_or_control_fields(payload):
    with pytest.raises(ValidationError):
        WritingRunRequest.model_validate(payload)


def test_run_requires_top_level_local_conversation_id():
    with pytest.raises(ValidationError):
        MomentsRunRequest.model_validate({"inputs": {"request": "x"}})
    with pytest.raises(ValidationError):
        WritingRunRequest.model_validate({"inputs": {"request": "x"}})


@pytest.mark.parametrize(
    "phrase",
    ["新对话", "开启新对话", "开始新对话", "新建对话", "重新开始对话", "重新开启对话", "重开对话"],
)
def test_reset_intent_accepts_only_approved_phrases(phrase):
    assert is_reset_intent(phrase)
    assert is_reset_intent(f"  {phrase}。 ")


@pytest.mark.parametrize(
    "phrase", ["请开启一个新会话", "创建新会话", "开始写一篇新文章", "重新开始会话"]
)
def test_reset_intent_does_not_accept_unapproved_variants(phrase):
    assert not is_reset_intent(phrase)


def test_current_lazily_expires_previous_beijing_day_and_queues_exact_delete(
    service_db, monkeypatch
):
    business_day = datetime.now(BUSINESS_TIMEZONE).date()
    yesterday = datetime.combine(
        business_day - timedelta(days=1),
        datetime.min.time(),
        tzinfo=BUSINESS_TIMEZONE,
    ).astimezone(timezone.utc)
    with service_db() as session:
        row = ToolConversation(
            user_hash=user_hash("user"),
            kind="moments",
            tool_type="sales",
            dify_conversation_id="dify-expired",
            last_active_at=yesterday,
        )
        session.add(row)
        session.commit()
        monkeypatch.setattr(tool_conversations, "business_today", lambda: business_day)
        assert tool_conversations.current(session, "user", "moments")["conversation_id"] is None
        assert session.scalar(select(ToolConversation).where(ToolConversation.id == row.id)) is None
        task = session.scalar(
            select(ExternalDeletionTask).where(
                ExternalDeletionTask.kind == "dify_tool_conversation",
                ExternalDeletionTask.external_id == "dify-expired",
            )
        )
        assert task is not None


def test_tool_create_is_blocked_by_user_ownership_gate(service_db):
    from ai_management.errors import ServiceError

    with service_db() as session:
        key = tool_conversations.user_ownership_lock_key(user_hash("user"))
        with tool_conversations.cache.lock(key, ttl=600) as held:
            assert held.acquired
            with pytest.raises(ServiceError) as error:
                tool_conversations.create(session, "user", "moments", "sales")
            assert error.value.code == "CONFLICT"


def test_tool_create_rejects_type_format_change_after_integrity_recovery(service_db, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    with service_db() as session:
        existing = ToolConversation(
            user_hash=user_hash("race-user"),
            kind="writing",
            tool_type="expand",
            output_format="article",
        )
        session.add(existing)
        session.commit()
        monkeypatch.setattr(
            session,
            "commit",
            lambda: (_ for _ in ()).throw(IntegrityError("race", {}, None)),
        )
        with pytest.raises(Exception) as error:
            tool_conversations.create(
                session,
                "race-user",
                "writing",
                "polish",
                "wechat_public_account",
            )
        assert getattr(error.value, "code", None) == "CONFLICT"


def test_reset_route_closes_current_session_and_old_path_is_not_found(service_db):
    with TestClient(app) as client:
        created = client.post(
            "/internal/v1/tools/writing/conversations",
            headers=HEADERS,
            json={"type": "expand", "output_format": "wechat_public_account"},
        )
        assert created.status_code == 200
        conversation_id = created.json()["conversation_id"]
        reset = client.post(
            f"/internal/v1/tools/writing/conversations/{conversation_id}/reset",
            headers=HEADERS,
        )
        assert reset.status_code == 200
        assert reset.json()["conversation_id"] is None
        current = client.get("/internal/v1/tools/writing/conversations/current", headers=HEADERS)
        assert current.json()["conversation_id"] is None
        old_path = client.post("/internal/v1/tools/writing/conversations/reset", headers=HEADERS)
        assert old_path.status_code == 404


def test_reset_phrase_returns_sse_without_calling_dify(service_db, monkeypatch):
    from ai_management.api.routers import tools

    class FailingDify:
        def __init__(self, *_args):
            raise AssertionError("reset phrase must not call Dify")

    monkeypatch.setattr(tools, "DifyAppClient", FailingDify)
    with TestClient(app) as client:
        created = client.post(
            "/internal/v1/tools/moments/conversations",
            headers=HEADERS,
            json={"type": "sales"},
        )
        response = client.post(
            "/internal/v1/tools/moments/run",
            headers=HEADERS,
            json={
                "conversation_id": created.json()["conversation_id"],
                "inputs": {"request": "新对话"},
            },
        )
    assert response.status_code == 200
    assert "已开启新会话" in response.text


def test_tool_chat_without_terminal_is_error_and_cleans_task_cache(service_db, monkeypatch):
    from ai_management.api.routers import tools
    from ai_management.cache import cache

    class FakeDifyClient:
        def __init__(self, *_args):
            pass

        def stream_chat(self, **_kwargs):
            yield {
                "event": "message",
                "task_id": "tool-task-no-terminal",
                "data": {"answer": "部分回答"},
            }

    monkeypatch.setattr(tools, "DifyAppClient", FakeDifyClient)
    with TestClient(app) as client:
        created = client.post(
            "/internal/v1/tools/moments/conversations",
            headers=HEADERS,
            json={"type": "sales"},
        )
        response = client.post(
            "/internal/v1/tools/moments/run",
            headers=HEADERS,
            json={
                "conversation_id": created.json()["conversation_id"],
                "inputs": {"request": "终态缺失测试"},
            },
        )

    assert response.status_code == 200
    assert "event: error" in response.text
    assert "event: message_end" not in response.text
    assert cache.get_json("ai:tool-task:tool-task-no-terminal") is None


@pytest.mark.parametrize("status", ["running", "unknown"])
def test_tool_chat_unknown_or_nonterminal_status_is_error(service_db, monkeypatch, status):
    from ai_management.api.routers import tools

    class FakeDifyClient:
        def __init__(self, *_args):
            pass

        def stream_chat(self, **_kwargs):
            yield {
                "event": "message_end",
                "task_id": f"tool-task-{status}",
                "data": {"status": status},
            }

    monkeypatch.setattr(tools, "DifyAppClient", FakeDifyClient)
    with TestClient(app) as client:
        created = client.post(
            "/internal/v1/tools/moments/conversations",
            headers=HEADERS,
            json={"type": "sales"},
        )
        response = client.post(
            "/internal/v1/tools/moments/run",
            headers=HEADERS,
            json={
                "conversation_id": created.json()["conversation_id"],
                "inputs": {"request": "无效终态测试"},
            },
        )

    assert response.status_code == 200
    assert "event: error" in response.text
    assert "message_end" not in response.text


def test_workflow_non_mapping_outputs_is_structured_error():
    from ai_management.api.routers.tools import _workflow_stream

    class FakeDifyClient:
        def stream_workflow(self, **_kwargs):
            yield {
                "event": "workflow_finished",
                "task_id": "workflow-invalid-outputs",
                "data": {"status": "succeeded", "outputs": []},
            }

    body = b"".join(
        _workflow_stream(
            client=FakeDifyClient(),
            inputs={},
            anonymous_user="anonymous",
            request_id="request-workflow-invalid-outputs",
            entry="writing_advisor",
        )
    ).decode()

    assert "event: error" in body
    assert "message_end" not in body


def test_workflow_failed_terminal_is_structured_error_and_cleans_task_cache():
    from ai_management.api.routers.tools import _workflow_stream
    from ai_management.cache import cache

    class FakeDifyClient:
        def stream_workflow(self, **_kwargs):
            yield {"event": "workflow_started", "task_id": "workflow-failed"}
            yield {
                "event": "workflow_finished",
                "task_id": "workflow-failed",
                "data": {"status": "failed", "outputs": {}},
            }

        def stop_workflow(self, *_args):
            raise AssertionError("failed workflow should not be stopped")

    body = b"".join(
        _workflow_stream(
            client=FakeDifyClient(),
            inputs={},
            anonymous_user="anonymous",
            request_id="request-workflow-failed",
            entry="writing_advisor",
        )
    ).decode()

    assert "event: error" in body
    assert "message_end" not in body
    assert cache.get_json("ai:tool-task:workflow-failed") is None


def test_workflow_finished_stopped_with_exact_stop_marker_emits_one_terminal():
    from ai_management.api.routers.tools import _workflow_stream
    from ai_management.cache import cache

    class FakeDifyClient:
        def stream_workflow(self, **_kwargs):
            yield {
                "event": "workflow_finished",
                "task_id": "workflow-finished-stopped",
                "data": {"status": "stopped", "outputs": {}},
            }

    cache.set_json(
        "ai:tool-task-stopped:workflow-finished-stopped:anonymous",
        {"confirmed": True},
        ttl=600,
    )
    body = b"".join(
        _workflow_stream(
            client=FakeDifyClient(),
            inputs={},
            anonymous_user="anonymous",
            request_id="request-workflow-finished-stopped",
            entry="writing_advisor",
        )
    ).decode()

    assert body.count("event: message_end") == 1
    assert '"status": "stopped"' in body
    assert "event: error" not in body


def test_workflow_eof_without_terminal_is_structured_error_and_cleans_task_cache():
    from ai_management.api.routers.tools import _workflow_stream
    from ai_management.cache import cache

    class FakeDifyClient:
        def stream_workflow(self, **_kwargs):
            yield {
                "event": "text_chunk",
                "task_id": "workflow-eof",
                "data": {"text": "部分结果"},
            }

    body = b"".join(
        _workflow_stream(
            client=FakeDifyClient(),
            inputs={},
            anonymous_user="anonymous",
            request_id="request-workflow-eof",
            entry="writing_advisor",
        )
    ).decode()

    assert "event: answer_delta" in body
    assert "event: error" in body
    assert "message_end" not in body
    assert cache.get_json("ai:tool-task:workflow-eof") is None


def test_tool_stop_without_owned_mapping_makes_zero_external_calls(monkeypatch):
    from ai_management.api.routers import tools
    from ai_management.cache import cache

    calls = []

    class FakeClient:
        def __init__(self, *_args):
            calls.append("construct")

    monkeypatch.setattr(tools, "DifyAppClient", FakeClient)
    cache.delete("ai:tool-task:unknown-stop")
    with pytest.raises(Exception) as caught:
        tools.stop_tool("unknown-stop", "user-unknown")
    assert getattr(caught.value, "status_code", None) == 404
    assert calls == []


def test_tool_workflow_generic_exception_is_sanitized():
    from ai_management.api.routers.tools import _workflow_stream

    class FakeClient:
        def stream_workflow(self, **_kwargs):
            raise RuntimeError("secret-provider-payload")

    body = b"".join(
        _workflow_stream(
            client=FakeClient(),
            inputs={},
            anonymous_user="anonymous",
            request_id="generic-error",
            entry="writing_advisor",
        )
    ).decode()
    assert "DIFY_UNAVAILABLE" in body
    assert "secret-provider-payload" not in body
