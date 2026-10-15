"""Database-backed ownership leases for cleaning workers."""

from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator, Type

from sqlalchemy import event, update


class LeaseLost(RuntimeError):
    """The worker no longer owns its row."""


def _utc(value: datetime | None = None) -> datetime:
    current = value or datetime.now(timezone.utc)
    return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class LeaseHandle:
    model: Type
    row_id: str
    token: str
    ttl: timedelta
    active_states: frozenset[str]


def _conditional_fence(session, handle: LeaseHandle, *, now: datetime) -> int:
    with session.no_autoflush:
        result = session.connection().execute(
            update(handle.model)
            .where(
                handle.model.id == handle.row_id,
                handle.model.lease_token == handle.token,
                handle.model.lease_expires_at.is_not(None),
                handle.model.lease_expires_at > now,
                handle.model.status.in_(handle.active_states),
            )
            .values(lease_expires_at=handle.model.lease_expires_at)
            .execution_options(synchronize_session=False)
        )
    return int(result.rowcount or 0)


def _renew(session, handle: LeaseHandle, *, now: datetime) -> int:
    with session.no_autoflush:
        result = session.connection().execute(
            update(handle.model)
            .where(
                handle.model.id == handle.row_id,
                handle.model.lease_token == handle.token,
                handle.model.lease_expires_at.is_not(None),
                handle.model.lease_expires_at > now,
                handle.model.status.in_(handle.active_states),
            )
            .values(lease_expires_at=now + handle.ttl)
            .execution_options(synchronize_session=False)
        )
    return int(result.rowcount or 0)


def claim_owner(
    session,
    model: Type,
    row_id: str,
    allowed_states: set[str] | frozenset[str],
    *,
    ttl: timedelta = timedelta(minutes=30),
    now: datetime | None = None,
) -> LeaseHandle:
    if ttl <= timedelta(0):
        raise ValueError("租约 TTL 必须为正数")
    states = frozenset(str(item) for item in allowed_states)
    if not states:
        raise ValueError("必须提供可持有的状态")
    current = _utc(now)
    handle = LeaseHandle(model, row_id, uuid.uuid4().hex, ttl, states)
    with session.no_autoflush:
        result = session.execute(
            update(model)
            .where(
                model.id == row_id,
                model.status.in_(states),
                (model.lease_token.is_(None))
                | (model.lease_expires_at.is_(None))
                | (model.lease_expires_at <= current),
            )
            .values(lease_token=handle.token, lease_expires_at=current + ttl)
            .execution_options(synchronize_session=False)
        )
    if result.rowcount != 1:
        session.rollback()
        raise LeaseLost("清洗行已被其他 worker 持有")
    session.commit()
    return handle


