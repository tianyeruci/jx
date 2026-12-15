"""No model, credential, real network or private test data is used here."""

from datetime import date

import pytest

from scripts.acceptance_budget import Blocked, Campaign
from scripts.acceptance_provider import Meter, quote, usage_units

DAY = date(2026, 12, 14)
REQUEST = dict(
    model="qwen-plus",
    messages=[{"role": "user", "content": "probe"}],
    max_tokens=12000,
    enable_thinking=False,
)
MODEL = dict(
    model="qwen3.7-plus",
    model_type="llm",
    prompt_messages=[{"role": "user", "content": "probe"}],
    model_parameters={"max_tokens": 4096, "enable_thinking": False},
)
VECTOR = dict(model="multimodal-embedding-v1", model_type="text-embedding", texts=["a", "b"])
RANK = dict(model="qwen3-rerank", model_type="rerank", docs=["one", "two"], query="sample")


def test_cleaning_guard_is_per_actual_request_with_retained_floor(tmp_path):
    c = Campaign.create(tmp_path / "total.db")
    m = Meter(c, DAY)
    t = m.begin("clean", REQUEST, phase="C", floor=1000000)
    assert 24000 < t.held < 30000
    assert Campaign(tmp_path / "total.db").remaining == c.CAP - t.held
    with pytest.raises(Blocked):
        m.begin("clean", REQUEST, phase="C", floor=c.remaining - 100)
    m.settle(t, dict(prompt_tokens=100, completion_tokens=50, total_tokens=150))
    assert c.remaining == c.CAP - 180
    with pytest.raises(Blocked):
        m.settle(t, dict(prompt_tokens=100, completion_tokens=50, total_tokens=150))


@pytest.mark.parametrize("kind,body", [("embed", VECTOR), ("rank", RANK), ("generate", MODEL)])
def test_native_dispatch_separate_rates(kind, body):
    op = quote(kind, body, DAY)
    assert op.held > 0
    if kind == "embed":
        assert op.attempts >= 3 and op.outputs == 0
    if kind == "rank":
        assert op.inputs >= len("sample") * 2 + 6
    if kind == "generate":
        assert op.held >= 32768 and op.outputs == 4096


@pytest.mark.parametrize(
    "kind,body",
    [
        ("clean", {**REQUEST, "enable_thinking": True}),
        ("clean", {**REQUEST, "max_tokens": True}),
        ("generate", {**MODEL, "model": "unknown"}),
        ("generate", {**MODEL, "model_parameters": {"enable_search": True}}),
        ("embed", {**VECTOR, "texts": [{"image": "invalid"}]}),
        ("embed", {**VECTOR, "texts": []}),
        ("rank", {**RANK, "docs": [None]}),
        ("rank", {**RANK, "query": ""}),
        ("setup", {**MODEL, "model": "qwen-turbo"}),
        ("setup", dict(model="qwen-plus", model_type="rerank")),
        ("unknown", {}),
    ],
)
def test_unknown_or_unbudgeted_paths_denied(kind, body):
    with pytest.raises(Blocked):
        quote(kind, body, DAY)


def test_unset_generation_output_reserves_published_maxima():
    assert quote("generate", {**MODEL, "model_parameters": {}}, DAY).outputs == 131072
    assert quote("setup", dict(model="qwen-plus", model_type="llm"), DAY).outputs == 32768
    with pytest.raises(Blocked):
        quote("clean", REQUEST, date(2026, 12, 15))


def test_unconfirmed_retains_every_micro_yuan(tmp_path):
    c = Campaign.create(tmp_path / "total.db")
    m = Meter(c, DAY)
    t = m.begin("setup", dict(model="qwen-plus", model_type="llm"), phase="C", floor=0)
    for bad in (
        None,
        {},
        dict(prompt_tokens=5),
        dict(prompt_tokens=2, completion_tokens=-1),
        dict(prompt_tokens=2, completion_tokens=3, total_tokens=9),
    ):
        with pytest.raises(Blocked):
            m.settle(t, bad)
    assert c.remaining == c.CAP - t.held
    with pytest.raises(Blocked):
        m.begin("generate", MODEL, phase="F", floor=0)
    with pytest.raises(Blocked):
        m.begin("generate", MODEL, phase="C", floor=0)


