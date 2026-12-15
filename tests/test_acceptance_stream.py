"""No paid calls or real data. Tests exercise the recorded SSE failure modes."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from ai_management.sse import SSEEmitter
from scripts import evaluate_business_e2e as e2e
from scripts import stream_load_test as load


def packet(name, **body):
    data = SSEEmitter("offline")(
        name, dict(sequence="auto", **body) if "sequence" not in body else body
    )
    return data.decode().replace("\n", "\r\n")


def envelope(stream):
    marker = '"sequence": "auto"'
    for i in range(stream.count(marker)):
        stream = stream.replace(marker, f'"sequence": {i + 1}', 1)
    return stream


START = packet("request_started", conversation_id="u1", message_id="m1")
STATUS = packet("status", code="retrieving")
PROGRESS = packet("status", code="progress_answer_started")
FINAL = packet("status", code="final_answer_started")
ANSWER = packet("answer_delta", delta="answer")
END = packet("message_end", status="completed", conversation_id="u1", message_id="m1")


class Fragments(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        for fragment in self.data:
            yield fragment.encode()


def exercise(*parts):
    async def request():
        def handle(_):
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=Fragments(parts),
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await load.one_request(client, base_url="http://localhost", token="", user_id="")

    return asyncio.run(request())


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        (ANSWER + END, True),
        (ANSWER + packet("message_end", status="stopped"), False),
        (END, False),
        (packet("error", message="private"), False),
        (PROGRESS + ANSWER + END, False),
        (ANSWER, False),
        (PROGRESS + ANSWER + FINAL + ANSWER + END, True),
        (ANSWER + END + END, False),
        (ANSWER + END + packet("error", message="private"), False),
        (ANSWER + END.rstrip(), False),
        (ANSWER + packet("message_end"), False),
        (ANSWER + packet("message_end", status="completed", message_id="other"), False),
        (packet("answer_delta", delta="  ") + END, False),
        (packet("answer_delta", delta="event: message_end"), False),
        (packet("answer_delta", delta=None) + END, False),
        (packet("course_cards", items=[]) + ANSWER + END, False),
    ],
)
def test_business_sse_cases(stream, expected):
    result = exercise(envelope(START + STATUS + stream))
    assert result.ok is expected
    assert "private" not in repr(result)


def test_chunk_boundaries_and_tools():
    stream = ": heartbeat\r\n\r\n" + START + STATUS + ANSWER + END
    assert exercise(*envelope(stream)).ok
    obs = e2e.StreamObservation(tool=True)
    tool_status = packet("status", code="generating")
    for i, line in enumerate(
        envelope(START + tool_status + ANSWER + packet("message_end")).splitlines()
    ):
        obs.line(line, i)
    assert obs.accepted()
    assert obs.first_status_ms < obs.first_answer_ms < obs.end_ms
    assert obs.final_text == "answer"
    obs = e2e.StreamObservation(tool=True)
    for line in envelope(
        START + tool_status + ANSWER + packet("message_end", status="stopped")
    ).splitlines():
        obs.line(line, 1)
    assert not obs.accepted()


def test_progress_time_excluded_and_only_real_status_timed():
    obs = e2e.StreamObservation()
    for i, part in enumerate(
        [": ping\r\n\r\n", START, STATUS, PROGRESS, ANSWER, FINAL, ANSWER, END]
    ):
        for line in part.replace('"auto"', str(i)).splitlines():
            obs.line(line, i)
    assert obs.accepted()
    assert (obs.first_status_ms, obs.first_answer_ms, obs.end_ms) == (2, 6, 7)
    assert obs.final_text == "answer"
    assert not exercise(envelope(START + ANSWER + END)).ok
    assert not exercise(START + STATUS + "event: answer_delta\ndata: {}\n\n" + ANSWER + END).ok


def test_e2e_history_and_cleanup_are_checked_without_saving_text():
    progress = packet("answer_delta", delta="private-progress")
    case = {"id": "private-id", "query": "private-text", "must_not_contain": ["private-progress"]}

    def replay(content, removed, deleted=True, code="CONVERSATION_NOT_FOUND", own=True):
        calls = []

        def handle(req):
            calls.append(req.method)
            if req.method == "POST":
                return httpx.Response(
                    200,
                    text=envelope(START + STATUS + PROGRESS + progress + FINAL + ANSWER + END),
                    headers={"Content-Type": "text/event-stream"},
                )
            if req.method == "DELETE":
                return httpx.Response(200, json={"deleted": deleted})
            if "DELETE" in calls and removed:
                return httpx.Response(404, json={"code": code})
            row = dict(
                role="assistant",
                message_id="m1" if own else "other",
                content=content,
                status="completed",
            )
            return httpx.Response(200, json={"items": [row]})

        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            record = e2e.run_case(client, base_url="http://localhost", token="", case=case)
        assert "private" not in json.dumps(record)
        assert "answer_preview" not in record
        assert calls == (
            ["POST", "GET", "DELETE", "GET"] if own and content == "answer" else ["POST", "GET"]
        )
        return record

    assert replay("answer", True)["passed"]
    assert not replay("wrong", True)["passed"]
    assert not replay("answer", False)["passed"]
    assert not replay("answer", True, deleted=False)["passed"]
    assert not replay("answer", True, code="NOT_FOUND")["passed"]
    assert not replay("answer", True, own=False)["passed"]
    assert replay("answer", True)["dify_cleanup"] == "unverified"


def test_load_uses_independent_sessions_and_bounds_timeout(monkeypatch):
    calls = {}

    async def one(client, **kwargs):
        user = kwargs["user_id"]
        first = not calls
        calls[user] = calls.get(user, 0) + 1
        await asyncio.sleep(0.35 if first else 0.008)
        return load.Result(True, 12, 24, first_answer_ms=22, end_ms=23)

    monkeypatch.setattr(load, "one_request", one)
    monkeypatch.setattr(load, "admit_http", lambda **kw: "offline")
    args = SimpleNamespace(
        duration_seconds=0.21,
        concurrency=2,
        base_url="http://localhost",
        token="",
        timeout_seconds=0.25,
    )
    result = asyncio.run(load.run(args))
    assert len(calls) == 2
    assert len([n for n in calls.values() if n > 1]) == 1
    assert result["failed"] == 1
    assert result["first_status_p95_ms"] == 12
    assert result["first_answer_p95_ms"] == 22
    assert result["end_p95_ms"] == 23
    assert result["sample_errors"] == ["TimeoutError"]
    assert result["measurement"] == "client"
    assert e2e.percentile([1.0] * 19 + [10.0, 30.0], 0.95) == 10


def test_server_timer_preserves_body_and_excludes_heartbeat():
    ticks = iter([0.0, 0.1, 0.14, 0.17, 0.22, 0.25])
    replies, timings = [], []
    start, status, answer, end, _ = envelope(START + STATUS + ANSWER + END).split("\r\n\r\n")
    parts = [
        ": heartbeat\r\n\r\n",
        start + "\r\n\r\n" + status[:9],
        status[9:] + "\r\n\r\n",
        answer + "\r\n\r\n",
        end + "\r\n\r\n",
    ]

    async def app(scope, receive, send):
        for i, part in enumerate(parts):
            await send({"type": "http.response.body", "body": part.encode(), "more_body": i < 4})

    async def send(event):
        replies.append(event["body"])

    measured = load.MeasureStatus(app, timings.append, clock=lambda: next(ticks))
    asyncio.run(measured({"type": "http", "path": "/internal/v1/business/chat"}, None, send))
    assert timings == [pytest.approx(170)]
    assert b"".join(replies).decode() == "".join(parts)


def test_sse_rejects_extra_and_inconsistent_frames():
    for event in (
        packet("unpublished_event"),
        packet("status", code="other", sequence=5),
        packet("status", code="other", schema_version="3"),
        packet("status", code="other", request_id="wrong"),
    ):
        assert not exercise(envelope(START + STATUS + event + ANSWER + END)).ok
    assert not exercise(envelope(START + packet("status", code="task_started") + ANSWER + END)).ok
    clean = envelope(START + STATUS + ANSWER + END)
    for part in ('"schema_version": "2.0", ', '"sequence": 1, ', '"request_id": "offline", '):
        assert part in clean
        assert not exercise(clean.replace(part, "")).ok
    assert not exercise(clean.replace('"sequence": 1', '"sequence": true')).ok