class WorkerLease:
    def __init__(
        self,
        handle: LeaseHandle,
        session_factory: Callable[[], object],
        *,
        heartbeat_interval: float = 300.0,
    ):
        if heartbeat_interval <= 0:
            raise ValueError("heartbeat interval 必须为正数")
        self.handle = handle
        self.session_factory = session_factory
        self.heartbeat_interval = heartbeat_interval
        self.lost = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._bindings: list[tuple[object, object, object]] = []
        self._fenced_transactions: dict[object, object] = {}

    def fence(self, session, *, now: datetime | None = None) -> None:
        if self.lost.is_set():
            raise LeaseLost("清洗租约已丢失")
        if _conditional_fence(session, self.handle, now=_utc(now)) != 1:
            self.lost.set()
            raise LeaseLost("清洗租约已丢失")

    def heartbeat_once(self, *, now: datetime | None = None) -> None:
        session = self.session_factory()
        try:
            # Keep heartbeat I/O bounded without changing application-wide
            # transaction timeout policy.
            connection = session.connection()
            if connection.dialect.name == "postgresql":
                connection.exec_driver_sql("SET LOCAL lock_timeout = '1000ms'")
                connection.exec_driver_sql("SET LOCAL statement_timeout = '2000ms'")
            if self.lost.is_set() or _renew(session, self.handle, now=_utc(now)) != 1:
                self.lost.set()
                raise LeaseLost("清洗租约已丢失")
            session.commit()
        except Exception:
            self.lost.set()
            session.rollback()
            raise
        finally:
            session.close()

    def _run(self) -> None:
        while not self._stop.wait(self.heartbeat_interval):
            try:
                self.heartbeat_once()
            except Exception:
                self.lost.set()
                return

    def start(self) -> "WorkerLease":
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="cleaning-lease", daemon=True)
            self._thread.start()
        return self

    def bind(self, session):
        def before_flush(_session, _flush_context, _instances):
            self._fence_transaction(_session)

        def before_commit(_session):
            self._fence_transaction(_session)

        event.listen(session, "before_flush", before_flush)
        event.listen(session, "before_commit", before_commit)
        self._bindings.append((session, before_flush, before_commit))
        return session

    def _fence_transaction(self, session) -> None:
        if self.lost.is_set():
            raise LeaseLost("清洗租约已丢失")
        transaction = session.get_transaction()
        if transaction is not None and self._fenced_transactions.get(session) is transaction:
            return
        self.fence(session)
        if transaction is not None:
            self._fenced_transactions[session] = transaction

    def unbind(self, session) -> None:
        for bound, before_flush, before_commit in list(self._bindings):
            if bound is session:
                event.remove(session, "before_flush", before_flush)
                event.remove(session, "before_commit", before_commit)
                self._bindings.remove((bound, before_flush, before_commit))
                self._fenced_transactions.pop(session, None)

    @contextmanager
    def bound(self, session) -> Iterator[object]:
        self.bind(session)
        try:
            yield session
        finally:
            self.unbind(session)

    def release(self, session_factory=None) -> bool:
        session = (session_factory or self.session_factory)()
        try:
            with session.no_autoflush:
                result = session.execute(
                    update(self.handle.model)
                    .where(
                        self.handle.model.id == self.handle.row_id,
                        self.handle.model.lease_token == self.handle.token,
                    )
                    .values(lease_token=None, lease_expires_at=None)
                    .execution_options(synchronize_session=False)
                )
            session.commit()
            return int(result.rowcount or 0) == 1
        finally:
            session.close()

    def stop(self, *, release: bool = False, release_session_factory=None) -> None:
        self._stop.set()
        if self._thread is not None:
            # The wait event normally wakes immediately; the hard bound is a
            # safety net when a database call is slow.
            self._thread.join(timeout=3.0)
            self._thread = None
        for session, _, _ in list(self._bindings):
            self.unbind(session)
        if release and not self.lost.is_set():
            self.release(release_session_factory)


def _legacy_handle(model, row_id, token, states):
    return LeaseHandle(model, row_id, token, timedelta(minutes=30), frozenset(states))


def heartbeat_file(session, file_id: str, token: str, *, ttl_minutes: int = 30, now=None) -> None:
    from .models import CleaningFile

    handle = _legacy_handle(CleaningFile, file_id, token, {"processing"})
    if _renew(session, handle, now=_utc(now)) != 1:
        raise LeaseLost("清洗租约已丢失")


def heartbeat_model_task(
    session, task_id: str, token: str, *, ttl_minutes: int = 30, now=None
) -> None:
    from .models import ModelCleaningTask

    handle = _legacy_handle(
        ModelCleaningTask,
        task_id,
        token,
        {"running", "validating", "batch_uploading", "batch_running"},
    )
    if _renew(session, handle, now=_utc(now)) != 1:
        raise LeaseLost("清洗租约已丢失")


def fence_file(session, file_id: str, token: str, *, now=None) -> None:
    from .models import CleaningFile

    WorkerLease(
        _legacy_handle(CleaningFile, file_id, token, {"processing"}), lambda: session
    ).fence(session, now=now)


def fence_model_task(session, task_id: str, token: str, *, now=None) -> None:
    from .models import ModelCleaningTask

    WorkerLease(
        _legacy_handle(
            ModelCleaningTask,
            task_id,
            token,
            {"running", "validating", "batch_uploading", "batch_running"},
        ),
        lambda: session,
    ).fence(session)


__all__ = [
    "LeaseHandle",
    "LeaseLost",
    "WorkerLease",
    "claim_owner",
    "fence_file",
    "fence_model_task",
    "heartbeat_file",
    "heartbeat_model_task",
]
