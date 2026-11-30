"""Exact, dry-run-by-default recovery actions for cleaning operations."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from decimal import Decimal

from sqlalchemy import select

from .cleaning_operations import adopt_dify_operation, operation_key, settle_operation
from .config import get_settings
from .db import SessionLocal
from .models import (
    CleaningBatch,
    CleaningDocument,
    CleaningFile,
    CleaningOperation,
    DifyPublicationShard,
    ModelCleaningTask,
)

ACTION_NAMES = ("inspect", "adopt", "manual-absent", "settle", "authorize-next-generation")
BATCH_KINDS = {"bailian_file_upload", "bailian_batch_create"}


def _evidence_hash(value: str) -> str:
    if not value or len(value.strip()) < 8:
        raise ValueError("必须提供可审计的 evidence")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def apply_operation_action(
    session,
    operation_id: str,
    *,
    action: str,
    apply: bool = False,
    evidence: str = "",
    usage_cost: Decimal | None = None,
    client=None,
    manifest: list[dict] | None = None,
    generation: int | None = None,
) -> dict:
    if action not in ACTION_NAMES:
        raise ValueError("不支持的 operation action")
    operation = session.scalar(
        select(CleaningOperation).where(CleaningOperation.id == operation_id)
    )
    if operation is None:
        raise ValueError("operation 不存在")
    if (
        action == "authorize-next-generation"
        and apply
        and operation.owner_type == "model_task"
        and operation.batch_id
    ):
        # Establish the global admission/batch lock order before locking the
        # child task or source operation.  The first read only locates scope;
        # every identity/state check below uses the locked source row.
        from .cleaning import _admission_lock

        _admission_lock(session)
        session.execute(select(CleaningBatch).order_by(CleaningBatch.id).with_for_update())
        task = session.scalar(
            select(ModelCleaningTask)
            .where(ModelCleaningTask.id == operation.owner_id)
            .with_for_update()
        )
        if task is None or operation.batch_id not in {None, task.batch_id}:
            raise ValueError("operation owner/batch scope mismatch")
        operation = session.scalar(
            select(CleaningOperation).where(CleaningOperation.id == operation_id).with_for_update()
        )
    else:
        operation = session.scalar(
            select(CleaningOperation).where(CleaningOperation.id == operation_id).with_for_update()
        )
    result = {
        "operation_id": operation.id,
        "action": action,
        "state": operation.state,
        "resolution": operation.resolution,
        "dry_run": not apply,
    }
    if action == "inspect":
        result.update({"provider": operation.provider, "kind": operation.kind})
        return result
    if not apply:
        if action == "adopt" and client is None:
            result["inventory"] = "provider inventory not connected; no mutation"
        return result
    if not evidence and action in {"manual-absent", "settle", "authorize-next-generation"}:
        raise ValueError("该 action 必须提供 evidence")
    evidence_hash = _evidence_hash(evidence) if evidence else None
    if action == "adopt":
        if client is None:
            raise ValueError("adopt 需要已连接的 provider inventory")
        adopted = adopt_dify_operation(session, operation, client)
        if adopted is None:
            raise ValueError("inventory 不是唯一精确匹配，保持 unknown")
        result["provider_resource_id_present"] = True
    elif action == "manual-absent":
        if operation.state not in {"unknown", "legacy_guarded"}:
            raise ValueError("只有 unknown 或 legacy_unreconciled 才允许确认 absent")
        if operation.kind == "legacy_owner_guard" and operation.resolution not in {
            "legacy_unreconciled",
            "",
        }:
            raise ValueError("legacy guard 当前状态不允许确认 absent")
        operation.state = (
            "settled_absent" if operation.kind != "legacy_owner_guard" else "legacy_guarded"
        )
        operation.cost_state = "released"
        operation.resolution = "manual_verified_absent"
        operation.reconciliation_evidence_sha256 = evidence_hash
    elif action == "settle":
        if operation.state != "succeeded" or operation.cost_state != "held":
            raise ValueError("只有 succeeded+held 操作允许结算")
        if usage_cost is None:
            raise ValueError("settle 必须提供 usage cost")
        settle_operation(session, operation, actual_cost=usage_cost)
        operation.reconciliation_evidence_sha256 = evidence_hash
    else:
        if operation.kind == "legacy_owner_guard":
            if operation.state != "legacy_guarded" or operation.resolution not in {
                "manual_verified_absent",
                "legacy_resource_closed",
            }:
                raise ValueError("必须先完成 absence reconciliation")
        elif operation.state != "settled_absent" or not operation.reconciliation_evidence_sha256:
            raise ValueError("普通 operation 必须先 settled_absent")
        unresolved = session.scalar(
            select(CleaningOperation.id).where(
                CleaningOperation.owner_type == operation.owner_type,
                CleaningOperation.owner_id == operation.owner_id,
                CleaningOperation.state.in_(("sending", "unknown")),
            )
        )
        if unresolved is not None:
            raise ValueError("owner 存在未解决的 sending/unknown 操作，禁止授权")
        if generation is None:
            raise ValueError("generation 必须显式提供")
        generation = int(generation)
        if generation < 1:
            raise ValueError("generation 必须为正整数")
        expected_generation = int(operation.generation or 0) + 1
        if generation != expected_generation:
            raise ValueError("generation 不是 source operation 的下一代")
        if not manifest:
            raise ValueError("scope manifest 不能为空")
        tickets = []
        seen = set()
        incoming_scopes: dict[tuple[str, str, int], str] = {}
        # Keep the whole generation as one transaction.  A conflicting item
        # must not leave a partially prepared retry set behind.
        with session.begin_nested():
            existing_rows = list(
                session.scalars(
                    select(CleaningOperation).where(
                        CleaningOperation.owner_type == operation.owner_type,
                        CleaningOperation.owner_id == operation.owner_id,
                        CleaningOperation.generation == generation,
                        CleaningOperation.kind != "legacy_owner_guard",
                    )
                )
            )
            existing_scopes = {
                (row.kind, row.request_fingerprint, int(row.ordinal)): row.provider_marker
                for row in existing_rows
            }
            for item in manifest:
                if "generation" in item:
                    raise ValueError("scope manifest item 不得重复提供 generation")
                kind = str(item.get("kind") or "")
                fingerprint = item.get("request_fingerprint")
                raw_ordinal = item.get("ordinal", 0)
                if not isinstance(fingerprint, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", fingerprint
                ):
                    raise ValueError("scope manifest fingerprint 无效")
                if isinstance(raw_ordinal, bool) or not isinstance(raw_ordinal, int):
                    raise ValueError("scope manifest ordinal 无效")
                ordinal = raw_ordinal
                marker = str(item.get("provider_marker") or "")
                if not kind or len(fingerprint) != 64 or ordinal < 0 or not marker:
                    raise ValueError("scope manifest 字段不完整")
                if kind.startswith("dify_"):
                    expected_marker = hashlib.sha256(
                        f"dify:{operation.owner_id}:{fingerprint}".encode()
                    ).hexdigest()[:32]
                    if marker != expected_marker:
                        raise ValueError("Dify provider marker 不匹配精确 scope")
                scope = (kind, fingerprint, ordinal)
                if scope in seen:
                    raise ValueError("scope manifest 存在重复 scope")
                seen.add(scope)
                incoming_scopes[scope] = marker
                key = operation_key(
                    kind=kind,
                    owner_type=operation.owner_type,
                    owner_id=operation.owner_id,
                    request_fingerprint=fingerprint,
                    generation=generation,
                    ordinal=ordinal,
                )
                existing = session.scalar(
                    select(CleaningOperation).where(CleaningOperation.operation_key == key)
                )
                if existing is not None:
                    if existing.provider_marker != marker:
                        raise ValueError("同 generation 的 scope manifest 不一致")
                    tickets.append(existing)
                    continue
                ticket = CleaningOperation(
                    operation_key=key,
                    operation_token=hashlib.sha256(f"{key}:{evidence_hash}".encode()).hexdigest(),
                    kind=kind,
                    provider=operation.provider,
                    owner_type=operation.owner_type,
                    owner_id=operation.owner_id,
                    batch_id=operation.batch_id,
                    generation=generation,
                    ordinal=ordinal,
                    request_fingerprint=fingerprint,
                    provider_marker=marker,
                    state="prepared",
                    reconciliation_evidence_sha256=evidence_hash,
                )
                session.add(ticket)
                tickets.append(ticket)
            if existing_scopes and existing_scopes != incoming_scopes:
                raise ValueError("同 generation 的完整 scope manifest 不一致")
            kinds = {kind for kind, _, _ in incoming_scopes}
            source_kind = operation.kind
            if kinds & BATCH_KINDS and (
                kinds != BATCH_KINDS or source_kind not in BATCH_KINDS | {"legacy_owner_guard"}
            ):
                raise ValueError("Batch upload/create 必须是完整原子成组 manifest")

            # Batch recovery is authorized against the model task's frozen
            # artifact descriptors.  The descriptor set is written before
            # the first provider call; paths are intentionally ignored here.
            if kinds == BATCH_KINDS or source_kind in BATCH_KINDS:
                if kinds != BATCH_KINDS or operation.owner_type != "model_task":
                    raise ValueError("Batch recovery source/scope 不匹配")
                task = session.scalar(
                    select(ModelCleaningTask).where(
                        ModelCleaningTask.batch_id == operation.batch_id,
                        ModelCleaningTask.id == operation.owner_id,
                    )
                )
                if task is None:
                    raise ValueError("Batch recovery 缺少 model task")
                result_counts = dict(task.result_counts or {})
                # The source operation's marker is the phase authority.  A
                # generation-1 ticket can be an initial retry, so generation
                # alone cannot select the frozen artifact set.
                source_marker = str(operation.provider_marker or "")
                source_fingerprint = operation.request_fingerprint
                if not isinstance(source_fingerprint, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", source_fingerprint
                ):
                    raise ValueError("Batch recovery source fingerprint 非法")
                if operation.kind == "bailian_file_upload":
                    source_action = "upload"
                elif operation.kind == "bailian_batch_create":
                    source_action = "create"
                elif operation.kind == "legacy_owner_guard" and task.mode == "batch":
                    source_action = ""
                else:
                    raise ValueError("Batch recovery source operation kind 非法")
                matched_phase = None
                for candidate_phase, phase_prefix in (
                    ("initial", "batch-"),
                    ("repair", "repair-"),
                ):
                    if source_action and source_marker == f"{phase_prefix}{source_action}:{source_fingerprint[:32]}":
                        matched_phase = candidate_phase
                        break
                    if not source_action and all(
                        marker == f"{phase_prefix}{'upload' if kind == 'bailian_file_upload' else 'create'}:{fingerprint[:32]}"
                        for (kind, fingerprint, _), marker in incoming_scopes.items()
                    ):
                        matched_phase = candidate_phase
                        break
                if matched_phase is None:
                    raise ValueError("Batch recovery source marker phase 非法")
                expected_phase = matched_phase
                map_name = (
                    "batch_artifacts" if expected_phase == "initial" else "repair_batch_artifacts"
                )
                frozen = result_counts.get(map_name)
                complete_key = f"{map_name}_complete"
                count_key = (
                    "repair_batch_artifact_count"
                    if map_name.startswith("repair")
                    else "batch_artifact_count"
                )
                if (
                    not isinstance(frozen, dict)
                    or not frozen
                    or result_counts.get(complete_key) is not True
                ):
                    raise ValueError("冻结 Batch artifact manifest 不完整")
                artifact_count = result_counts.get(count_key)
                if (
                    isinstance(artifact_count, bool)
                    or not isinstance(artifact_count, int)
                    or artifact_count != len(frozen)
                ):
                    raise ValueError("冻结 Batch artifact count 不一致")
                if frozen:
                    expected: dict[tuple[str, str, int], str] = {}
                    for raw_ordinal, descriptor in dict(frozen).items():
                        if not isinstance(descriptor, dict):
                            raise ValueError("冻结 Batch artifact 描述符无效")
                        if not isinstance(raw_ordinal, str) or not re.fullmatch(
                            r"(?:0|[1-9][0-9]*)", raw_ordinal
                        ):
                            raise ValueError("冻结 Batch artifact ordinal mapkey 无效")
                        ordinal = int(raw_ordinal)
                        fingerprint = descriptor.get("fingerprint")
                        if not isinstance(fingerprint, str) or not re.fullmatch(
                            r"[0-9a-f]{64}", fingerprint
                        ):
                            raise ValueError("冻结 Batch artifact 描述符无效")
                        if (
                            isinstance(descriptor.get("ordinal"), bool)
                            or not isinstance(descriptor.get("ordinal"), int)
                            or descriptor["ordinal"] != ordinal
                        ):
                            raise ValueError("冻结 Batch artifact ordinal 与 mapkey 不一致")
                        if (
                            not isinstance(descriptor.get("request_count"), int)
                            or isinstance(descriptor["request_count"], bool)
                            or descriptor["request_count"] < 1
                        ):
                            raise ValueError("冻结 Batch artifact request_count 无效")
                        if (
                            not isinstance(descriptor.get("input_token_ceiling"), int)
                            or isinstance(descriptor["input_token_ceiling"], bool)
                            or descriptor["input_token_ceiling"] <= 0
                        ):
                            raise ValueError("冻结 Batch artifact input ceiling 无效")
                        if (
                            not isinstance(descriptor.get("output_token_ceiling"), int)
                            or isinstance(descriptor["output_token_ceiling"], bool)
                            or descriptor["output_token_ceiling"] <= 0
                        ):
                            raise ValueError("冻结 Batch artifact output ceiling 无效")
                        expected[("bailian_file_upload", fingerprint, ordinal)] = "upload"
                        expected[("bailian_batch_create", fingerprint, ordinal)] = "create"
                    if set(expected) != set(incoming_scopes):
                        raise ValueError("scope manifest 与冻结 Batch artifact 集合不一致")
                    ordinals = sorted({item[2] for item in incoming_scopes})
                    if ordinals != list(range(len(ordinals))):
                        raise ValueError("Batch artifact ordinal 必须连续")
                    for kind, fingerprint, ordinal in incoming_scopes:
                        marker = incoming_scopes[(kind, fingerprint, ordinal)]
                        phase_prefix = "batch-" if expected_phase == "initial" else "repair-"
                        action = "upload" if kind == "bailian_file_upload" else "create"
                        expected_marker = f"{phase_prefix}{action}:{fingerprint[:32]}"
                        if marker != expected_marker:
                            raise ValueError("Batch upload/create marker 与冻结 fingerprint 不匹配")
            elif operation.batch_id:
                if operation.owner_type in {"cleaning_document", "publication_shard"}:
                    owner = (
                        CleaningDocument if operation.owner_type == "cleaning_document"
                        else DifyPublicationShard
                    )
                    owner_batch = session.scalar(
                        select(CleaningFile.batch_id)
                        .join(owner, owner.file_id == CleaningFile.id)
                        .where(owner.id == operation.owner_id)
                    )
                    expected_kind = "dify_document_create"
                elif operation.owner_type == "model_task":
                    model_task = session.get(ModelCleaningTask, operation.owner_id)
                    owner_batch = model_task.batch_id if model_task and model_task.mode == "realtime" else None
                    expected_kind = "bailian_realtime_call"
                else:
                    raise ValueError("非 Batch recovery owner 类型不匹配")
                if owner_batch != operation.batch_id or kinds != {expected_kind}:
                    raise ValueError("非 Batch recovery owner/batch/kind 不匹配")
                if source_kind != "legacy_owner_guard":
                    expected_scope = (source_kind, operation.request_fingerprint, operation.ordinal)
                    if incoming_scopes != {expected_scope: operation.provider_marker}:
                        raise ValueError("非 Batch recovery scope 与源操作不匹配")
                elif len(incoming_scopes) != 1:
                    raise ValueError("历史非 Batch recovery 只允许一个精确操作")
                if expected_kind == "bailian_realtime_call":
                    for marker in incoming_scopes.values():
                        if not marker.startswith(f"realtime:{operation.owner_id}:"):
                            raise ValueError("Realtime provider marker 不匹配精确 owner")
            session.flush()
        result["authorized_generation"] = generation
        result["prepared_operation_ids"] = [ticket.id for ticket in tickets]
    session.flush()
    result.update({"state": operation.state, "resolution": operation.resolution})
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="清洗操作精确恢复工具")
    parser.add_argument("operation_id")
    parser.add_argument("action", choices=ACTION_NAMES)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--evidence", default="")
    parser.add_argument("--usage-cost", type=Decimal)
    parser.add_argument("--manifest-json", default="")
    parser.add_argument("--generation", type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    manifest = json.loads(args.manifest_json) if args.manifest_json else None
    client = None
    try:
        if args.action == "adopt" and args.apply:
            from knowledge_cleaner.dify import DifyKnowledgeClient

            settings = get_settings()
            with SessionLocal() as lookup_session:
                operation_row = lookup_session.get(CleaningOperation, args.operation_id)
                batch = (
                    lookup_session.get(CleaningBatch, operation_row.batch_id)
                    if operation_row is not None and operation_row.batch_id
                    else None
                )
                if operation_row is None or batch is None:
                    raise ValueError("adopt 无法从 operation 推导精确 batch/dataset")
                from .cleaning import is_disabled_course_scope

                if is_disabled_course_scope(
                    strategy_code=batch.strategy_code,
                    knowledge_base_code=batch.knowledge_base_code,
                ):
                    raise ValueError("adopt 被禁用课程知识库门禁拒绝")
                dataset_id = (
                    settings.dify_general_dataset_id
                    if batch.knowledge_base_code == "general"
                    else settings.dify_course_dataset_id
                )
            if not settings.dify_knowledge_api_key or not dataset_id:
                raise ValueError("adopt 缺少已配置的 Dify knowledge 凭据或精确 dataset")
            client = DifyKnowledgeClient(
                settings.dify_knowledge_base_url or settings.dify_base_url,
                settings.dify_knowledge_api_key,
                dataset_id,
            )
        with SessionLocal() as session:
            result = apply_operation_action(
                session,
                args.operation_id,
                action=args.action,
                apply=args.apply,
                evidence=args.evidence,
                usage_cost=args.usage_cost,
                client=client,
                manifest=manifest,
                generation=args.generation,
            )
            if args.apply:
                session.commit()
            print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        if client is not None:
            client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
