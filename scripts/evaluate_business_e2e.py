from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import time
import uuid
from pathlib import Path
from typing import Any

import httpx


def percentile(values: list[float], ratio: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * ratio) - 1))]


def read_cases(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]


class StreamObservation:
    """Parse complete SSE frames in memory. Never serialize payloads into reports."""

    def __init__(self, *, tool: bool = False):
        self.tool = tool
        self.event = ""
        self.data: list[str] = []
        self.start: dict[str, Any] | None = None
        self.end: dict[str, Any] | None = None
        self.problem = ""
        self.progress = False
        self.answer: list[str] = []
        self.first_status_ms: float | None = None
        self.first_answer_ms: float | None = None
        self.end_ms: float | None = None
        self.sequence = 0

    def line(self, line: str, ms: float) -> None:
        if line.startswith("event:"):
            self.event = line[6:].strip()
        elif line.startswith("data:"):
            self.data.append(line[5:].removeprefix(" "))
        elif not line and (self.data or self.event):
            event, data = self.event, self.data
            self.event, self.data = "", []
            try:
                payload = json.loads("\n".join(data))
            except ValueError:
                self.problem = "malformed_frame"
                return
            if not event or not isinstance(payload, dict) or self.end is not None:
                self.problem = "invalid_event_order"
                return
            self._record(event, payload, ms)

    def _record(self, name: str, payload: dict, ms: float) -> None:
        self.sequence += 1
        if payload.get("schema_version") != "2.0":
            self.problem = "schema_mismatch"
        if not isinstance(payload.get("request_id"), str) or not payload["request_id"].strip():
            self.problem = "missing_request_id"
        if type(payload.get("sequence")) is not int or payload["sequence"] != self.sequence:
            self.problem = "sequence_mismatch"
        if name == "request_started":
            if self.start is not None or self.sequence != 1:
                self.problem = "duplicate_start"
            else:
                self.start = payload
            return
        if self.start is None:
            self.problem = "missing_start"
            return
        if self.start.get("request_id") != payload.get("request_id"):
            self.problem = "request_mismatch"
        if name == "status":
            code = payload.get("code")
            if not isinstance(code, str) or not code.strip():
                self.problem = "missing_status_code"
                return
            if self.first_status_ms is None:
                if code != ("generating" if self.tool else "retrieving"):
                    self.problem = "unexpected_initial_status"
                self.first_status_ms = ms
            if code == "progress_answer_started":
                if self.first_answer_ms is not None:
                    self.problem = "progress_after_answer"
                self.progress = True
            elif code == "final_answer_started":
                self.progress = False
        elif name == "answer_delta":
            delta = payload.get("delta")
            if not isinstance(delta, str) or self.first_status_ms is None:
                self.problem = "invalid_delta"
            elif not self.progress:
                if delta.strip() and self.first_answer_ms is None:
                    self.first_answer_ms = ms
                self.answer.append(delta)
        elif name == "message_end":
            self.end, self.end_ms = payload, ms
            if payload.get("status") != "completed" and not (self.tool and "status" not in payload):
                self.problem = "unsuccessful_end"
            if not self.tool and any(
                not self.start.get(k) or self.start[k] != payload.get(k)
                for k in ("conversation_id", "message_id")
            ):
                self.problem = "message_mismatch"
        elif self.tool or name != "retriever_resources":
            self.problem = "error_or_unknown_event"

    @property
    def final_text(self) -> str:
        return "".join(self.answer)

    def accepted(self) -> bool:
        return (
            not self.problem
            and not self.event
            and not self.data
            and self.end is not None
            and self.first_status_ms is not None
            and self.first_answer_ms is not None
            and not self.progress
            and bool(self.final_text.strip())
        )


