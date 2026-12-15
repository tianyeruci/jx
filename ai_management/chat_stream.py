"""Bound streaming work per API process and stop known remote jobs on disconnect."""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable, Generator, Iterator
from contextlib import asynccontextmanager, contextmanager

import anyio
from fastapi import Request
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from .errors import ServiceError, dify_error

logger = logging.getLogger(__name__)


class ChatAdmission:
    """One event loop per API worker. The reservation covers the entire SSE response."""

    def __init__(self, limit: int = 20, waiting: int = 8, timeout: float = 1.0) -> None:
        self._slots = asyncio.BoundedSemaphore(limit)
        self._capacity = limit + waiting
        self._timeout = timeout
        self._count = 0
        # Bound the short synchronous write transaction inside the existing
        # admission limit. It holds no slots during retrieval or generation.
        self._preparing = threading.BoundedSemaphore(min(4, limit))

    @contextmanager
    def prepare_business(self, deadline: float | None = None) -> Iterator[None]:
        wait = self._timeout if deadline is None else max(0.0, deadline - time.monotonic())
        if not self._preparing.acquire(timeout=wait):
            raise dify_error("", rate_limited=True)
        try:
            yield
        finally:
            self._preparing.release()

    @asynccontextmanager
    async def reserve(self) -> AsyncIterator[float]:
        deadline = time.monotonic() + self._timeout
        if self._count >= self._capacity:
            raise dify_error("", rate_limited=True)
        self._count += 1
        try:
            try:
                async with asyncio.timeout(self._timeout):
                    await self._slots.acquire()
            except TimeoutError:
                raise dify_error("", rate_limited=True) from None
            try:
                yield deadline
            finally:
                self._slots.release()
        finally:
            self._count -= 1


async def reserve_chat(request: Request) -> AsyncIterator[None]:
    async with request.app.state.chat_admission.reserve() as deadline:
        request.state.chat_deadline = deadline
        yield


def chat_conversation_id(current: str, item: dict, data: dict, *, limit: int) -> str:
    """Some Chatflow events omit the ID. A stream must never switch conversations."""
    for value in (item.get("conversation_id"), data.get("conversation_id")):
        if value is None or value == "":
            continue
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > limit
            or (current and value != current)
        ):
            raise ServiceError("DIFY_RESPONSE_INVALID", "Dify 对话标识无效或不一致", 502, True)
        current = value
    return current


def check_chat_event(event: str, item: dict, data: dict) -> str:
    """A failed workflow may still be followed by an apparent success frame."""
    statuses = {str(s).lower() for s in (item.get("status"), data.get("status")) if s}
    if event in {"error", "workflow_error"} or (
        event in {"workflow_finished", "message_end", "message_finished"}
        and statuses.intersection({"failed", "error", "cancelled", "canceled", "partial-succeeded"})
    ):
        raise dify_error("")
    if event in {"workflow_finished", "message_end", "message_finished"}:
        if statuses == {"stopped"}:
            return "stopped"
        if statuses - {"completed", "success", "succeeded"}:
            raise ServiceError("DIFY_RESPONSE_INVALID", "Dify 对话返回了无效终态", 502, True)
    return "completed"


class StreamControl:
    """Share only a one-shot stop callback, never the generator or its SQL session."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop: Callable[[], object] | None = None
        self.cancelled = False

    def register(self, stop: Callable[[], object]) -> None:
        with self._lock:
            if not self.cancelled:
                self._stop = stop
                return
        self._invoke(stop)

    def complete(self) -> None:
        with self._lock:
            self._stop = None

    def disconnect(self) -> None:
        self.stop(disconnected=True)

    def stop(self, *, disconnected: bool = False) -> None:
        with self._lock:
            if disconnected:
                self.cancelled = True
            stop, self._stop = self._stop, None
        if stop is not None:
            self._invoke(stop)

    @staticmethod
    def _invoke(stop: Callable[[], object]) -> None:
        try:
            stop()
        except Exception:
            logger.warning("upstream stop was not acknowledged")


class ChatStreamingResponse(StreamingResponse):
    """Stop the provider even while a worker thread is blocked reading the next event."""

    def __init__(self, stream: Generator[bytes, None, None], control: StreamControl, **kwargs):
        super().__init__(stream, **kwargs)
        self._source = stream
        self._control = control

    def _close_stream(self) -> None:
        # Business preparation already holds a lock. An unstarted Python generator
        # skips its finally on close, so enter its initial, local-only event first.
        if inspect.getgeneratorstate(self._source) == inspect.GEN_CREATED:
            next(self._source, None)
        self._source.close()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def listen() -> None:
            await self.listen_for_disconnect(receive)
            await anyio.to_thread.run_sync(self._control.disconnect)
            group.cancel_scope.cancel()

        try:
            async with anyio.create_task_group() as group:
                group.start_soon(listen)
                try:
                    await self.stream_response(send)
                except OSError:
                    await anyio.to_thread.run_sync(self._control.disconnect)
                finally:
                    group.cancel_scope.cancel()
        finally:
            # Do not close from the listener while next() is running.
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(self._close_stream)