def test_usage_units_and_incomplete_replies():
    assert usage_units(
        "generate", {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
    ) == (20, 10)
    assert usage_units("clean", {"input_tokens": 20, "output_tokens": 0}) == (20, 0)
    for fields in (
        dict(total_tokens=3),
        dict(prompt_tokens=True, completion_tokens=1),
        dict(prompt_tokens=0, completion_tokens=1),
    ):
        with pytest.raises(Blocked):
            usage_units("generate", fields)


def test_overspent_latches_ledger_even_after_reopen(tmp_path):
    c = Campaign.create(tmp_path / "total.db")
    m = Meter(c, DAY)
    ticket = m.begin("clean", REQUEST, phase="C", floor=0)
    with pytest.raises(Blocked):
        m.settle(ticket, dict(prompt_tokens=50000, completion_tokens=12000))
    with pytest.raises(Blocked):
        Campaign(tmp_path / "total.db")


def test_dispatch_envelope_is_local_and_text_only():
    from scripts.acceptance_provider import classify, reported_usage

    stub = "offline-probe"
    headers = {"x-plugin-id": "langgenius/tongyi"}
    path = "/plugin/scope/dispatch/llm/invoke"
    data = {**MODEL, "provider": "tongyi", "credentials": {"dashscope_api_key": stub}}
    assert classify(path, headers, {"data": data}, stub, "scope")[0] == "generate"
    for alternate, body in [
        (path, {"data": {**data, "credentials": {"dashscope_api_key": "wrong"}}}),
        (path.replace("scope", "other"), {"data": data}),
        (path.replace("llm/invoke", "model/validate_provider_credentials"), {"data": data}),
        (path.replace("llm/invoke", "tool/invoke"), {"data": data}),
        (path, {"data": {**data, "provider": "other"}}),
    ]:
        with pytest.raises(Blocked):
            classify(alternate, headers, body, stub, "scope")
    assert reported_usage(
        'data: {"event":"stream","data":{"delta":{"usage":{"prompt_tokens":3,"completion_tokens":1}}}}'
    ) == dict(prompt_tokens=3, completion_tokens=1)
    assert (
        reported_usage('{"event":"stream","data":{"delta":{"message":{"content":"opaque"}}}}')
        is None
    )
    assert (
        reported_usage(
            '{"event":"stream","data":{"delta":{"message":{"content":"opaque","usage":{"prompt_tokens":5}}}}}'
        )
        is None
    )
    assert reported_usage("not json") is None


def test_gateway_never_dispatches_unfunded_calls(tmp_path, monkeypatch):
    import json
    import time

    import httpx
    from fastapi.testclient import TestClient

    from scripts import acceptance_provider as p

    seen = []
    requests = Campaign.create(tmp_path / "total.db")

    def mock(request):
        seen.append((request.url.host, request.headers.get("authorization"), requests.remaining))
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": 40, "completion_tokens": 12},
                "choices": [
                    {"finish_reason": "stop", "message": {"content": "sensitive-fixture-sentinel"}}
                ],
            },
        )

    monkeypatch.setattr(p, "_today", lambda: DAY)
    monkeypatch.setenv("METER_ALIAS", "fake-alias")
    monkeypatch.setenv("METER_DAEMON", "fake-daemon")
    monkeypatch.setenv("METER_SCOPE", "scope")
    monkeypatch.setenv("METER_SUPPLIER", "account-fixture")
    headers = {"authorization": "Bearer fake-alias"}
    url = "/compatible-mode/v1/chat/completions"
    with TestClient(p.build_app(tmp_path, transport=httpx.MockTransport(mock))) as c:
        assert c.post(url, json=REQUEST, headers=headers).status_code == 403
        assert not seen
        settings = dict(
            day=str(DAY),
            expires=int(time.time()) + 500,
            phase="C",
            allowed=["clean"],
            floor=9_999_999,
        )

        def write():
            (tmp_path / "permit.json").write_text(json.dumps(settings))

        write()
        assert c.post(url, json=REQUEST, headers=headers).status_code == 403
        assert not seen
        settings["floor"] = 0
        write()
        assert c.post(url, json=REQUEST).status_code == 403
        assert c.post(url, json=REQUEST, headers=headers).status_code == 200
        assert len(seen) == 1 and seen[0][:2] == (
            "dashscope.aliyuncs.com",
            "Bearer account-fixture",
        )
        assert seen[0][-1] < 9_980_000
        assert requests.remaining == 10_000_000 - 56
        settings["expires"] = 0
        write()
        assert c.post(url, json=REQUEST, headers=headers).status_code == 403
        assert len(seen) == 1
    audit = (tmp_path / "meter.jsonl").read_text()
    for value in ("sensitive-fixture-sentinel", "fake-alias", "account-fixture", "fake-daemon"):
        assert value not in audit


