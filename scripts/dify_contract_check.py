from __future__ import annotations

import argparse
import json
import sys
import uuid
from contextlib import closing
from typing import Any

from ai_management.chat_stream import chat_conversation_id, check_chat_event
from ai_management.config import get_settings
from ai_management.dify import DifyAppClient
from knowledge_cleaner.dify import DifyKnowledgeClient


def require(value: str, name: str) -> str:
    if not value:
        raise ValueError(f"缺少环境变量 {name}")
    return value


def workflow_check(
    name: str,
    api_key: str,
    inputs: dict[str, Any],
) -> dict[str, Any]:
    settings = get_settings()
    client = DifyAppClient(settings.dify_url, require(api_key, f"{name} App Key"))
    parameters = client.parameters()
    response = client.run_workflow(inputs=inputs, user=f"contract_{uuid.uuid4().hex}")
    data = response.get("data") or {}
    from ai_management.workers.tasks.summary import _summary_payload

    payload = _summary_payload(response)
    target = inputs["target_message_id"]
    states = (response.get("status"), data.get("status"))
    if (
        not payload
        or not isinstance(payload.get("updated_summary"), str)
        or not payload["updated_summary"].strip()
        or payload.get("target_message_id", target) != target
        or not any(states)
        or any(
            str(s).lower() not in {"completed", "succeeded", "success"}
            for s in states
            if s is not None
        )
    ):
        raise ValueError(f"{name} 摘要或消息游标无效")
    return {"parameters_ok": bool(parameters), "summary_ok": True}


def chat_check(name: str, key: str, queries: list[str], inputs: dict[str, str]) -> dict[str, Any]:
    client = DifyAppClient(get_settings().dify_url, require(key, name))
    user = f"contract_{uuid.uuid4().hex}"
    conversation = ""
    parameters = client.parameters()
    try:
        for query in queries:
            terminal = False
            answer = False
            stream = client.stream_chat(
                query=query, user=user, conversation_id=conversation, inputs=inputs
            )
            with closing(stream):
                for item in stream:
                    event = item.get("event", "")
                    data = item.get("data") or {}
                    conversation = chat_conversation_id(conversation, item, data, limit=128)
                    if check_chat_event(event, item, data) != "completed":
                        raise RuntimeError(f"{name} 对话中断")
                    if event in {"message", "agent_message", "message_replace"}:
                        content = item.get("answer")
                        if isinstance(content, str) and content.strip():
                            answer = True
                    if event == "message_end":
                        terminal = True
                        break
            if not (terminal and answer and conversation):
                raise RuntimeError(f"{name} 未收到完整对话")
        return {"parameters_ok": bool(parameters), "turns": len(queries)}
    finally:
        if conversation:
            client.delete_conversation(conversation, user)


def knowledge_check(write_test: bool) -> dict[str, Any]:
    settings = get_settings()
    key = require(settings.dify_knowledge_api_key, "DIFY_KNOWLEDGE_API_KEY")
    dataset = require(settings.dify_general_dataset_id, "DIFY_GENERAL_DATASET_ID")
    client = DifyKnowledgeClient(settings.knowledge_base_url, key, dataset, timeout=60)
    try:
        records = client.retrieve(
            "商业问题分析为什么要区分假设和证据？", top_k=5, search_method="semantic_search"
        )
        item: dict[str, Any] = {"retrieved": len(records)}
        if write_test:
            # An empty request lists existing fields without creating dataset-wide metadata.
            fields = client.ensure_metadata_names([])
            if not fields.get("document_type"):
                raise RuntimeError("通用库缺少 document_type，未创建测试文档")
            document_id, batch = client.create_document(
                f"contract-{uuid.uuid4().hex}.md",
                "# 契约测试\n\n这是临时文档，测试结束后删除。",
            )
            try:
                client.wait_for_indexing(batch, document_id=document_id, timeout_seconds=300)
                client.ensure_document_has_segments(document_id)
                metadata = {"document_type": "contract_test"}
                client.set_document_metadata(document_id, metadata, fields)
                client.verify_document_metadata(document_id, metadata)
                item["write_test"] = "succeeded"
            finally:
                client.delete_document(document_id)
        return {"general": item}
    finally:
        client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Dify 1.13.3 真实环境契约检查")
    parser.add_argument(
        "--write-knowledge",
        action="store_true",
        help="创建并删除一个临时知识库文档，验证索引和Metadata",
    )
    args = parser.parse_args()
    settings = get_settings()
    result = {
        "business": chat_check(
            "business",
            settings.dify_business_app_api_key,
            ["只回答：契约测试第一轮", "只回答：契约测试第二轮"],
            {
                "conversation_summary": "",
                "recent_history_text": "",
                "profile_json": "{}",
                "business_output_style": "",
            },
        ),
        "moments": chat_check(
            "moments",
            settings.dify_moments_app_api_key,
            ["润色这段话：今天开始学习写作。"],
            {"type": "polish", "admin_output_style": ""},
        ),
        "writing": chat_check(
            "writing",
            settings.dify_writing_app_api_key,
            ["请扩写：今天开始学习写作。"],
            {"type": "expand", "admin_output_style": ""},
        ),
        "summary_profile": workflow_check(
            "摘要画像",
            settings.dify_summary_profile_app_api_key,
            {
                "old_summary": "",
                "messages_json": json.dumps(
                    [
                        {
                            "message_id": "contract-message",
                            "role": "user",
                            "content": "我的目标是学习AI工具。",
                        }
                    ],
                    ensure_ascii=False,
                ),
                "target_message_id": "contract-message",
            },
        ),
        "knowledge": knowledge_check(args.write_knowledge),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"契约检查失败，错误类型 {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
