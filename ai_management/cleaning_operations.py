"""Durable, domain-owned send operations for cleaning providers."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Callable, TypeVar
from zoneinfo import ZoneInfo

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import CleaningOperation, ModelCleaningTask


class LegacyReconciliationRequired(RuntimeError):
    """A pre-journal owner must be manually reconciled before a new send."""


@dataclass(frozen=True)
class AdmissionResult:
    acquired: bool
    operation: CleaningOperation

BJT = ZoneInfo("Asia/Shanghai")
MILLION = Decimal(1_000_000)
MONEY_QUANTUM = Decimal("0.000001")
T = TypeVar("T")


def operation_key(
    *, kind: str, owner_type: str, owner_id: str, request_fingerprint: str, generation: int, ordinal: int
) -> str:
    raw = f"{kind}|{owner_type}|{owner_id}|{request_fingerprint}|{generation}|{ordinal}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _admission_day(value: datetime | None = None) -> date:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(BJT).date()


def _ceil_money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_QUANTUM, rounding=ROUND_CEILING)


def conservative_cost(
    *, input_tokens: int, output_tokens: int, input_rate: Decimal, output_rate: Decimal
) -> Decimal:
    if min(input_tokens, output_tokens) < 0 or min(input_rate, output_rate) < 0:
        raise ValueError("费用和 token 上限不能为负")
    return _ceil_money(
        Decimal(input_tokens) / MILLION * input_rate
        + Decimal(output_tokens) / MILLION * output_rate
    )


def prompt_input_upper_bound(messages: list[dict[str, str]]) -> int:
    """Use complete canonical UTF-8 JSON framing as a conservative input cap."""

    import json

    return len(json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")) + 128


def operation_marker_name(name: str, marker: str, *, max_length: int = 300) -> str:
    suffix = f"__op-{marker}"
    if len(suffix) >= max_length:
        raise ValueError("operation marker 超出名称上限")
    return f"{name[: max_length - len(suffix)]}{suffix}"


def dify_marker_matches(client, marker: str) -> list[dict]:
    """Return bounded exact marker matches from the existing Dify inventory."""

    if not marker or len(marker) != 32:
        raise ValueError("Dify operation marker 必须为 32 位 hex")
    matches = []
    for item in client.iter_documents(page_size=100, max_pages=1000, max_items=100000):
        if str(item.get("name") or "").endswith(f"__op-{marker}"):
            matches.append(item)
            if len(matches) > 1:
                break
    return matches


def prepare_operation(
    session: Session,
    *,
    kind: str,
    provider: str,
    owner_type: str,
    owner_id: str,
    batch_id: str | None,
    request_fingerprint: str,
    generation: int = 0,
    ordinal: int = 0,
    provider_marker: str = "",
    price_model: str = "",
    price_mode: str = "",
    price_currency: str = "CNY",
    input_price_per_million: Decimal | None = None,
    output_price_per_million: Decimal | None = None,
    price_version: str = "",
    price_effective_date: str = "",
    price_valid_until: str = "",
    input_token_ceiling: int = 0,
    output_token_ceiling: int = 0,
    acceptance_run_id: str | None = None,
    acceptance_run_fingerprint: str | None = None,
    acceptance_run_limit: Decimal | None = None,
) -> CleaningOperation:
    if (acceptance_run_id is None) != (acceptance_run_fingerprint is None):
        raise ValueError("验收运行身份与指纹必须成对提供")
    if acceptance_run_id is not None and acceptance_run_limit is None:
        raise ValueError("验收运行身份必须绑定服务端预算限制")
    if acceptance_run_limit is not None:
        run_limit = Decimal(str(acceptance_run_limit))
        if not run_limit.is_finite() or run_limit < 0:
            raise ValueError("验收运行预算限制必须为有限非负数")
    guard = session.scalar(
        select(CleaningOperation).where(
            CleaningOperation.kind == "legacy_owner_guard",
            CleaningOperation.owner_type == owner_type,
            CleaningOperation.owner_id == owner_id,
        )
    )
    if guard is not None and (
        generation < 1
        or guard.resolution not in {"manual_verified_absent", "legacy_resource_closed"}
    ):
        raise LegacyReconciliationRequired("LEGACY_DIFY_RECONCILIATION_REQUIRED")
    key = operation_key(
        kind=kind,
        owner_type=owner_type,
        owner_id=owner_id,
        request_fingerprint=request_fingerprint,
        generation=generation,
        ordinal=ordinal,
    )
    existing = session.scalar(select(CleaningOperation).where(CleaningOperation.operation_key == key))
    if existing is not None:
        return existing
    unresolved = session.scalar(
        select(CleaningOperation.id).where(
            CleaningOperation.owner_type == owner_type,
            CleaningOperation.owner_id == owner_id,
            CleaningOperation.kind == kind,
            CleaningOperation.state.in_(("sending", "unknown")),
        )
    )
    if unresolved is not None:
        raise ValueError("owner 存在未解决的 sending/unknown 操作，禁止新一代发送")
    operation = CleaningOperation(
        operation_key=key,
        operation_token=secrets.token_urlsafe(32),
        kind=kind,
        provider=provider,
        owner_type=owner_type,
        owner_id=owner_id,
        batch_id=batch_id,
        generation=generation,
        ordinal=ordinal,
        request_fingerprint=request_fingerprint,
        provider_marker=provider_marker,
        price_model=price_model,
        price_mode=price_mode,
        price_currency=price_currency,
        input_price_per_million=input_price_per_million,
        output_price_per_million=output_price_per_million,
        price_version=price_version,
        price_effective_date=price_effective_date,
        price_valid_until=price_valid_until,
        input_token_ceiling=input_token_ceiling,
        output_token_ceiling=output_token_ceiling,
        acceptance_run_id=acceptance_run_id,
        acceptance_run_fingerprint=acceptance_run_fingerprint,
        acceptance_run_limit=acceptance_run_limit,
    )
    try:
        with session.begin_nested():
            session.add(operation)
            session.flush()
    except IntegrityError:
        recovered = session.scalar(
            select(CleaningOperation).where(CleaningOperation.operation_key == key)
        )
        if recovered is None:
            raise
        return recovered
    return operation


def _advisory_lock(session: Session, key: str) -> None:
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        digest = hashlib.sha256(key.encode("utf-8")).digest()
        lock_id = int.from_bytes(digest[:8], "big", signed=True)
        session.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})


def _legacy_proxy(session: Session, day: date) -> Decimal:
    rows = session.execute(
        select(ModelCleaningTask.estimated_cost_high, ModelCleaningTask.created_at)
        .join(
            CleaningOperation,
            CleaningOperation.owner_id == ModelCleaningTask.id,
        )
        .where(
            CleaningOperation.kind == "legacy_owner_guard",
            CleaningOperation.owner_type == "model_task",
            CleaningOperation.resolution != "manual_verified_absent",
        )
    )
    total = Decimal(0)
    for value, created_at in rows:
        if _admission_day(created_at) != day:
            continue
        if not value:
            raise ValueError("旧模型任务费用估算缺失或非法，拒绝放行")
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise ValueError("旧模型任务费用估算缺失或非法，拒绝放行")
        total += amount
    return total


def admit_operation(
    session: Session,
    operation: CleaningOperation,
    *,
    now: datetime | None = None,
    daily_limit: Decimal,
    acceptance_run_limit: Decimal | None = None,
) -> AdmissionResult:
    daily_limit = Decimal(str(daily_limit))
    if not daily_limit.is_finite() or daily_limit < 0:
        raise ValueError("当日预算限制必须为有限非负数")
    if acceptance_run_limit is not None:
        acceptance_run_limit = Decimal(str(acceptance_run_limit))
        if not acceptance_run_limit.is_finite() or acceptance_run_limit < 0:
            raise ValueError("验收运行预算限制必须为有限非负数")
    if operation.state != "prepared":
        return AdmissionResult(False, operation)
    paid = operation.kind not in {"bailian_file_upload", "dify_document_create"}
    if paid:
        if operation.input_price_per_million is None or operation.output_price_per_million is None:
            raise ValueError("缺少不可变价格快照")
        if (
            not operation.price_model
            or not operation.price_mode
            or operation.price_currency != "CNY"
            or not operation.price_version
            or not operation.price_effective_date
            or not operation.price_valid_until
        ):
            raise ValueError("价格快照不完整")
        input_rate = Decimal(str(operation.input_price_per_million))
        output_rate = Decimal(str(operation.output_price_per_million))
        if not input_rate.is_finite() or not output_rate.is_finite() or input_rate <= 0 or output_rate <= 0:
            raise ValueError("价格必须为有限正数")
    if (operation.acceptance_run_id is None) != (
        operation.acceptance_run_fingerprint is None
    ) or (operation.acceptance_run_id is not None and operation.acceptance_run_limit is None):
        raise ValueError("验收运行身份或预算限制不完整")
    if operation.acceptance_run_id and (
        not operation.acceptance_run_fingerprint
        or operation.acceptance_run_limit is None
        or acceptance_run_limit is None
        or Decimal(str(acceptance_run_limit)) != Decimal(str(operation.acceptance_run_limit))
    ):
        raise ValueError("验收运行身份或服务端预算限制缺失")
    day = _admission_day(now)
    if paid and not operation.price_effective_date <= day.isoformat() <= operation.price_valid_until:
        raise ValueError("价格快照不在有效期")
    _advisory_lock(session, f"daily:{day.isoformat()}")
    cost = conservative_cost(
        input_tokens=operation.input_token_ceiling,
        output_tokens=operation.output_token_ceiling,
        input_rate=input_rate if paid else Decimal(0),
        output_rate=output_rate if paid else Decimal(0),
    )
    daily_rows = session.execute(
        select(
            CleaningOperation.cost_state,
            CleaningOperation.reserved_cost_high,
            CleaningOperation.actual_cost,
        ).where(
            CleaningOperation.admission_day == day,
            CleaningOperation.cost_state.in_(("held", "settled")),
        )
    )
    daily = Decimal(0)
    for state, reserved_cost, actual_cost in daily_rows:
        amount = reserved_cost if state == "held" else actual_cost
        if amount is None:
            raise ValueError("settled operation 缺少 actual cost")
        amount = Decimal(str(amount))
        if not amount.is_finite() or amount < 0:
            raise ValueError("operation cost 非法")
        daily += amount
    if paid and daily + _legacy_proxy(session, day) + cost > daily_limit:
        raise ValueError("当日模型预算不足")
    if operation.acceptance_run_id:
        _advisory_lock(session, f"run:{operation.acceptance_run_id}")
        run_rows = session.execute(
            select(
                CleaningOperation.acceptance_run_fingerprint,
                CleaningOperation.acceptance_run_limit,
                CleaningOperation.cost_state,
                CleaningOperation.reserved_cost_high,
                CleaningOperation.actual_cost,
            ).where(
                CleaningOperation.acceptance_run_id == operation.acceptance_run_id
            )
        )
        run_total = Decimal(0)
        for fingerprint, run_limit, state, reserved_cost, actual_cost in run_rows:
            if fingerprint != operation.acceptance_run_fingerprint:
                raise ValueError("验收运行指纹与历史不一致")
            if Decimal(str(run_limit)) != Decimal(str(operation.acceptance_run_limit)):
                raise ValueError("验收运行限制与历史不一致")
            if state in {"held", "settled"}:
                amount = reserved_cost if state == "held" else actual_cost
                if amount is None:
                    raise ValueError("run settled operation 缺少 actual cost")
                run_total += Decimal(str(amount))
        if run_total + cost > acceptance_run_limit:
            raise ValueError("验收运行预算不足")
    claimed = session.execute(
        update(CleaningOperation)
        .where(
            CleaningOperation.id == operation.id,
            CleaningOperation.operation_token == operation.operation_token,
            CleaningOperation.state == "prepared",
        )
        .values(
            reserved_cost_high=cost,
            cost_state="held",
            admission_day=day,
            state="sending",
            sent_at=datetime.now(timezone.utc),
        )
    ).rowcount
    session.expire(operation)
    return AdmissionResult(claimed == 1, operation)


def mark_response_lost(session: Session, operation: CleaningOperation, *, error_code: str) -> bool:
    result = session.execute(
        update(CleaningOperation)
        .where(
            CleaningOperation.id == operation.id,
            CleaningOperation.operation_token == operation.operation_token,
            CleaningOperation.state == "sending",
        )
        .values(state="unknown", last_error_code=error_code, resolution="response_lost")
    )
    session.expire(operation)
    return result.rowcount == 1


def mark_succeeded(
    session: Session,
    operation: CleaningOperation,
    *,
    provider_resource_id: str | None = None,
    actual_cost: Decimal | None = None,
) -> bool:
    actual_decimal = None
    if actual_cost is not None:
        actual_decimal = Decimal(str(actual_cost))
        if not actual_decimal.is_finite() or actual_decimal < 0:
            raise ValueError("actual cost 非法")
    result = session.execute(
        update(CleaningOperation)
        .where(
            CleaningOperation.id == operation.id,
            CleaningOperation.operation_token == operation.operation_token,
            CleaningOperation.state.in_(("sending", "unknown")),
        )
        .values(
            state="succeeded",
            provider_resource_id=provider_resource_id or operation.provider_resource_id,
            actual_cost=actual_decimal if actual_decimal is not None else operation.actual_cost,
            cost_state=(
                "settled"
                if actual_decimal is not None
                else ("released" if operation.reserved_cost_high == 0 else operation.cost_state)
            ),
            settled_at=datetime.now(timezone.utc),
        )
    )
    session.expire(operation)
    return result.rowcount == 1


def settle_operation(
    session: Session,
    operation: CleaningOperation,
    *,
    actual_cost: Decimal,
) -> bool:
    actual_decimal = Decimal(str(actual_cost))
    if not actual_decimal.is_finite() or actual_decimal < 0:
        raise ValueError("actual cost 非法")
    result = session.execute(
        update(CleaningOperation)
        .where(
            CleaningOperation.id == operation.id,
            CleaningOperation.operation_token == operation.operation_token,
            CleaningOperation.state == "succeeded",
            CleaningOperation.cost_state == "held",
            CleaningOperation.actual_cost.is_(None),
        )
        .values(
            actual_cost=actual_decimal,
            cost_state="settled",
            settled_at=datetime.now(timezone.utc),
        )
    )
    session.expire(operation)
    return result.rowcount == 1


def send_admitted_operation(
    session: Session,
    operation: CleaningOperation,
    *,
    daily_limit: Decimal,
    acceptance_run_limit: Decimal | None = None,
    sender: Callable[[], T],
) -> T | None:
    """Commit admission before one external send and retain unknown on loss."""

    admission = admit_operation(
        session,
        operation,
        daily_limit=daily_limit,
        acceptance_run_limit=acceptance_run_limit,
    )
    if not admission.acquired:
        return None
    session.commit()
    try:
        return sender()
    except Exception:
        session.rollback()
        mark_response_lost(session, operation, error_code="TRANSPORT_UNKNOWN")
        session.commit()
        raise


__all__ = [
    "admit_operation",
    "AdmissionResult",
    "conservative_cost",
    "mark_response_lost",
    "mark_succeeded",
    "settle_operation",
    "LegacyReconciliationRequired",
    "operation_key",
    "prompt_input_upper_bound",
    "operation_marker_name",
    "dify_marker_matches",
    "prepare_operation",
    "send_admitted_operation",
]
