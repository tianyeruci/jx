"""Inspect one cleaning operation without resubmitting or mutating it."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from decimal import Decimal

from ai_management.cleaning_operations import (
    conservative_cost,
    dify_marker_matches,
    mark_succeeded,
    settle_operation,
)
from ai_management.config import get_settings
from ai_management.db import SessionLocal
from ai_management.models import CleaningBatch, CleaningOperation
from knowledge_cleaner.dify import DifyKnowledgeClient


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="精确检查清洗操作；默认只读")
    parser.add_argument("operation_id", help="cleaning_operation.id")
    parser.add_argument("--apply", action="store_true", help="写入明确的恢复结果")
    parser.add_argument(
        "--manual-absent",
        action="store_true",
        help="以人工证据确认远端资源不存在",
    )
    parser.add_argument("--evidence-sha256", default="", help="人工证据 SHA256")
    parser.add_argument("--input-tokens", type=int)
    parser.add_argument("--output-tokens", type=int)
    args = parser.parse_args(argv)
    with SessionLocal() as session:
        operation = session.get(CleaningOperation, args.operation_id)
        if operation is None:
            raise SystemExit("未找到指定 cleaning operation")
        evidence = args.evidence_sha256.lower()
        if args.apply and not re.fullmatch(r"[0-9a-f]{64}", evidence):
            raise SystemExit("--apply 必须同时提供 64 位十六进制 evidence SHA256")
        inventory_count = None
        inventory_id_hashes: list[str] = []
        if operation.provider == "dify" and operation.batch_id:
            batch = session.get(CleaningBatch, operation.batch_id)
            settings = get_settings()
            dataset_id = (
                settings.dify_general_dataset_id
                if batch and batch.knowledge_base_code == "general"
                else settings.dify_course_dataset_id
            )
            if settings.dify_knowledge_api_key and dataset_id:
                client = DifyKnowledgeClient(
                    settings.knowledge_base_url,
                    settings.dify_knowledge_api_key,
                    dataset_id,
                    timeout=180,
                )
                try:
                    matches = dify_marker_matches(client, operation.provider_marker)
                finally:
                    client.close()
                inventory_count = len(matches)
                inventory_id_hashes = [
                    hashlib.sha256(str(item.get("id") or "").encode()).hexdigest()[:16]
                    for item in matches
                ]
                if args.apply and inventory_count == 1:
                    resource_id = str(matches[0].get("id") or "")
                    if operation.state in {"sending", "unknown"}:
                        mark_succeeded(
                            session,
                            operation,
                            provider_resource_id=resource_id,
                        )
                        session.commit()
                elif args.apply and inventory_count != 1:
                    raise SystemExit("Dify marker inventory 不是唯一匹配，拒绝 adopt")
        if args.manual_absent and args.apply:
            operation.reconciliation_evidence_sha256 = evidence
            operation.resolution = "manual_verified_absent"
            if operation.kind == "legacy_owner_guard":
                operation.cost_state = "released"
            elif operation.state == "unknown":
                operation.state = "settled_absent"
                operation.cost_state = "released"
            session.commit()
        if args.apply and args.input_tokens is not None and args.output_tokens is not None:
            if args.input_tokens < 0 or args.output_tokens < 0:
                raise SystemExit("usage token 不能为负数")
            if operation.input_price_per_million is None or operation.output_price_per_million is None:
                raise SystemExit("operation 没有不可变价格快照，拒绝结算")
            amount = conservative_cost(
                input_tokens=args.input_tokens,
                output_tokens=args.output_tokens,
                input_rate=Decimal(str(operation.input_price_per_million)),
                output_rate=Decimal(str(operation.output_price_per_million)),
            )
            operation.reconciliation_evidence_sha256 = evidence
            if not settle_operation(session, operation, actual_cost=amount):
                raise SystemExit("operation 当前状态不允许重复结算")
            session.commit()
        print(
            json.dumps(
                {
                    "operation_id": operation.id,
                    "kind": operation.kind,
                    "provider": operation.provider,
                    "owner_type": operation.owner_type,
                    "owner_id": operation.owner_id,
                    "batch_id": operation.batch_id,
                    "state": operation.state,
                    "resolution": operation.resolution,
                    "provider_resource_id_sha256": (
                        hashlib.sha256(str(operation.provider_resource_id).encode()).hexdigest()[:16]
                        if operation.provider_resource_id
                        else ""
                    ),
                    "provider_marker_sha256": hashlib.sha256(
                        operation.provider_marker.encode()
                    ).hexdigest()[:16],
                    "request_fingerprint": operation.request_fingerprint,
                    "cost_state": operation.cost_state,
                    "admission_day": str(operation.admission_day or ""),
                    "inventory": "unsupported_without_verified_provider_capability",
                    "dry_run": True,
                    "inventory_count": inventory_count,
                    "inventory_id_hashes": inventory_id_hashes,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
