"""Durable, domain-owned send operations for cleaning providers."""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Callable, TypeVar
from zoneinfo import ZoneInfo

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import CleaningBatch, CleaningOperation, ModelCleaningTask


class LegacyReconciliationRequired(RuntimeError):
    """A pre-journal owner must be manually reconciled before a new send."""


class ModelPriceWindowError(ValueError):
    """Paid request was refused locally before any provider send."""


class ModelDispatchBlocked(ValueError):
    """An unresolved operation or a budget boundary. No content verdict."""

    def __init__(self, message: str, *, budget: bool = False):
        super().__init__(message)
        self.code = "MODEL_BUDGET_EXCEEDED" if budget else "MODEL_RETRY_RECONCILIATION_REQUIRED"


MODEL_DISPATCH_ERRORS = frozenset(
    {
        "MODEL_PRICE_WINDOW_INVALID",
        "MODEL_BUDGET_EXCEEDED",
        "MODEL_DAILY_BUDGET_EXCEEDED",
        "MODEL_RETRY_RECONCILIATION_REQUIRED",
    }
)


@dataclass(frozen=True)
class AdmissionResult:
    acquired: bool
    operation: CleaningOperation


BJT = ZoneInfo("Asia/Shanghai")
MILLION = Decimal(1_000_000)
MONEY_QUANTUM = Decimal("0.000001")
T = TypeVar("T")
_RUN_ID_RE = re.compile(r"^cleaning-[0-9a-f]{32}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def operation_key(
    *,
    kind: str,
    owner_type: str,
    owner_id: str,
    request_fingerprint: str,
    generation: int,
    ordinal: int,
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


def acceptance_run_limit(value: object) -> Decimal:
    """Validate and normalize the server-owned acceptance budget cap."""
    try:
        limit = Decimal(str(value))
    except Exception as exc:
        raise ValueError("验收运行预算限制非法") from exc
    if not limit.is_finite() or limit < 0:
        raise ValueError("验收运行预算限制非法")
    return limit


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

    return (
        len(
            json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        )
        + 128
    )


def operation_marker_name(name: str, marker: str, *, max_length: int = 300) -> str:
    suffix = f"__op-{marker}"
    if len(suffix) >= max_length:
        raise ValueError("operation marker 超出名称上限")
    return f"{name[: max_length - len(suffix)]}{suffix}"


def acceptance_run_snapshot(session: Session, batch_id: str | None) -> dict[str, object]:
    """Return the server-owned acceptance identity captured on a batch."""
    if not batch_id:
        return {}
    metadata = session.scalar(
        select(CleaningBatch.common_metadata).where(CleaningBatch.id == batch_id)
    )
    value = (metadata or {}).get("_acceptance_run") if isinstance(metadata, dict) else None
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("验收运行快照格式非法")
    run_id = str(value.get("id") or "")
    fingerprint = str(value.get("fingerprint") or "")
    limit = acceptance_run_limit(value.get("limit_yuan"))
    if not _RUN_ID_RE.fullmatch(run_id) or not _HEX64_RE.fullmatch(fingerprint):
        raise ValueError("验收运行身份格式非法")
    return {
        "acceptance_run_id": run_id,
        "acceptance_run_fingerprint": fingerprint,
        "acceptance_run_limit": limit,
    }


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


def adopt_dify_operation(session: Session, operation: CleaningOperation, client) -> str | None:
    """Resolve one response-lost Dify create from the bounded inventory.

    A zero or ambiguous inventory is deliberately left unresolved.  This
    helper never creates, selects, or deletes a remote document.
    """

    if operation.state != "unknown" or not operation.provider_marker:
        return None
    matches = dify_marker_matches(client, operation.provider_marker)
    if len(matches) != 1:
        return None
    resource_id = str(matches[0].get("id") or "")
    if not resource_id:
        return None
    if not mark_succeeded(
        session,
        operation,
        provider_resource_id=resource_id,
    ):
        return None
    return resource_id


def mark_business_applied(session: Session, operation: CleaningOperation) -> bool:
    """Fence the operation's local business projection in the same transaction."""

    result = session.execute(
        update(CleaningOperation)
        .where(
            CleaningOperation.id == operation.id,
            CleaningOperation.operation_token == operation.operation_token,
            CleaningOperation.state == "succeeded",
            CleaningOperation.business_applied_at.is_(None),
        )
        .values(business_applied_at=datetime.now(timezone.utc))
    )
    session.expire(operation)
    return result.rowcount == 1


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
    price_currency: str | None = None,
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
    # Batch acceptance identity is server-owned.  A caller may attach the
    # exact snapshot during the first send, but may not invent or replace it.
    server_snapshot = acceptance_run_snapshot(session, batch_id)
    caller_identity = any(
        value is not None
        for value in (acceptance_run_id, acceptance_run_fingerprint, acceptance_run_limit)
    )
    if server_snapshot and not caller_identity:
        acceptance_run_id = str(server_snapshot["acceptance_run_id"])
        acceptance_run_fingerprint = str(server_snapshot["acceptance_run_fingerprint"])
        acceptance_run_limit = Decimal(str(server_snapshot["acceptance_run_limit"]))
    elif server_snapshot and caller_identity:
        if (
            acceptance_run_id != server_snapshot["acceptance_run_id"]
            or acceptance_run_fingerprint != server_snapshot["acceptance_run_fingerprint"]
            or Decimal(str(acceptance_run_limit))
            != Decimal(str(server_snapshot["acceptance_run_limit"]))
        ):
            raise ValueError("验收运行身份必须继承清洗批次服务端快照")
    elif caller_identity:
        raise ValueError("验收运行身份必须来自清洗批次服务端快照")
    guard = session.scalar(
        select(CleaningOperation).where(
            CleaningOperation.kind == "legacy_owner_guard",
            CleaningOperation.owner_type == owner_type,
            CleaningOperation.owner_id == owner_id,
        )
    )

    def refresh_prepared_ticket(ticket: CleaningOperation) -> CleaningOperation:
        nonlocal input_price_per_million, output_price_per_million
        nonlocal price_model, price_mode, price_currency, price_version
        nonlocal price_effective_date, price_valid_until
        nonlocal input_token_ceiling, output_token_ceiling
        new_acceptance_run_id = acceptance_run_id
        new_acceptance_run_fingerprint = acceptance_run_fingerprint
        new_acceptance_run_limit = acceptance_run_limit
        if ticket.state != "prepared" or ticket.cost_state not in {None, "none", ""}:
            return ticket
        if ticket.request_fingerprint != request_fingerprint or ticket.owner_id != owner_id:
            raise LegacyReconciliationRequired("EXACT_PREPARED_OPERATION_SCOPE_MISMATCH")
        if ticket.sent_at is not None or ticket.admission_day is not None:
            return ticket
        ticket_has_acceptance = any(
            value is not None
            for value in (
                ticket.acceptance_run_id,
                ticket.acceptance_run_fingerprint,
                ticket.acceptance_run_limit,
            )
        )
        if ticket_has_acceptance and not caller_identity:
            new_acceptance_run_id = ticket.acceptance_run_id
            new_acceptance_run_fingerprint = ticket.acceptance_run_fingerprint
            new_acceptance_run_limit = ticket.acceptance_run_limit
        elif ticket_has_acceptance and (
            ticket.acceptance_run_id != new_acceptance_run_id
            or ticket.acceptance_run_fingerprint != new_acceptance_run_fingerprint
            or Decimal(str(ticket.acceptance_run_limit)) != Decimal(str(new_acceptance_run_limit))
        ):
            raise LegacyReconciliationRequired("EXACT_PREPARED_OPERATION_RUN_MISMATCH")
        caller_price_pair = (
            input_price_per_million is not None or output_price_per_million is not None
        )
        if (input_price_per_million is None) != (output_price_per_million is None):
            raise ValueError("价格快照必须同时提供 input/output 单价")
        if input_price_per_million is None and output_price_per_million is None:
            input_price_per_million = ticket.input_price_per_million
            output_price_per_million = ticket.output_price_per_million
        price_fields_supplied = caller_price_pair or any(
            value not in (None, "", 0)
            for value in (
                price_model,
                price_mode,
                price_currency if price_currency != "CNY" else "",
                price_version,
                price_effective_date,
                price_valid_until,
                input_token_ceiling,
                output_token_ceiling,
            )
        )
        paid_kind = kind != "bailian_file_upload"
        effective_currency = price_currency if price_currency is not None else ticket.price_currency
        if (
            paid_kind
            and price_fields_supplied
            and not all(
                (
                    price_model,
                    price_mode,
                    effective_currency,
                    input_price_per_million is not None,
                    output_price_per_million is not None,
                    price_version,
                    price_effective_date,
                    price_valid_until,
                    input_token_ceiling > 0,
                    output_token_ceiling > 0,
                )
            )
        ):
            raise ValueError("价格快照必须提供完整不可变字段")
        if paid_kind and not price_fields_supplied:
            input_price_per_million = ticket.input_price_per_million
            output_price_per_million = ticket.output_price_per_million
            price_model = ticket.price_model
            price_mode = ticket.price_mode
            price_currency = ticket.price_currency
            price_version = ticket.price_version
            price_effective_date = ticket.price_effective_date
            price_valid_until = ticket.price_valid_until
            input_token_ceiling = ticket.input_token_ceiling
            output_token_ceiling = ticket.output_token_ceiling
        values = {
            "price_model": price_model or ticket.price_model,
            "price_mode": price_mode or ticket.price_mode,
            "price_currency": effective_currency,
            "input_price_per_million": input_price_per_million,
            "output_price_per_million": output_price_per_million,
            "price_version": price_version or ticket.price_version,
            "price_effective_date": price_effective_date or ticket.price_effective_date,
            "price_valid_until": price_valid_until or ticket.price_valid_until,
            "input_token_ceiling": input_token_ceiling or ticket.input_token_ceiling,
            "output_token_ceiling": output_token_ceiling or ticket.output_token_ceiling,
            "acceptance_run_id": new_acceptance_run_id
            if new_acceptance_run_id is not None
            else ticket.acceptance_run_id,
            "acceptance_run_fingerprint": new_acceptance_run_fingerprint
            if new_acceptance_run_fingerprint is not None
            else ticket.acceptance_run_fingerprint,
            "acceptance_run_limit": new_acceptance_run_limit
            if new_acceptance_run_limit is not None
            else ticket.acceptance_run_limit,
        }

        def _same(column, value):
            return column.is_(None) if value is None else column == value

        old_snapshot = {
            CleaningOperation.price_model: ticket.price_model,
            CleaningOperation.price_mode: ticket.price_mode,
            CleaningOperation.price_currency: ticket.price_currency,
            CleaningOperation.input_price_per_million: ticket.input_price_per_million,
            CleaningOperation.output_price_per_million: ticket.output_price_per_million,
            CleaningOperation.price_version: ticket.price_version,
            CleaningOperation.price_effective_date: ticket.price_effective_date,
            CleaningOperation.price_valid_until: ticket.price_valid_until,
            CleaningOperation.input_token_ceiling: ticket.input_token_ceiling,
            CleaningOperation.output_token_ceiling: ticket.output_token_ceiling,
            CleaningOperation.acceptance_run_id: ticket.acceptance_run_id,
            CleaningOperation.acceptance_run_fingerprint: ticket.acceptance_run_fingerprint,
            CleaningOperation.acceptance_run_limit: ticket.acceptance_run_limit,
        }
        result = session.execute(
            update(CleaningOperation)
            .where(
                CleaningOperation.id == ticket.id,
                CleaningOperation.operation_token == ticket.operation_token,
                CleaningOperation.state == "prepared",
                CleaningOperation.cost_state.in_((None, "none", "")),
                CleaningOperation.sent_at.is_(None),
                CleaningOperation.admission_day.is_(None),
                CleaningOperation.request_fingerprint == request_fingerprint,
                CleaningOperation.owner_type == owner_type,
                CleaningOperation.owner_id == owner_id,
                *(_same(column, value) for column, value in old_snapshot.items()),
            )
            .values(**values)
        )
        session.expire(ticket)
        if result.rowcount != 1:
            return session.get(CleaningOperation, ticket.id) or ticket
        return ticket

    confirmed_dify_compensation = False
    if kind == "dify_document_create":
        latest = session.scalar(
            select(CleaningOperation)
            .where(
                CleaningOperation.kind == kind,
                CleaningOperation.owner_type == owner_type,
                CleaningOperation.owner_id == owner_id,
                CleaningOperation.batch_id == batch_id,
                CleaningOperation.request_fingerprint == request_fingerprint,
                CleaningOperation.ordinal == ordinal,
            )
            .order_by(CleaningOperation.generation.desc())
            .limit(1)
        )
        if latest is not None and latest.resolution == "publication_cleanup_pending":
            raise LegacyReconciliationRequired("DIFY_PUBLICATION_CLEANUP_PENDING")
        if latest is not None and latest.resolution == "publication_compensated":
            generation = latest.generation + 1
            confirmed_dify_compensation = True
        elif latest is not None and latest.generation > 0:
            generation = latest.generation

    if guard is not None and generation == 0:
        prepared_ticket = session.scalar(
            select(CleaningOperation)
            .where(
                CleaningOperation.kind == kind,
                CleaningOperation.owner_type == owner_type,
                CleaningOperation.owner_id == owner_id,
                CleaningOperation.request_fingerprint == request_fingerprint,
                CleaningOperation.ordinal == ordinal,
                CleaningOperation.generation >= 1,
                CleaningOperation.state.in_(("prepared", "sending", "unknown", "succeeded")),
            )
            .order_by(CleaningOperation.generation.desc())
        )
        if prepared_ticket is None:
            raise LegacyReconciliationRequired("EXACT_PREPARED_OPERATION_TICKET_REQUIRED")
        if provider_marker and prepared_ticket.provider_marker != provider_marker:
            raise LegacyReconciliationRequired("EXACT_PREPARED_OPERATION_TICKET_SCOPE_MISMATCH")
        return refresh_prepared_ticket(prepared_ticket)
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
    existing = session.scalar(
        select(CleaningOperation).where(CleaningOperation.operation_key == key)
    )
    if existing is not None:
        # A manually verified generation-0 absence row is retained as the
        # audit source.  Once its exact next-generation ticket exists, the
        # normal worker must consume that ticket instead of returning the
        # settled source row and silently skipping the authorized retry.
        if existing.state == "settled_absent":
            ticket = session.scalar(
                select(CleaningOperation)
                .where(
                    CleaningOperation.kind == kind,
                    CleaningOperation.owner_type == owner_type,
                    CleaningOperation.owner_id == owner_id,
                    CleaningOperation.request_fingerprint == request_fingerprint,
                    CleaningOperation.ordinal == ordinal,
                    CleaningOperation.generation == int(existing.generation or 0) + 1,
                    CleaningOperation.state.in_(("prepared", "sending", "unknown", "succeeded")),
                )
                .order_by(CleaningOperation.id)
            )
            if ticket is None:
                raise LegacyReconciliationRequired("EXACT_PREPARED_OPERATION_TICKET_REQUIRED")
            if provider_marker and ticket.provider_marker != provider_marker:
                raise LegacyReconciliationRequired("EXACT_PREPARED_OPERATION_SCOPE_MISMATCH")
            return refresh_prepared_ticket(ticket)
        return refresh_prepared_ticket(existing)
    if guard is not None and generation >= 1 and not confirmed_dify_compensation:
        raise LegacyReconciliationRequired("EXACT_PREPARED_OPERATION_TICKET_REQUIRED")
    unresolved = session.scalar(
        select(CleaningOperation.id).where(
            CleaningOperation.owner_type == owner_type,
            CleaningOperation.owner_id == owner_id,
            CleaningOperation.kind == kind,
            CleaningOperation.state.in_(("sending", "unknown")),
        )
    )
    if unresolved is not None:
        if kind == "bailian_realtime_call":
            raise ModelDispatchBlocked("owner 存在未解决的 sending/unknown 操作，禁止新一代发送")
        raise ValueError("owner 存在未解决的 sending/unknown 操作，禁止新一代发送")
    settled_source = session.scalar(
        select(CleaningOperation.id).where(
            CleaningOperation.owner_type == owner_type,
            CleaningOperation.owner_id == owner_id,
            CleaningOperation.state == "settled_absent",
        )
    )
    if settled_source is not None and not confirmed_dify_compensation:
        prepared_ticket = session.scalar(
            select(CleaningOperation)
            .where(
                CleaningOperation.kind == kind,
                CleaningOperation.owner_type == owner_type,
                CleaningOperation.owner_id == owner_id,
                CleaningOperation.request_fingerprint == request_fingerprint,
                CleaningOperation.ordinal == ordinal,
                CleaningOperation.generation >= 1,
                CleaningOperation.state.in_(("prepared", "sending", "unknown", "succeeded")),
            )
            .order_by(CleaningOperation.generation.desc())
        )
        if prepared_ticket is None:
            raise LegacyReconciliationRequired("EXACT_PREPARED_OPERATION_TICKET_REQUIRED")
        if provider_marker and prepared_ticket.provider_marker != provider_marker:
            raise LegacyReconciliationRequired("EXACT_PREPARED_OPERATION_SCOPE_MISMATCH")
        return refresh_prepared_ticket(prepared_ticket)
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
        price_currency=price_currency or "CNY",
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
) -> AdmissionResult:
    daily_limit = Decimal(str(daily_limit))
    if not daily_limit.is_finite() or daily_limit < 0:
        raise ValueError("当日预算限制必须为有限非负数")
    if operation.state != "prepared":
        return AdmissionResult(False, operation)
    paid = operation.kind not in {"bailian_file_upload", "dify_document_create"}
    if paid:
        if operation.input_price_per_million is None or operation.output_price_per_million is None:
            raise ModelPriceWindowError("缺少不可变价格快照")
        if (
            not operation.price_model
            or not operation.price_mode
            or operation.price_currency != "CNY"
            or not operation.price_version
            or not operation.price_effective_date
            or not operation.price_valid_until
        ):
            raise ModelPriceWindowError("价格快照不完整")
        input_rate = Decimal(str(operation.input_price_per_million))
        output_rate = Decimal(str(operation.output_price_per_million))
        if (
            not input_rate.is_finite()
            or not output_rate.is_finite()
            or input_rate <= 0
            or output_rate <= 0
        ):
            raise ModelPriceWindowError("价格必须为有限正数")
    if (operation.acceptance_run_id is None) != (operation.acceptance_run_fingerprint is None) or (
        operation.acceptance_run_id is not None and operation.acceptance_run_limit is None
    ):
        raise ValueError("验收运行身份或预算限制不完整")
    if operation.acceptance_run_id and (
        not operation.acceptance_run_fingerprint
        or operation.acceptance_run_limit is None
        or Decimal(str(operation.acceptance_run_limit)) < 0
    ):
        raise ValueError("验收运行身份或服务端预算限制缺失")
    day = _admission_day(now)
    if (
        paid
        and not operation.price_effective_date <= day.isoformat() <= operation.price_valid_until
    ):
        raise ModelPriceWindowError("价格快照不在有效期")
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
        raise ModelDispatchBlocked("当日模型预算不足", budget=True)
    if operation.acceptance_run_id:
        _advisory_lock(session, f"run:{operation.acceptance_run_id}")
        run_rows = session.execute(
            select(
                CleaningOperation.acceptance_run_fingerprint,
                CleaningOperation.acceptance_run_limit,
                CleaningOperation.cost_state,
                CleaningOperation.reserved_cost_high,
                CleaningOperation.actual_cost,
            ).where(CleaningOperation.acceptance_run_id == operation.acceptance_run_id)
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
        if run_total + cost > Decimal(str(operation.acceptance_run_limit)):
            raise ModelDispatchBlocked("验收运行预算不足", budget=True)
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
    sender: Callable[[], T],
    on_success: Callable[[T], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
) -> T | None:
    """Commit admission before one external send and retain unknown on loss."""

    admission = admit_operation(
        session,
        operation,
        daily_limit=daily_limit,
    )
    if not admission.acquired:
        return None
    session.commit()
    try:
        value = sender()
        if on_success is not None:
            on_success(value)
        return value
    except Exception as exc:
        if on_error is not None:
            on_error(exc)
        else:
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
    "adopt_dify_operation",
    "mark_business_applied",
    "prepare_operation",
    "send_admitted_operation",
]