@pytest.mark.parametrize("value", [0, None, "false", {}, 1, True])
def test_thinking_must_be_explicitly_false_if_set(value):
    with pytest.raises(Blocked):
        quote(
            "generate",
            {**MODEL, "model": "qwen-plus", "model_parameters": {"enable_thinking": value}},
            DAY,
        )


@pytest.mark.parametrize(
    "extra", [dict(input_tokens=3), dict(output_tokens=True), dict(input_tokens=None)]
)
def test_conflicting_usage_aliases_retain_reservation(extra):
    with pytest.raises(Blocked):
        usage_units("generate", dict(prompt_tokens=2, completion_tokens=1, **extra))


@pytest.fixture
def relay_probe(tmp_path, monkeypatch):
    import json
    import time

    import httpx
    from fastapi.testclient import TestClient

    from scripts import acceptance_provider as p

    ledger = Campaign.create(tmp_path / "total.db")
    monkeypatch.setattr(p, "_today", lambda: DAY)
    for k, value in dict(
        ALIAS="probe-alias", DAEMON="probe-daemon", SCOPE="scope", SUPPLIER="test-provider"
    ).items():
        monkeypatch.setenv("METER_" + k, value)
    requests = []

    def deliver(frames, *, settings=None, clean=False, status=200):
        data = {**MODEL, "provider": "tongyi", "credentials": {"dashscope_api_key": "probe-alias"}}

        def mock(request):
            requests.append(ledger.remaining)
            return httpx.Response(status, content=("\n".join(frames)).encode())

        permit = dict(
            day=str(DAY),
            expires=int(time.time()) + 500,
            phase="C" if clean else "D",
            allowed=["clean" if clean else "generate"],
            floor=0,
        )
        permit.update(settings or {})
        (tmp_path / "permit.json").write_text(json.dumps(permit))
        with TestClient(p.build_app(tmp_path, transport=httpx.MockTransport(mock))) as c:
            if clean:
                return c.post(
                    "/compatible-mode/v1/chat/completions",
                    json=REQUEST,
                    headers={"Authorization": "Bearer probe-alias"},
                )
            return c.post(
                "/plugin/scope/dispatch/llm/invoke",
                json={"data": data},
                headers={"X-Plugin-Id": "langgenius/tongyi", "X-Api-Key": "probe-daemon"},
            )

    return deliver, ledger, requests


def _frame(finish="stop", inputs=7, code=0):
    import json

    usage = None if inputs is None else dict(prompt_tokens=inputs, completion_tokens=3)
    return "data: " + json.dumps(
        dict(code=code, data=dict(delta=dict(usage=usage, finish_reason=finish)))
    )


@pytest.mark.parametrize(
    "settings",
    [
        dict(allowed="do_not_generate"),
        dict(allowed=["generate", "setup"]),
        dict(allowed=["generate", "generate"]),
        dict(allowed={"generate": False}),
        dict(allowed=["generate", False]),
        dict(expires=True),
    ],
)
def test_malformed_permit_never_dispatches(relay_probe, settings):
    call, ledger, requests = relay_probe
    assert call([_frame()], settings=settings).status_code == 403
    assert requests == [] and ledger.remaining == ledger.CAP


@pytest.mark.parametrize(
    "frames",
    [
        [_frame(None)],
        [_frame(), _frame(code=-500)],
        [_frame(), _frame(inputs=9)],
        [_frame("null"), _frame()],
        [_frame("content_filter")],
        [_frame(code=1)],
        [_frame(), "bad"],
        ["not-an-event", _frame()],
        [_frame(), _frame(None, None)],
        [
            'data: {"code":0,"data":{"delta":{"usage":{"prompt_tokens":7,"completion_tokens":3},"finish_reason":"stop","finish_reason":"stop"}}}'
        ],
    ],
)
def test_ambiguous_stream_keeps_full_hold(relay_probe, frames):
    call, ledger, requests = relay_probe
    assert call(frames).status_code == 200
    assert ledger.remaining == requests[0] == ledger.CAP - quote("generate", MODEL, DAY).held


def test_over_limit_first_frame_cannot_be_hidden(relay_probe):
    call, ledger, _ = relay_probe
    assert call([_frame(inputs=1000000), _frame()]).status_code == 200
    with pytest.raises(Blocked):
        _ = ledger.remaining


def test_only_complete_stream_settles(relay_probe):
    call, ledger, _ = relay_probe
    assert call([_frame(None, None), "", _frame(), ""]).status_code == 200
    assert ledger.remaining == ledger.CAP - 38


