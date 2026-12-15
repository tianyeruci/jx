"""Service-to-published-Chatflow mapping. No network calls."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from ai_management import conversations
from ai_management.api.routers import tools
from ai_management.dify import DifyAppClient
from ai_management.main import app

HEADERS = {"X-Internal-Token": "test-internal-token", "X-User-Id": "preference-test"}


@pytest.fixture()
def chat_call(service_db, monkeypatch):
    calls = []

    def stream(self, **kw):
        calls.append(kw)
        yield {"event": "message", "answer": "收到", "conversation_id": "temporary"}
        yield {"event": "message_end", "conversation_id": "temporary"}

    monkeypatch.setattr(DifyAppClient, "stream_chat", stream)

    def invoke(role, *, text="按本轮要求处理", extra=None, fmt="article", style="示例风格"):
        def configured(*args):
            return style

        monkeypatch.setattr(conversations, "get_style_prompt", configured)
        monkeypatch.setattr(tools, "get_style_prompt", configured)
        with TestClient(app) as client:
            if role == "business":
                response = client.post(
                    "/internal/v1/business/chat", headers=HEADERS, json={"query": text}
                )
            else:
                base = "/internal/v1/tools/" + role
                row = client.post(
                    base + "/conversations",
                    headers=HEADERS,
                    json={"type": "sales" if role == "moments" else "expand", "output_format": fmt},
                )
                assert row.status_code == 200
                response = client.post(
                    base + "/run",
                    headers=HEADERS,
                    json={
                        "conversation_id": row.json()["conversation_id"],
                        "inputs": {"request": text, **(extra or {})},
                    },
                )
        assert response.status_code == 200
        assert "event: message_end" in response.text and "event: error" not in response.text
        assert style == "" or style not in response.text
        return calls[-1]

    return invoke


@pytest.mark.parametrize(
    "role,key,limit",
    [
        ("business", "business_output_style", 4000),
        ("moments", "admin_output_style", 2500),
        ("writing", "admin_output_style", 4000),
    ],
)
@pytest.mark.parametrize("size", [0, 15, 2500, 2501, 4000])
def test_chatflow_style_stays_in_published_limit_with_privacy(chat_call, role, key, limit, size):
    style = "雅" * size
    observed = chat_call(role, style=style)
    suffix = conversations.PUBLIC_REFERENCE_PRIVACY_INSTRUCTION if role == "business" else ""
    style_cap = limit - len(suffix) - (2 if suffix else 0)
    expected = "\n\n".join(it for it in (style[:style_cap], suffix) if it)
    assert observed["inputs"][key] == expected
    assert observed["query"] == "按本轮要求处理"
    assert len(expected) <= limit


@pytest.mark.parametrize(
    "role,source", [("moments", "source_material"), ("writing", "source_text")]
)
def test_labeled_per_turn_input_survives_start_filter_without_changing_declared_inputs(
    chat_call, role, source
):
    supplied = {
        "audience": "销售团队",
        "tone": "轻松",
        "constraints": "限定两条",
        source: '素材中含引号"\n不要改写原数据',
    }
    item = chat_call(role, extra=supplied)
    assert all(item["inputs"][key] == value for key, value in supplied.items())
    assert item["query"].startswith("按本轮要求处理\n")
    assert "示例风格" not in item["query"]
    data = json.loads(item["query"].split("\n")[-1])
    assert set(data.values()) == set(supplied.values())
    assert "admin_output_style" not in data


def test_wechat_format_is_visible_in_current_query(chat_call):
    item = chat_call("writing", fmt="wechat_public_account")
    assert item["inputs"]["format"] == "wechat_public_account"
    assert "微信公众号" in item["query"]


@pytest.mark.parametrize("role", ["writing", "moments"])
def test_request_only_and_blank_options_keep_original_bytes(chat_call, role):
    raw = "逐字保留 \n  本次提问 "
    item = chat_call(role, text=raw, extra={"tone": "  ", "audience": "\n "})
    assert item["query"] == raw
