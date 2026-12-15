from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import time
from collections import Counter
from dataclasses import dataclass, field

import httpx

if __package__:
    from .acceptance_budget import Blocked, admit_http
    from .evaluate_business_e2e import StreamObservation, percentile
else:
    from acceptance_budget import Blocked, admit_http
    from evaluate_business_e2e import StreamObservation, percentile


class MeasureStatus:
    """Optional test-only ASGI wrapper: clock at request entry and first complete status.

    The callback receives milliseconds, or None if a request produced no valid
    initial status. The listener and SSE stream are left unchanged.
    """

    def __init__(self, app, observe, *, clock=time.perf_counter):
        self.app, self.observe, self.clock = app, observe, clock

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") != "/internal/v1/business/chat":
            return await self.app(scope, receive, send)
        start = self.clock()
        obs = StreamObservation()
        buffer = bytearray()
        done = False

        async def measured_send(message):
            nonlocal done
            if not done and message["type"] == "http.response.body":
                stamp = (self.clock() - start) * 1000
                buffer.extend(message.get("body", b""))
                while b"\n" in buffer:
                    line, _, rest = buffer.partition(b"\n")
                    buffer[:] = rest
                    obs.line(line.rstrip(b"\r").decode(errors="replace"), stamp)
                    if obs.first_status_ms is not None or obs.problem:
                        done = True
                        break
                if len(buffer) > 65536:
                    done = True
            await send(message)

        try:
            await self.app(scope, receive, measured_send)
        finally:
            self.observe(None if obs.problem else obs.first_status_ms)


@dataclass(slots=True)
class Result:
    ok: bool
    first_event_ms: float | None
    total_ms: float
    error: str = ""
    first_answer_ms: float | None = None
    end_ms: float | None = None
    conversation_id: str = field(default="", repr=False)


async def one_request(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    token: str,
    user_id: str,
    conversation_id: str = "",
) -> Result:
    started = time.perf_counter()
    obs = StreamObservation()
    body = {"query": "请用两句话说明商业问题分析为什么要先验证假设。"}
    if conversation_id:
        body["conversation_id"] = conversation_id
    try:
        async with client.stream(
            "POST",
            f"{base_url.rstrip('/')}/internal/v1/business/chat",
            headers={"X-Internal-Token": token, "X-User-Id": user_id},
            json=body,
        ) as response:
            response.raise_for_status()
            if not response.headers.get("content-type", "").startswith("text/event-stream"):
                raise ValueError("expected SSE")
            async for line in response.aiter_lines():
                obs.line(line, (time.perf_counter() - started) * 1000)
        if conversation_id and (obs.start or {}).get("conversation_id") != conversation_id:
            obs.problem = "conversation_changed"
        error = "" if obs.accepted() else obs.problem or "incomplete_stream"
    except httpx.HTTPStatusError as exc:
        error = f"http_{exc.response.status_code}"
    except Exception as exc:
        error = type(exc).__name__
    return Result(
        not error,
        obs.first_status_ms,
        (time.perf_counter() - started) * 1000,
        error,
        obs.first_answer_ms,
        obs.end_ms,
        str((obs.start or {}).get("conversation_id") or ""),
    )


async def run(args: argparse.Namespace) -> dict:
    timeout = args.timeout_seconds
    if min(args.concurrency, args.duration_seconds, timeout) <= 0:
        raise ValueError("并发数、时长与超时须为正数")
    results: list[Result] = []
    run_id = admit_http(
        kind="load",
        base_url=args.base_url,
        token=args.token,
        requests=[
            {"session": i, "duration_seconds": args.duration_seconds, "timeout_seconds": timeout}
            for i in range(args.concurrency)
        ],
    )
    limits = httpx.Limits(
        max_connections=args.concurrency, max_keepalive_connections=args.concurrency
    )
    async with httpx.AsyncClient(timeout=timeout, limits=limits, trust_env=False) as client:
        start = time.monotonic()
        deadline = start + args.duration_seconds

        async def session(worker: int) -> None:
            cid = ""
            user_id = f"load-{run_id}-{worker}"
            while time.monotonic() < deadline:
                try:
                    async with asyncio.timeout(timeout):
                        result = await one_request(
                            client,
                            base_url=args.base_url,
                            token=args.token,
                            user_id=user_id,
                            conversation_id=cid,
                        )
                except TimeoutError:
                    result = Result(False, None, timeout * 1000, "TimeoutError")
                if result.ok:
                    cid = result.conversation_id
                results.append(result)
                if not result.ok:
                    # Avoid hammering an overloaded service after a fast rejection.
                    await asyncio.sleep(min(0.25, max(0.0, deadline - time.monotonic())))

        await asyncio.gather(*(session(i) for i in range(args.concurrency)))
    times = [r.total_ms for r in results if r.ok]
    statuses = [r.first_event_ms for r in results if r.first_event_ms is not None]
    answers = [r.first_answer_ms for r in results if r.ok and r.first_answer_ms is not None]
    ends = [r.end_ms for r in results if r.ok and r.end_ms is not None]
    failures = [r.error for r in results if not r.ok]
    return {
        "measurement": "client",
        "sessions": args.concurrency,
        "elapsed_seconds": time.monotonic() - start,
        "requests": len(results),
        "succeeded": len(times),
        "failed": len(failures),
        "missing_status": len(results) - len(statuses),
        "first_status_p95_ms": percentile(statuses, 0.95),
        "first_answer_p95_ms": percentile(answers, 0.95),
        "end_p95_ms": percentile(ends, 0.95),
        "total_mean_ms": statistics.mean(times) if times else None,
        "errors": dict(Counter(failures)),
        "sample_errors": failures[:10],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="AI管理服务受控流式并发测试")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--token", default=os.getenv("INTERNAL_API_TOKEN", ""))
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--duration-seconds", type=int, default=600)
    parser.add_argument("--timeout-seconds", type=int, default=180)
    args = parser.parse_args()
    if not args.token:
        parser.error("缺少 INTERNAL_API_TOKEN")
    try:
        report = asyncio.run(run(args))
    except (Blocked, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["succeeded"] and not report["failed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