def run_case(
    client: httpx.Client,
    *,
    base_url: str,
    token: str,
    case: dict[str, Any],
    user_marker: str | None = None,
) -> dict[str, Any]:
    headers = {"X-Internal-Token": token, "X-User-Id": f"e2e-{user_marker or uuid.uuid4().hex}"}
    observation = StreamObservation()
    api = f"{base_url}/internal/v1/business"
    checks = {"completed": False, "history_match": False, "local_cleanup_verified": False}
    error = ""
    started = time.perf_counter()
    try:
        with client.stream(
            "POST", f"{api}/chat", headers=headers, json={"query": case["query"]}
        ) as response:
            response.raise_for_status()
            if not response.headers.get("content-type", "").startswith("text/event-stream"):
                raise ValueError("expected SSE")
            for line in response.iter_lines():
                observation.line(line, (time.perf_counter() - started) * 1000)
        checks["completed"] = observation.accepted()
        answer = observation.final_text.lower()
        checks["must_contain"] = all(s.lower() in answer for s in case.get("must_contain", []))
        checks["must_not_contain"] = not any(
            s.lower() in answer for s in case.get("must_not_contain", [])
        )
        checks["current_contract"] = not (
            case.get("expected_course_ids") or case.get("expected_route_id")
        )
        if not checks["completed"]:
            error = observation.problem or "incomplete_stream"
    except Exception as exc:
        error = type(exc).__name__

    # Only the fresh synthetic user's own conversation can be addressed.
    ref = observation.start or {}
    cid = str(ref.get("conversation_id") or "")
    if checks["completed"] and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", cid):
        path = f"{api}/conversations/{cid}"
        try:
            history = client.get(f"{path}/messages", headers=headers)
            history.raise_for_status()
            messages = [
                i
                for i in history.json()["items"]
                if i.get("message_id") == ref.get("message_id") and i.get("role") == "assistant"
            ]
            checks["history_match"] = (
                len(messages) == 1
                and messages[0].get("status") == "completed"
                and messages[0].get("content") == observation.final_text
            )
        except Exception as exc:
            error = type(exc).__name__
        if checks["history_match"]:
            try:
                deleted = client.delete(path, headers=headers)
                deleted.raise_for_status()
                absent = client.get(f"{path}/messages", headers=headers)
                checks["local_cleanup_verified"] = (
                    deleted.json().get("deleted") is True
                    and absent.status_code == 404
                    and absent.json().get("code") == "CONVERSATION_NOT_FOUND"
                )
            except Exception as exc:
                error = type(exc).__name__
    return {
        "dify_cleanup": "unverified",
        "passed": all(checks.values()) and not error,
        "checks": checks,
        "first_status_ms": observation.first_status_ms,
        "first_token_ms": observation.first_answer_ms,
        "total_ms": observation.end_ms,
        "error": error,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="商业顾问轻量端到端评测")
    parser.add_argument("cases", type=Path)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--token", default=os.getenv("INTERNAL_API_TOKEN", ""))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not args.token:
        raise SystemExit("缺少 --token 或 INTERNAL_API_TOKEN")

    cases = read_cases(args.cases)
    if not cases:
        raise SystemExit("评测集为空")
    if any(
        any(
            c.get(k)
            for k in (
                "expect_no_answer",
                "expect_filtered",
                "expect_no_progress",
                "expect_no_mutation",
            )
        )
        for c in cases
    ):
        raise SystemExit("含行为断言的用例须交由包含节点证据的验收程序执行")
    if __package__:
        from .acceptance_budget import Blocked, admit_http
    else:
        from acceptance_budget import Blocked, admit_http
    try:
        run_id = admit_http(kind="e2e", base_url=args.base_url, token=args.token, requests=cases)
    except Blocked as exc:
        parser.error(str(exc))
    with httpx.Client(timeout=180, trust_env=False) as client:
        results = [
            run_case(
                client,
                base_url=args.base_url.rstrip("/"),
                token=args.token,
                case=case,
                user_marker=f"{run_id}-{index}",
            )
            for index, case in enumerate(cases)
        ]
    first_tokens = [
        float(item["first_token_ms"]) for item in results if item["first_token_ms"] is not None
    ]
    totals = [float(item["total_ms"]) for item in results if item["total_ms"] is not None]
    report = {
        "total": len(results),
        "passed": sum(bool(item["passed"]) for item in results),
        "pass_rate": sum(bool(item["passed"]) for item in results) / len(results),
        "latency": {
            "first_token_p50_ms": statistics.median(first_tokens) if first_tokens else None,
            "first_token_p95_ms": percentile(first_tokens, 0.95),
            "total_p50_ms": statistics.median(totals) if totals else None,
            "total_p95_ms": percentile(totals, 0.95),
        },
        "cases": [dict(case_number=i, **r) for i, r in enumerate(results, 1)],
    }
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["pass_rate"] == 1.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