@pytest.mark.parametrize("reason", [None, "error", "blocked"])
def test_cleaning_incomplete_reply_keeps_full_hold(relay_probe, reason):
    import json

    call, ledger, requests = relay_probe
    body = {
        "usage": dict(prompt_tokens=2, completion_tokens=1),
        "choices": [dict(finish_reason=reason)],
    }
    assert call([json.dumps(body)], clean=True).status_code == 200
    assert ledger.remaining == requests[0]


@pytest.mark.parametrize(
    "clean,conflict",
    [
        (True, {"code": 400}),
        (True, {"error": {}}),
        (False, {"error": False}),
        (False, {"event": "error"}),
        (False, {"status": "failed"}),
        (
            False,
            {
                "data": {
                    "event": "error",
                    "delta": {
                        "finish_reason": "stop",
                        "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                    },
                }
            },
        ),
    ],
)
def test_conflicting_terminal_metadata_retains_hold(relay_probe, clean, conflict):
    import json

    call, ledger, requests = relay_probe
    obj = (
        {
            "usage": dict(prompt_tokens=2, completion_tokens=1),
            "choices": [dict(finish_reason="stop")],
        }
        if clean
        else json.loads(_frame()[6:])
    )
    obj.update(conflict)
    assert call([json.dumps(obj)], clean=clean).status_code == 200
    assert ledger.remaining == requests[0]


@pytest.mark.parametrize(
    "response,success",
    [
        (
            {
                "code": 0,
                "data": {"result": True, "credentials": {"dashscope_api_key": "test-provider"}},
            },
            True,
        ),
        (
            {
                "code": 0,
                "data": {"result": True, "unused": "test-provider"},
                "message": "test-provider",
            },
            True,
        ),
        (
            {
                "code": 0,
                "data": {"result": False, "credentials": {"dashscope_api_key": "test-provider"}},
            },
            False,
        ),
        ({"code": -500, "message": "test-provider", "data": {"result": True}}, False),
        ({"code": 0, "data": {"result": 1}}, False),
        ({"code": 0, "data": {"credentials": {"dashscope_api_key": "test-provider"}}}, False),
        ({"code": 0, "data": {"result": True, "error": "test-provider"}}, False),
        ({"code": 0, "data": {"result": True}, "event": "error"}, False),
        ("bad-response-test-provider", False),
        ("two-responses", False),
    ],
)
def test_provider_validation_only_returns_boolean(tmp_path, monkeypatch, response, success):
    import json
    import time

    import httpx
    from fastapi.testclient import TestClient

    from scripts import acceptance_provider as p

    ledger = Campaign.create(tmp_path / "total.db")
    monkeypatch.setattr(p, "_today", lambda: DAY)
    for k, value in dict(
        ALIAS="probe-alias", DAEMON="probe-daemon", SCOPE="scope", SUPPLIER="test-provider"
    ).items():
        monkeypatch.setenv("METER_" + k, value)
    data = {**VECTOR, "provider": "tongyi", "credentials": {"dashscope_api_key": "probe-alias"}}
    actual = []

    def mock(request):
        actual.append(
            json.loads(request.content)["data"]["credentials"]["dashscope_api_key"]
            == "test-provider"
        )
        frame = "data: " + json.dumps(response) + "\n\n"
        if response == "two-responses":
            frame = 'data: {"code":0,"data":{"result":true}}\n\n' * 2
        return httpx.Response(200, text=frame, headers={"content-type": "text/event-stream"})

    cfg = dict(day=str(DAY), expires=int(time.time()) + 500, phase="C", allowed=["setup"], floor=0)
    (tmp_path / "permit.json").write_text(json.dumps(cfg))
    with TestClient(p.build_app(tmp_path, transport=httpx.MockTransport(mock))) as c:
        r = c.post(
            "/plugin/scope/dispatch/model/validate_model_credentials",
            json={"data": data},
            headers={"X-Plugin-Id": "langgenius/tongyi", "X-Api-Key": "probe-daemon"},
        )
    assert actual == [True]
    assert "test-provider" not in r.text + (tmp_path / "meter.jsonl").read_text()
    if success:
        assert r.status_code == 200 and json.loads(r.text.strip().removeprefix("data:")) == {
            "code": 0,
            "message": "",
            "data": {"result": True},
        }
    else:
        assert r.status_code != 200
    assert ledger.remaining == ledger.CAP - quote("setup", data, DAY).held
