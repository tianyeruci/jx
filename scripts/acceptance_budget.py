"""YS acceptance campaign only. One durable journal for cleaning, Dify and retests.

Amounts are integer micro-yuan. Quotes require verified upper bounds including all
branches, embedding, reranking and retries. An unconfirmed result stays reserved.
This journal does not authorize network access and does not replace provider billing.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx


class Blocked(RuntimeError):
    """Do not dispatch or automatically retry a paid operation."""


class RateCard:
    # Beijing text pricing per million tokens, in tenths of yuan.
    verified = date(2026, 12, 14)
    rates = {
        "qwen3.7-plus": (256_000, 20, 80),
        "qwen-plus": (128_000, 8, 20),
        "multimodal-embedding-v1": (None, 7, 0),
        "qwen3-rerank": (None, 5, 0),
    }

    @classmethod
    def quote(
        cls,
        model: str,
        *,
        region: str,
        input_limit: int,
        output_limit: int,
        attempts: int,
        thinking: bool,
        day: date,
    ) -> int:
        if region != "cn-beijing" or day != cls.verified or model not in cls.rates:
            raise Blocked("未核实当天该地域和模型的价格")
        if any(type(i) is not int for i in (attempts, input_limit, output_limit)):
            raise Blocked("调用上界不完整")
        limit, input_rate, output_rate = cls.rates[model]
        if attempts < 1 or input_limit < 1 or (limit and input_limit > limit):
            raise Blocked("调用次数或输入分档未核实")
        if type(thinking) is not bool or (thinking and not output_rate):
            raise Blocked("计费模式未核实")
        if (output_rate and output_limit <= 0) or (not output_rate and output_limit != 0):
            raise Blocked("输出上界未核实")
        if thinking and model == "qwen-plus":
            output_rate = 80
        return attempts * ((input_rate * input_limit + output_rate * output_limit + 9) // 10)


class Campaign:
    CAP = 10_000_000

    @classmethod
    def create(cls, path: Path) -> Campaign:
        try:
            path.touch(mode=0o600, exist_ok=False)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("""CREATE TABLE charges (
                    op TEXT PRIMARY KEY, phase TEXT NOT NULL,
                    held INTEGER NOT NULL CHECK (held > 0),
                    actual INTEGER CHECK (actual >= 0)
                )""")
                db.execute("PRAGMA user_version=1")
        except (OSError, sqlite3.Error) as exc:
            raise Blocked("账本已存在或不可创建，禁止重置") from exc
        return cls(path)

    def __init__(self, path: Path):
        self.uri = path.resolve().as_uri() + "?mode=rw"
        with self._transaction() as db:
            if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise Blocked("账本校验失败")
            self._remaining(db)

    @contextmanager
    def _transaction(self):
        try:
            with closing(sqlite3.connect(self.uri, uri=True, timeout=10)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone() != (1,):
                    raise Blocked("账本版本不匹配")
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='frozen'").fetchone():
                    raise Blocked("用量超出分档，暂停本轮计费")
                yield db
        except sqlite3.Error as exc:
            raise Blocked("账本不可用或操作重复") from exc

    @classmethod
    def _remaining(cls, db: sqlite3.Connection) -> int:
        used, over = db.execute(
            "SELECT COALESCE(SUM(COALESCE(actual, held)),0), MAX(actual > held) FROM charges"
        ).fetchone()
        if over or type(used) is not int or not 0 <= used <= cls.CAP:
            raise Blocked("实扣超过预留或账目异常，停止后续调用")
        return cls.CAP - used

    @property
    def remaining(self) -> int:
        with self._transaction() as db:
            return self._remaining(db)

    def freeze(self) -> None:
        """Keep the hold and block future reservations without inventing a charge."""
        with self._transaction() as db:
            db.execute("CREATE TABLE frozen (reason TEXT NOT NULL)")
            db.execute("INSERT INTO frozen VALUES ('usage_out_of_bounds')")

    @staticmethod
    def _key(op: str) -> str:
        if not isinstance(op, str) or not op.strip():
            raise Blocked("缺少稳定操作标识")
        return hashlib.sha256(op.encode()).hexdigest()

    def reserve(self, phase: str, op: str, estimates: list[int], *, floor: int = 0) -> None:
        if phase not in {"C", "D", "E", "F", "G"}:
            raise Blocked("阶段不允许付费")
        if type(floor) is not int or not 0 <= floor <= self.CAP:
            raise Blocked("后续阶段保留金额无效")
        if not estimates or any(type(v) is not int or v < 1 for v in estimates):
            raise Blocked("未知费用不可按零计")
        with self._transaction() as db:
            total = sum(estimates)
            if total + floor > self._remaining(db):
                raise Blocked("预留将超过本轮累计 10 元或占用后续阶段额度")
            db.execute("INSERT INTO charges VALUES (?, ?, ?, NULL)", (self._key(op), phase, total))

    def settle(self, op: str, actual: int) -> None:
        if type(actual) is not int or not 0 <= actual < 2**63:
            raise Blocked("实扣不明，保留原预留")
        k = self._key(op)
        with self._transaction() as db:
            row = db.execute(
                "SELECT held FROM charges WHERE op=? AND actual IS NULL", (k,)
            ).fetchone()
            if not row:
                raise Blocked("不存在未结算的预留")
            db.execute("UPDATE charges SET actual=? WHERE op=?", (actual, k))
        if actual > row[0]:
            # Commit this fact before failing so all later processes see the overrun.
            raise Blocked("已记录超预留，禁止继续调用")


def _today():
    return datetime.now(timezone(timedelta(hours=8))).date()


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _schema_signature(base):
    with httpx.Client(timeout=10, trust_env=False) as client:
        response = client.get(base + "/openapi.json")
        response.raise_for_status()
        return hashlib.sha256(
            json.dumps(
                response.json(), sort_keys=True, ensure_ascii=False, separators=(",", ":")
            ).encode()
        ).hexdigest()


def admit_http(*, kind: str, base_url: str, token: str, requests: list[dict]) -> str:
    """Private, single-use dispatch record issued by the isolated YS runner.

    Only a loopback API in the test container is allowed. The phase runner
    supplies an aggregate worst-case quote for the entire frozen input list.
    No routine human approval, automatic settlement or unknown-price fallback.
    """
    try:
        root = Path(os.environ["YS_ACCEPTANCE_DIR"])
        if (
            not root.is_absolute()
            or root.is_symlink()
            or (
                os.name == "posix"
                and (root.stat().st_mode & 0o077 or root.stat().st_uid != os.getuid())
            )
        ):
            raise Blocked("验收目录未隔离")
        ticket = json.loads((root / "ticket.json").read_text(encoding="utf-8"))
        run = ticket["run"]
        today = _today()
        if (
            not re.fullmatch(r"[0-9a-f]{32}", run)
            or ticket["kind"] != kind
            or kind not in ("load", "e2e")
            or ticket["day"] != str(today)
            or base_url != "http://127.0.0.1:8000"
            or not token
            or not hmac.compare_digest(token, os.environ["INTERNAL_API_TOKEN"])
            or os.environ["APP_ENV"] != "test"
            or urlsplit(os.environ["DATABASE_URL"]).hostname != "ai-pg"
            or urlsplit(os.environ["REDIS_URL"]).hostname != "ai-redis"
            or not requests
            or fingerprint(requests) != ticket["request_digest"]
        ):
            raise Blocked("目标、日期、运行标识或用例摘要不符")
        simulated = ticket["mode"] == "simulated"
        endpoint = os.environ["DIFY_BASE_URL"].rstrip("/")
        if simulated:
            if ticket["phase"] != "F" or endpoint != "http://simulator:5001/v1" or ticket["quotes"]:
                raise Blocked("模拟流量仅限隔离慢响应服务")
        elif (
            kind == "load"
            or ticket["mode"] != "paid"
            or ticket["phase"] not in ("D", "E", "G")
            or endpoint != "http://dapi:5001/v1"
        ):
            raise Blocked("拒绝对真实 Dify 压测或跨阶段运行")
        if ticket["schema"] != _schema_signature(base_url):
            raise Blocked("运行时接口与冻结的 OpenAPI 不一致")
        if not simulated:
            quotes = [RateCard.quote(**q, day=today) for q in ticket["quotes"]]
            Campaign(root / "total.db").reserve(ticket["phase"], run, quotes)
        # Save only a run marker and count. User names can be reconstructed
        # inside YS, including requests that never produce a first event.
        with (root / f"{run}.json").open("x", encoding="utf8") as f:
            json.dump(dict(kind=kind, count=len(requests), mode=ticket["mode"]), f)
        return run
    except (KeyError, OSError, AttributeError, TypeError, ValueError, httpx.HTTPError) as exc:
        raise Blocked("缺少可核验的隔离运行记录或重复运行") from exc
