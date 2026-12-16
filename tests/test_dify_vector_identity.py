"""Synthetic tests for reconciling one missing Weaviate child identity."""

from copy import deepcopy
from uuid import NAMESPACE_URL, uuid5

import pytest

from scripts.dify_vector_identity import plan_repair


def sample():
    expected = [
        ("one", "a", "same", "案例"),
        ("two", "b", "same", "案例"),
        ("two", "c", "different", "上下文"),
    ]
    saved = []
    for d, k, h, body in expected[::2]:
        saved.append(
            dict(
                uuid=str(uuid5(NAMESPACE_URL, body)),
                dataset_id="library",
                document_id=d,
                doc_id=k,
                doc_hash=h,
                text=body,
                source="origin-" + d,
                vector=[0.25, 0.5] if d == "one" else [0.4, 0.5],
            )
        )
    return expected, saved


def test_missing_twin_inherits_vector_but_not_other_source():
    rows, existing = sample()
    before = deepcopy(existing)
    fill = plan_repair("library", rows, existing, 2)
    assert fill["document_id"] == "two" and fill["doc_id"] == "b"
    assert fill["source"] == "origin-two"
    assert fill["uuid"] == str(uuid5(NAMESPACE_URL, "dify-node:b"))
    assert fill["vector"] == existing[0]["vector"]
    assert existing == before
    assert plan_repair("library", rows, [*existing, fill], 2) is None


@pytest.mark.parametrize(
    "key,value",
    [
        ("dataset_id", "other"),
        ("doc_id", "c"),
        ("doc_hash", "different"),
        ("document_id", "two"),
        ("text", "偏差"),
        ("source", ""),
        ("vector", []),
        ("vector", [0.0, 0.0]),
        ("vector", [0.2, float("nan")]),
        ("vector", [1.0]),
        ("uuid", ""),
        ("uuid", str(uuid5(NAMESPACE_URL, "dify-node:b"))),
    ],
)
def test_stale_or_wrong_collection_rejected(key, value):
    rows, existing = sample()
    existing[0][key] = value
    with pytest.raises(ValueError):
        plan_repair("library", rows, existing, 2)


def test_missing_source_cannot_be_guessed():
    rows, stored = sample()
    with pytest.raises(ValueError):
        plan_repair("library", rows[:2], stored[:1], 2)


@pytest.mark.parametrize(
    "bad",
    [
        ("one", "b", "same", "案例"),
        ("two", "b", "same", "不相同"),
        ("two", "b", "absent", "案例"),
        ("two", "c", "same", "案例"),
    ],
)
def test_no_exact_independent_twin(bad):
    rows, stored = sample()
    rows[1] = bad
    with pytest.raises(ValueError):
        plan_repair("library", rows, stored, 2)


def test_multiple_holes_and_orphans_block_writes():
    rows, stored = sample()
    with pytest.raises(ValueError):
        plan_repair("library", rows, stored[:1], 2)
    with pytest.raises(ValueError):
        plan_repair("library", rows, stored + [dict(stored[1], doc_id="alien")], 2)
