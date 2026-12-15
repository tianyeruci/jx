"""Regression tests for finite streaming concurrency and dependency failures."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError, TimeoutError

from ai_management.api.routers import business
from ai_management.dify import DifyAppClient
from ai_management.errors import ServiceError
from ai_management.main import create_app

HEADERS = {"X-Internal-Token": "test-internal-token", "X-User-Id": "test-admission"}
PATH = "/internal/v1/business/chat"


def test_wait_is_bounded_and_cancelled_waiters_do_not_steal_slots():
    from ai_management.chat_stream import ChatAdmission

    async def scenario():
        gate = ChatAdmission(limit=1, waiting=1, timeout=0.12)
        entered = []

        async def stream():
            async with gate.reserve():
                entered.append(1)

        async with gate.reserve():
            queued = asyncio.create_task(stream())
            await asyncio.sleep(0.01)
            assert not entered and not queued.done()
            with pytest.raises(ServiceError) as raised:
                await stream()
            assert not queued.done() and raised.value.status_code == 429
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            with pytest.raises(ServiceError) as raised:
                await asyncio.wait_for(stream(), 0.5)
            assert raised.value.code == "DIFY_RATE_LIMITED" and raised.value.retryable
            next_up = asyncio.create_task(stream())
            await asyncio.sleep(0.01)
            assert not entered and not next_up.done()
        await asyncio.wait_for(next_up, 0.5)
        assert entered == [1]
        with pytest.raises(RuntimeError):
            async with gate.reserve():
                raise RuntimeError()
        await stream()
        assert entered == [1, 1]

    asyncio.run(scenario())


def test_single_budget_across_tools_and_chat_until_end_of_body(service_db, monkeypatch):
    from ai_management.chat_stream import ChatAdmission

    blocked = threading.Event()
    finish = threading.Event()
    called = []

    def stream(self, **kw):
        called.append(1)
        yield {"event": "message", "task_id": "active", "answer": "一次模拟"}
        blocked.set()
        assert finish.wait(timeout=8)
        yield {"event": "message_end"}

    monkeypatch.setattr(DifyAppClient, "stream_chat", stream)
    app = create_app()
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        app.state.chat_admission = ChatAdmission(limit=1, waiting=0, timeout=0.15)
        pending = pool.submit(client.post, PATH, json={"query": "会话一"}, headers=HEADERS)
        try:
            assert blocked.wait(timeout=5)
            for role in ("moments", "writing", "business"):
                path, data = PATH, {"query": "会话二"}
                if role != "business":
                    base = "/internal/v1/tools/" + role
                    r = client.post(
                        base + "/conversations",
                        headers=HEADERS,
                        json={"type": "expand" if role == "writing" else "seeding"},
                    )
                    path = base + "/run"
                    data = {
                        "conversation_id": r.json()["conversation_id"],
                        "inputs": {"request": "调用"},
                    }
                reply = client.post(path, json=data, headers=HEADERS)
                assert reply.status_code == 429
                payload = reply.json()
                assert set(payload) == {"code", "message", "request_id", "retryable"}
                assert payload["code"] == "DIFY_RATE_LIMITED" and payload["retryable"]
                assert payload["request_id"] == reply.headers["x-request-id"]
            assert client.get("/health/live").status_code == 200
            assert client.post(PATH + "/absent/stop", headers=HEADERS).status_code == 404
            assert client.post(PATH, json={"query": "no"}, headers={}).status_code in {401, 403}
            assert called == [1]
        finally:
            finish.set()
        assert "event: message_end" in pending.result().text
        assert (
            "event: message_end"
            in client.post(PATH, json={"query": "会话三"}, headers=HEADERS).text
        )
        assert called == [1, 1]


@pytest.mark.parametrize(
    "err", [OperationalError("control", {}, OSError("hidden")), TimeoutError("hidden")]
)
def test_db_unavailable_is_retryable_with_existing_error_shape(service_db, monkeypatch, err):
    def fail(*a, **kw):
        raise err

    monkeypatch.setattr(business, "prepare_business_chat", fail)
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        response = client.post(PATH, json={"query": "测试"}, headers=HEADERS)
    assert response.status_code == 503 and "hidden" not in response.text
    payload = response.json()
    assert set(payload) == {"code", "message", "request_id", "retryable"}
    assert (
        payload["retryable"] is True and payload["request_id"] == response.headers["x-request-id"]
    )


def test_redis_loss_does_not_enable_uncoordinated_work_in_production(service_db, monkeypatch):
    from ai_management.cache import cache
    from ai_management.config import get_settings

    class Offline:
        def __getattr__(self, method):
            def down(*a, **kw):
                raise ConnectionError("offline")

            return down

    config = get_settings()
    monkeypatch.setattr(config, "app_env", "production")
    remote = []
    monkeypatch.setattr(DifyAppClient, "parameters", lambda *a, **kw: {})
    monkeypatch.setattr(DifyAppClient, "stream_chat", lambda *a, **kw: remote.append(True))
    monkeypatch.setattr(cache, "_client", Offline())
    with TestClient(create_app()) as client:
        assert client.get("/health/live").status_code == 200
        ready = client.get("/health/ready")
        assert ready.status_code == 503 and not ready.json()["redis"]
        result = client.post(PATH, headers=HEADERS, json={"query": "测试"})
        assert result.status_code in {409, 503} and result.json()["retryable"]
        assert not remote


def test_stops_sent_before_task_id_is_known_are_not_lost():
    from ai_management.chat_stream import StreamControl

    observed = []
    control = StreamControl()
    control.disconnect()
    control.register(lambda: observed.append(1))
    control.disconnect()
    assert observed == [1]
    second = StreamControl()
    second.register(lambda: observed.append(2))
    second.complete()
    second.disconnect()
    assert observed == [1]


def test_first_commit_has_bounded_parallelism_and_releases_before_stream(service_db, monkeypatch):
    app = create_app()
    lock = threading.Lock()
    release = threading.Event()
    four = threading.Event()
    excess = threading.Event()
    stream = threading.Event()
    six = threading.Event()
    active = peak = seen = 0

    def body():
        nonlocal seen
        with lock:
            seen += 1
            if seen == 6:
                six.set()
        assert stream.wait(10)
        yield b"done"

    def slow(*args, **kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(active, peak)
            if active >= 4:
                four.set()
            if active > 4:
                excess.set()
        try:
            assert release.wait(8)
            return body()
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(business, "prepare_business_chat", slow)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=6) as pool:
        fs = [
            pool.submit(client.post, PATH, json={"query": "test"}, headers=HEADERS)
            for _ in range(6)
        ]
        try:
            assert four.wait(4)
            assert not excess.wait(0.1)
            release.set()
            assert six.wait(5)
            assert client.get("/health/live").status_code == 200
        finally:
            release.set()
            stream.set()
        assert all(f.result().status_code == 200 for f in fs)
    assert peak == 4 and active == 0


def test_preparation_wait_has_a_deadline_and_exception_releases_capacity():
    from ai_management.chat_stream import ChatAdmission

    gate = ChatAdmission(limit=1, waiting=0, timeout=0.02)
    with pytest.raises(RuntimeError):
        with gate.prepare_business():
            with pytest.raises(ServiceError) as rejected:
                with gate.prepare_business():
                    pytest.fail("unexpected entry")
            assert rejected.value.status_code == 429 and rejected.value.retryable
            raise RuntimeError("interrupted")
    with gate.prepare_business():
        pass
