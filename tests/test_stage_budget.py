from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest

from scripts.acceptance_budget import Blocked, Campaign, RateCard

DAY = date(2026, 12, 14)


def quotation(model="qwen-plus", **extra):
    options = dict(
        region="cn-beijing",
        input_limit=10_000,
        output_limit=1_000,
        attempts=1,
        day=DAY,
        thinking=False,
    )
    options.update(extra)
    return RateCard.quote(model, **options)


def test_beijing_tiers_and_retries_are_conservative():
    assert quotation() == 10_000
    assert quotation(thinking=True) == 16_000
    assert quotation("qwen3.7-plus", attempts=3) == 84_000
    assert quotation("qwen3-rerank", output_limit=0) == 5_000
    assert quotation("multimodal-embedding-v1", output_limit=0, input_limit=1) == 1
    assert quotation(input_limit=1, output_limit=1, attempts=2) == 6


@pytest.mark.parametrize(
    "options",
    [
        {"day": DAY + timedelta(days=1)},
        {"day": DAY - timedelta(days=1)},
        {"region": "unknown"},
        {"model": "not-priced"},
        {"model": "qwen3-rerank"},
        {"input_limit": 128_001},
        {"input_limit": 0},
        {"output_limit": None},
        {"output_limit": 0},
        {"attempts": 0},
        {"attempts": True},
        {"thinking": None},
    ],
)
def test_unknown_or_unbounded_prices_stop(options):
    with pytest.raises(Blocked):
        quotation(**options)


def test_persist_total_across_phases_restarts_and_unknown_charges(tmp_path):
    path = tmp_path / "run.db"
    ledger = Campaign.create(path)
    with pytest.raises(Blocked):
        ledger.reserve("B", "offline", [1])
    assert ledger.remaining == 10_000_000
    ledger.reserve("C", "upload", [2_000_000, 1_000_000, 250_000])
    ledger.settle("upload", 3_000_000)
    ledger.reserve("D", "unknown", [3_000_000])
    ledger = Campaign(path)
    assert ledger.remaining == 4_000_000
    with pytest.raises(Blocked):
        ledger.reserve("G", "overspend", [4_000_001])
    with pytest.raises(Blocked):
        ledger.reserve("D", "unknown", [1])
    with pytest.raises(Blocked):
        ledger.settle("upload", 0)
    with pytest.raises(Blocked):
        Campaign.create(path)
    ledger.reserve("E", "style", [1_000_000])
    ledger.reserve("G", "regression", [3_000_000])
    assert ledger.remaining == 0


def test_atomic_reservations_never_oversubscribe(tmp_path):
    path = tmp_path / "run.db"
    ledger = Campaign.create(path)

    def hold(i):
        try:
            Campaign(path).reserve("C", str(i), [1_000_000])
            return True
        except Blocked:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(hold, range(18))) == 10
    assert ledger.remaining == 0


def test_overrun_or_missing_journal_fails_closed(tmp_path):
    path = tmp_path / "run.db"
    ledger = Campaign.create(path)
    for charges in [[], [0], [-1], [None], [1.5], [True], [1_000_000, 9_000_001]]:
        with pytest.raises(Blocked):
            ledger.reserve("C", "operation", charges)
    ledger.reserve("C", "operation", [80_000])
    with pytest.raises(Blocked):
        ledger.settle("operation", 81_000)
    with pytest.raises(Blocked):
        Campaign(path).reserve("E", "next", [1])
    with pytest.raises(Blocked):
        Campaign(tmp_path / "other.db")


def test_http_targets_and_actual_reservations(tmp_path, monkeypatch):
    import json

    from scripts import acceptance_budget as guard

    root = tmp_path / "ys-private"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    ledger = Campaign.create(root / "total.db")
    run = "a" * 32
    inputs = [{"id": "probe", "query": "private-text"}]
    base = "http://127.0.0.1:8000"
    env = {
        "YS_ACCEPTANCE_DIR": str(root),
        "APP_ENV": "test",
        "DIFY_BASE_URL": "http://dapi:5001/v1",
        "DATABASE_URL": "postgresql://ai-pg/stageb",
        "REDIS_URL": "redis://ai-redis/6",
        "INTERNAL_API_TOKEN": "a" * 48,
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(guard, "_today", lambda: DAY)
    monkeypatch.setattr(guard, "_schema_signature", lambda _: "0" * 64)

    def admit(**kw):
        args = dict(kind="e2e", base_url=base, token=env["INTERNAL_API_TOKEN"], requests=inputs)
        return guard.admit_http(**{**args, **kw})

    with pytest.raises(Blocked):
        admit()

    record = {
        "kind": "e2e",
        "phase": "D",
        "mode": "paid",
        "day": str(DAY),
        "run": run,
        "schema": "0" * 64,
        "request_digest": guard.fingerprint(inputs),
        "quotes": [
            dict(
                model="qwen-plus",
                region="cn-beijing",
                input_limit=10000,
                output_limit=1000,
                attempts=2,
                thinking=False,
            )
        ],
    }

    def issue(**kw):
        (root / "ticket.json").write_text(json.dumps({**record, **kw}))

    issue()
    for kw in [
        {"base_url": "https://external.invalid"},
        {"kind": "load"},
        {"requests": []},
        {"token": "wrong"},
    ]:
        with pytest.raises(Blocked):
            admit(**kw)
    for ticket in [
        dict(mode="simulated"),
        dict(day="2025-02-01"),
        dict(quotes=[]),
        dict(schema="2" * 64),
        dict(quotes=[dict(record["quotes"][0], attempts=2000)]),
    ]:
        issue(**ticket)
        with pytest.raises(Blocked):
            admit()
    issue(kind="load", phase="F")
    with pytest.raises(Blocked):
        admit(kind="load")
    assert ledger.remaining == 10_000_000
    issue()
    assert admit() == run
    assert ledger.remaining == 9_980_000
    with pytest.raises(Blocked):
        admit()
    assert "private" not in (root / f"{run}.json").read_text()

    monkeypatch.setenv("DIFY_BASE_URL", "http://simulator:5001/v1")
    issue(kind="load", run="b" * 32, phase="F", mode="simulated", quotes=[])
    assert admit(kind="load") == "b" * 32
    assert ledger.remaining == 9_980_000
