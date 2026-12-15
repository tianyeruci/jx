"""Budget the isolated YS acceptance transport, not application traffic.

One reservation per outbound operation. No inputs, credentials or outputs are
persisted. Prices are text only. Do not settle validation, embedding with opaque
internal retries, or ranking calls from estimates or a success status.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from datetime import date

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from scripts.acceptance_budget import Blocked, Campaign, RateCard, _today

_OUTPUTS = {"qwen3.7-plus": 131072, "qwen-plus": 32768}
_MODELS = {
    "llm": frozenset(_OUTPUTS),
    "text-embedding": {"multimodal-embedding-v1"},
    "rerank": {"qwen3-rerank"},
}
_PHASES = {
    "C": {"setup", "clean", "embed"},
    "D": {"generate", "embed", "rank"},
    "E": {"generate", "embed", "rank"},
    "G": {"generate", "embed", "rank", "clean"},
}


@dataclass(frozen=True)
class Ticket:
    op: str
    kind: str
    model: str
    inputs: int
    outputs: int
    thinking: bool
    attempts: int
    held: int


def size(value):
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    )


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise Blocked("仅核定了文本输入")
    return len(value.encode())


def _messages(items):
    if not isinstance(items, list) or not items:
        raise Blocked("缺少消息")
    for item in items:
        if not isinstance(item, dict):
            raise Blocked("消息结构异常")
        text = item.get("content")
        if isinstance(text, list) and text:
            for piece in text:
                if not isinstance(piece, dict) or piece.get("type") != "text":
                    raise Blocked("非文本模态")
                _text(piece.get("data", piece.get("text")))
        elif not isinstance(text, str):
            raise Blocked("非文本模态")
    return size(items) + 128 + 32 * len(items)


def quote(kind: str, body: dict, day: date) -> Ticket:
    """Use UTF-8 byte ceilings plus framing, with no cached-token discount."""
    if not isinstance(body, dict) or not isinstance(body.get("model"), str):
        raise Blocked("模型请求不完整")
    model = body["model"]
    typ = "llm" if kind == "clean" else body.get("model_type")
    if not isinstance(typ, str) or typ not in _MODELS or model not in _MODELS[typ]:
        raise Blocked("模型或类型不匹配")
    outputs = 0
    thinking = False
    attempts = 1
    if kind == "setup":
        # The frozen plugin uses one fixed short text probe per credential.
        inputs = 1024
        outputs = _OUTPUTS.get(model, 0)
        thinking = bool(outputs)
        if typ == "text-embedding":
            attempts = 3
    elif kind in ("generate", "clean") and typ == "llm":
        if kind == "clean" and model != "qwen-plus":
            raise Blocked("清洗模型不符")
        params = body if kind == "clean" else body.get("model_parameters", {})
        if (
            not isinstance(params, dict)
            or body.get("tools")
            or params.get("enable_thinking", False) is not False
            or params.get("enable_search", False) is not False
            or params.get("enable_code_interpreter", False) is not False
            or any(
                params.get(field)
                for field in (
                    "enable_search",
                    "search_options",
                    "tools",
                    "web_search",
                    "enable_thinking",
                    "thinking_budget",
                    "enable_code_interpreter",
                )
            )
        ):
            raise Blocked("附加工具或思考模式未核价")
        if (
            type(params.get("n", 1)) is not int
            or params.get("n", 1) != 1
            or params.get("max_completion_tokens") is not None
        ):
            raise Blocked("非单回复或输出参数冲突")
        if kind == "clean" and (
            params.get("enable_thinking") is not False
            or "max_tokens" not in params
            or params.get("stream", False) is not False
        ):
            raise Blocked("清洗未限定输出")
        outputs = params.get("max_tokens", _OUTPUTS[model])
        if type(outputs) is not int or not 0 < outputs <= _OUTPUTS[model]:
            raise Blocked("输出上界无效")
        inputs = _messages(body.get("messages" if kind == "clean" else "prompt_messages"))
        if kind == "generate":
            inputs += size(params) + size(body.get("stop"))
        thinking = model == "qwen-plus" and "enable_thinking" not in params
    elif kind == "embed" and typ == "text-embedding":
        texts = body.get("texts")
        if not isinstance(texts, list) or not texts:
            raise Blocked("缺少向量文本")
        # Signed provider 0.2.20 retries connection error/timeout twice.
        attempts = 3
        inputs = sum(_text(t) + 32 for t in texts)
    elif kind == "rank" and typ == "rerank":
        docs = body.get("docs")
        question = _text(body.get("query"))
        if not isinstance(docs, list) or not docs:
            raise Blocked("缺少排序文档")
        inputs = sum(_text(doc) + question + 64 for doc in docs)
    else:
        raise Blocked("费用用途不符")
    held = RateCard.quote(
        model,
        region="cn-beijing",
        input_limit=inputs,
        output_limit=outputs,
        attempts=attempts,
        thinking=thinking,
        day=day,
    )
    if kind == "embed":
        # Rounding to the next micro-yuan for each possible sub-request.
        held += (len(texts) - 1) * attempts
    return Ticket(secrets.token_hex(24), kind, model, inputs, outputs, thinking, attempts, held)


def usage_units(kind: str, usage: dict) -> tuple[int, int]:
    if kind not in ("clean", "generate") or not isinstance(usage, dict):
        raise Blocked("无逐次用量，保留费用")
    tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
    output = usage.get("completion_tokens", usage.get("output_tokens"))
    if type(tokens) is not int or tokens < 1 or type(output) is not int or output < 0:
        raise Blocked("用量字段不完整")
    for key, expected in (("input_tokens", tokens), ("output_tokens", output)):
        if key in usage and (type(usage[key]) is not int or usage[key] != expected):
            raise Blocked("用量别名不一致")
    total = usage.get("total_tokens", tokens + output)
    if type(total) is not int or total != tokens + output:
        raise Blocked("总用量不一致")
    return tokens, output


class Meter:
    def __init__(self, campaign: Campaign, day: date):
        self.campaign = campaign
        self.day = day

    def begin(self, kind: str, body: dict, *, phase: str, floor: int) -> Ticket:
        if kind not in _PHASES.get(phase, set()):
            raise Blocked("当前阶段禁用此类调用")
        ticket = quote(kind, body, self.day)
        self.campaign.reserve(phase, ticket.op, [ticket.held], floor=floor)
        return ticket

    def settle(self, ticket: Ticket, usage: dict) -> None:
        inputs, outputs = usage_units(ticket.kind, usage)
        if inputs > ticket.inputs or outputs > ticket.outputs:
            self.campaign.freeze()
            raise Blocked("计费用量超出核定分档")
        actual = RateCard.quote(
            ticket.model,
            region="cn-beijing",
            input_limit=inputs,
            output_limit=max(1, outputs),
            attempts=1,
            thinking=ticket.thinking,
            day=self.day,
        )
        self.campaign.settle(ticket.op, actual)


_CLEAN_PATH = "/compatible-mode/v1/chat/completions"
_OPS = {
    "model/validate_model_credentials": "setup",
    "llm/invoke": "generate",
    "text_embedding/invoke": "embed",
    "rerank/invoke": "rank",
}
_LOCAL = {"model/schema", "text_embedding/num_tokens", "llm/num_tokens"}


def classify(path, headers, body, alias, scope):
    if path == _CLEAN_PATH:
        if not secrets.compare_digest(headers.get("authorization", ""), "Bearer " + alias):
            raise Blocked("clean_auth")
        return "clean", body
    prefix = "/plugin/" + scope + "/"
    if not path.startswith(prefix) or ".." in path or not re.fullmatch(r"[/a-zA-Z0-9_.:@-]+", path):
        raise Blocked("tenant")
    suffix = path[len(prefix) :]
    if suffix.startswith("management/"):
        return "management", {}
    if not suffix.startswith("dispatch/"):
        raise Blocked("operation")
    operation = suffix[9:]
    if operation in _LOCAL:
        return "local", {}
    if operation not in _OPS:
        raise Blocked("unpriced")
    data = body.get("data") or {}
    if not isinstance(data, dict) or data.get("provider") not in (
        "tongyi",
        "langgenius/tongyi/tongyi",
    ):
        raise Blocked("provider")
    if headers.get("x-plugin-id") != "langgenius/tongyi":
        raise Blocked("plugin")
    creds = data.get("credentials") or {}
    if not isinstance(creds, dict) or not secrets.compare_digest(
        creds.get("dashscope_api_key", ""), alias
    ):
        raise Blocked("alias")
    if creds.get("use_international_endpoint", "false") not in (False, "false", None):
        raise Blocked("region")
    return _OPS[operation], data


def reported_usage(line):
    """Read only trusted accounting fields from the envelope, never the generated text."""
    try:
        obj = json.loads(line.removeprefix("data:").strip())
        if not isinstance(obj, dict):
            return None
        for path in (
            ("usage",),
            ("data", "usage"),
            ("data", "delta", "usage"),
            ("data", "data", "delta", "usage"),
        ):
            x = obj
            for name in path:
                if not isinstance(x, dict):
                    break
                x = x.get(name)
            else:
                if isinstance(x, dict):
                    return {
                        k: x[k]
                        for k in (
                            "prompt_tokens",
                            "input_tokens",
                            "completion_tokens",
                            "output_tokens",
                            "total_tokens",
                        )
                        if k in x
                    }
    except (ValueError, TypeError):
        pass
    return None


def _distinct(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("重复字段")
    return obj


def _failed_envelope(obj):
    code = obj.get("code", 0)
    return (
        obj.get("error") is not None
        or type(code) is not int
        or code != 0
        or obj.get("event") not in (None, "stream", "message")
        or obj.get("status") not in (None, "success", "ok", "completed", "in_progress")
        or obj.get("success", True) is not True
    )


class Accounting:
    """Trust only one final receipt on the authenticated provider protocol."""

    def __init__(self, meter, ticket):
        self.meter = meter
        self.ticket = ticket
        self.receipt = None
        self.valid = True
        self.frozen = False

    def _check_bound(self, value):
        if not isinstance(value, dict) or self.frozen:
            return
        for name, upper in (
            ("prompt_tokens", self.ticket.inputs),
            ("input_tokens", self.ticket.inputs),
            ("completion_tokens", self.ticket.outputs),
            ("output_tokens", self.ticket.outputs),
            ("total_tokens", self.ticket.inputs + self.ticket.outputs),
        ):
            v = value.get(name)
            if type(v) is int and v > upper:
                self.valid = False
                self.meter.campaign.freeze()
                self.frozen = True
                return

    def receive(self, raw):
        if not raw.strip():
            return
        try:
            line = raw.decode().strip()
            if self.ticket.kind == "generate":
                line = line.removeprefix("data:").strip()
            obj = json.loads(line, object_pairs_hook=_distinct)
            if not isinstance(obj, dict):
                raise ValueError
            data = obj.get("data")
            data = data if isinstance(data, dict) else {}
            delta = data.get("delta")
            delta = delta if isinstance(delta, dict) else {}
            nested = data.get("data")
            alt = nested.get("delta") if isinstance(nested, dict) else None
            alt = alt if isinstance(alt, dict) else {}
            supplied = [v["usage"] for v in (obj, data, delta, alt) if v.get("usage") is not None]
            for value in supplied:
                self._check_bound(value)
            if (
                self.receipt is not None
                or len(supplied) > 1
                or any(_failed_envelope(o) for o in (obj, data, delta, alt))
            ):
                raise ValueError
            if self.ticket.kind == "generate":
                if "code" not in obj or not delta:
                    raise ValueError
                reason = delta.get("finish_reason")
                if reason in (None, "null", "") and not supplied:
                    return
                usage = delta.get("usage")
            else:
                choices = obj.get("choices")
                if (
                    not isinstance(choices, list)
                    or len(choices) != 1
                    or not isinstance(choices[0], dict)
                    or _failed_envelope(choices[0])
                ):
                    raise ValueError
                reason = choices[0].get("finish_reason")
                usage = obj.get("usage")
            if reason not in ("stop", "length") or len(supplied) != 1:
                raise ValueError
            usage_units(self.ticket.kind, usage)
            self.receipt = usage
        except (ValueError, TypeError, Blocked, RecursionError):
            self.valid = False

    def finalize(self):
        if self.valid and self.receipt is not None:
            try:
                self.meter.settle(self.ticket, self.receipt)
                return "settled"
            except Blocked:
                pass
        return "retained"


def valid_permit(config, day, kind):
    if not isinstance(config, dict) or str(day) != config.get("day"):
        return False
    allowed = config.get("allowed")
    phase = config.get("phase")
    expires = config.get("expires")
    now = time.time()
    return (
        type(expires) is int
        and now < expires <= now + 14400
        and type(phase) is str
        and phase in _PHASES
        and type(allowed) is list
        and all(type(item) is str for item in allowed)
        and kind in allowed
        and len(set(allowed)) == len(allowed)
        and set(allowed).issubset(_PHASES[phase])
    )


async def _validation_result(reply, client):
    """Dify merges echoed credentials into its model configuration. Return only the verdict."""
    try:
        if reply.status_code != 200:
            return False
        data = bytearray()
        async for chunk in reply.aiter_bytes():
            if len(data) + len(chunk) > 65536:
                return False
            data.extend(chunk)
        lines = [line.strip() for line in data.decode().splitlines() if line.strip()]
        if len(lines) != 1:
            return False
        envelope = json.loads(lines[0].removeprefix("data:").strip(), object_pairs_hook=_distinct)
        body = envelope.get("data") if isinstance(envelope, dict) else None
        return (
            isinstance(body, dict)
            and "code" in envelope
            and not _failed_envelope(envelope)
            and not _failed_envelope(body)
            and body.get("result") is True
        )
    except (ValueError, TypeError, RecursionError, httpx.HTTPError):
        return False
    finally:
        await reply.aclose()
        await client.aclose()


def build_app(root, *, transport=None):
    """Internal-only sidecar for just the two isolated application clients."""
    alias, daemon, scope = (os.environ[k] for k in ("METER_ALIAS", "METER_DAEMON", "METER_SCOPE"))
    supplier = os.getenv("METER_SUPPLIER", "")
    if not (alias and daemon and scope) or supplier == alias:
        raise Blocked("配置不完整")
    campaign = Campaign(root / "total.db")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def audit(kind, state, *, amount=0, status=0, detail=""):
        row = dict(
            at=int(time.time()), kind=kind, state=state, micro=amount, status=status, detail=detail
        )
        with (root / "meter.jsonl").open("a", encoding="utf8") as f:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")

    @app.get("/ready")
    def ready():
        return {"ok": True, "remaining": campaign.remaining, "paid_configured": bool(supplier)}

    @app.api_route("/{route:path}", methods=["GET", "POST"])
    async def relay(request: Request, route: str):
        path = "/" + route
        kind = "unknown"
        ticket = None
        reason = "request"
        try:
            if path != _CLEAN_PATH and not secrets.compare_digest(
                request.headers.get("x-api-key", ""), daemon
            ):
                raise Blocked("daemon_auth")
            if int(request.headers.get("content-length", "0")) > 4_000_000:
                raise Blocked("size")
            raw = await request.body()
            if len(raw) > 4_000_000:
                raise Blocked("size")
            obj = json.loads(raw, object_pairs_hook=_distinct) if raw else {}
            if not isinstance(obj, dict):
                raise Blocked("invalid_body")
            kind, payload = classify(path, request.headers, obj, alias, scope)
            if (kind == "management") != (request.method == "GET"):
                raise Blocked("verb")
            headers = {
                k: request.headers[k]
                for k in ("content-type", "x-plugin-id", "x-trace-id", "accept")
                if k in request.headers
            }
            url = "http://plugin:5002" + path
            if kind != "clean":
                headers["X-Api-Key"] = daemon
            if kind not in ("management", "local"):
                if request.url.query:
                    raise Blocked("query")
                reason = "pricing"
                day = _today()
                estimate = quote(kind, payload, day)
                reason = "permit"
                config = json.loads(
                    (root / "permit.json").read_text(encoding="utf8"), object_pairs_hook=_distinct
                )
                if not supplier or not valid_permit(config, day, kind):
                    raise Blocked("disabled")
                meter = Meter(campaign, day)
                reason = "budget"
                ticket = meter.begin(kind, payload, phase=config["phase"], floor=config["floor"])
                assert ticket.held == estimate.held
                audit(kind, "held", amount=ticket.held)
                if kind == "clean":
                    url = "https://dashscope.aliyuncs.com" + _CLEAN_PATH
                    headers = {
                        "Authorization": "Bearer " + supplier,
                        "Content-Type": "application/json",
                    }
                else:
                    payload["credentials"]["dashscope_api_key"] = supplier
                    raw = json.dumps(
                        obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                    ).encode()
        except (Blocked, KeyError, TypeError, AttributeError, ValueError, OSError) as exc:
            labels = {
                "clean_auth",
                "tenant",
                "operation",
                "unpriced",
                "provider",
                "plugin",
                "alias",
                "region",
                "daemon_auth",
                "size",
                "invalid_body",
                "verb",
                "query",
                "disabled",
            }
            audit(
                kind,
                "blocked",
                status=403,
                detail=str(exc) if isinstance(exc, Blocked) and str(exc) in labels else reason,
            )
            return JSONResponse(
                {"code": "acceptance_denied", "message": "operation not admitted"}, 403
            )
        # No redirects, forwarded credentials, service discovery or transport retries.
        client = httpx.AsyncClient(
            transport=transport, trust_env=False, timeout=httpx.Timeout(185, connect=10)
        )
        accounting = Accounting(meter, ticket) if ticket and kind in ("clean", "generate") else None
        try:
            dest = httpx.URL(url)
            if kind == "management" and request.url.query:
                dest = dest.copy_with(query=request.scope["query_string"])
            msg = client.build_request(request.method, dest, headers=headers, content=raw)
            reply = await client.send(msg, stream=True)
        except BaseException as exc:
            await client.aclose()
            audit(kind, "unknown", detail="transport")
            if isinstance(exc, Exception):
                return JSONResponse(
                    {"code": "acceptance_transport", "message": "upstream unavailable"}, 502
                )
            raise

        if kind == "setup":
            ok = await _validation_result(reply, client)
            audit(
                kind,
                "retained",
                status=reply.status_code,
                detail="confirmed" if ok else "no_verdict",
            )
            if not ok:
                return JSONResponse(
                    {"code": "validation_failed", "message": "validation failed"}, 502
                )
            return Response(
                'data: {"code":0,"message":"","data":{"result":true}}\n\n',
                media_type="text/event-stream",
            )

        async def stream():
            pending = b""
            complete = False
            try:
                async for chunk in reply.aiter_bytes():
                    if accounting:
                        lines = (pending + chunk).split(b"\n")
                        pending = lines.pop()
                        if len(pending) > 4_000_000:
                            raise Blocked("response_size")
                        for line in lines:
                            accounting.receive(line)
                    yield chunk
                if pending and accounting:
                    accounting.receive(pending)
                complete = True
            finally:
                await reply.aclose()
                await client.aclose()
                if ticket:
                    state = (
                        accounting.finalize()
                        if accounting and complete and reply.status_code == 200
                        else "retained"
                    )
                    audit(kind, state, status=reply.status_code)

        return StreamingResponse(
            stream(),
            status_code=reply.status_code,
            headers={"Content-Type": reply.headers.get("content-type", "application/json")},
        )

    return app
