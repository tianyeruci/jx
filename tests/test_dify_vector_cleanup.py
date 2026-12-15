"""Regression tests for logical chunk IDs in the Dify 1.13.3 Weaviate adapter."""

from types import SimpleNamespace

import pytest

from scripts.prepare_dify_weaviate import delete_nodes, prepare_adapter


class Filter:
    def __init__(self, check):
        self.check = check

    def __and__(self, other):
        return Filter(lambda row: self.check(row) and other.check(row))

    @staticmethod
    def by_id():
        return SimpleNamespace(equal=lambda key: Filter(lambda row: row.uuid == key))

    @staticmethod
    def by_property(name):
        assert name == "doc_id"
        return SimpleNamespace(
            equal=lambda value: Filter(lambda row: row.properties[name] == value)
        )

    @staticmethod
    def any_of(conditions):
        assert conditions
        return Filter(lambda row: any(condition.check(row) for condition in conditions))


class Collection:
    def __init__(self, pairs, *, mode="normal"):
        self.rows = [SimpleNamespace(uuid=obj, properties={"doc_id": node}) for obj, node in pairs]
        self.query = self.data = self
        self.mode = mode
        self.writes = 0
        self.reads = 0

    def fetch_objects(self, *, filters, return_properties, limit):
        assert return_properties == ["doc_id"]
        self.reads += 1
        found = [r for r in self.rows if self.mode == "partial_match" or filters.check(r)]
        return SimpleNamespace(objects=found[:limit])

    def delete_many(self, *, where):
        self.writes += 1
        if self.mode == "replace":
            self.rows[0].properties["doc_id"] = "replacement"
        hits = [row for row in self.rows if where.check(row)]
        if self.mode not in {"error", "phantom"}:
            self.rows = [row for row in self.rows if row not in hits]
        failed = int(self.mode == "error")
        return SimpleNamespace(matches=len(hits), successful=len(hits) - failed, failed=failed)


def test_backend_keys_are_not_chunk_identifiers():
    c = Collection([("content-a", "node-a"), ("node-a", "keep"), ("content-b", "node-b")])
    delete_nodes(c, ["node-a", "node-a", "absent"], Filter)
    assert [r.properties["doc_id"] for r in c.rows] == ["keep", "node-b"]
    delete_nodes(c, ["node-a", "absent"], Filter)
    assert c.writes == 1


def test_no_deletion_for_empty_input_or_physical_id_only():
    c = Collection([("content", "owner")])
    delete_nodes(c, [], Filter)
    delete_nodes(c, ["content"], Filter)
    assert c.writes == 0 and len(c.rows) == 1


def test_large_batch_has_bounded_queries():
    c = Collection([(f"object-{i}", f"node-{i}") for i in range(182)])
    delete_nodes(c, [f"node-{i}" for i in range(181)], Filter)
    assert [r.uuid for r in c.rows] == ["object-181"]
    assert 1 < c.writes <= 12
    assert c.reads == 2 * c.writes


@pytest.mark.parametrize("bad", ["", " ", None, False, 1])
def test_invalid_identifier_rejected_before_deletion(bad):
    c = Collection([("object", "key")])
    with pytest.raises(ValueError):
        delete_nodes(c, ["key", bad], Filter)
    assert c.writes == 0


@pytest.mark.parametrize("mode", ["error", "phantom", "replace"])
def test_failure_or_change_of_ownership_is_not_success(mode):
    c = Collection([("same-content", "node")], mode=mode)
    with pytest.raises(RuntimeError):
        delete_nodes(c, ["node"], Filter)
    assert len(c.rows) == 1


@pytest.mark.parametrize("mode,other", [("normal", "node"), ("partial_match", "node-suffix")])
def test_ambiguous_metadata_aborts_before_write(mode, other):
    c = Collection([("first", "node"), ("other", other)], mode=mode)
    with pytest.raises(RuntimeError):
        delete_nodes(c, ["node"], Filter)
    assert c.writes == 0


def test_build_refuses_unverified_adapter():
    with pytest.raises(ValueError, match="digest"):
        prepare_adapter(b"class WeaviateVector: pass")


def test_late_ambiguity_does_not_remove_an_earlier_batch():
    pairs = [(f"obj-{i}", f"node-{i}") for i in range(33)]
    c = Collection([*pairs, ("duplicate", "node-32")])
    with pytest.raises(RuntimeError, match="Ambiguous"):
        delete_nodes(c, [key for _, key in pairs], Filter)
    assert len(c.rows) == 34 and c.writes == 0


@pytest.mark.parametrize("bad", ["xy", iter(["x"]), {"x": True}])
def test_non_list_input_never_turns_into_individual_node_ids(bad):
    c = Collection([("one", "x"), ("two", "y")])
    with pytest.raises(ValueError):
        delete_nodes(c, bad, Filter)
    assert c.writes == 0


def test_replay_finishes_after_an_interrupted_second_batch():
    class Interrupted(Collection):
        def delete_many(self, *, where):
            if self.mode == "interrupt" and self.writes == 1:
                raise TimeoutError
            return super().delete_many(where=where)

    keys = [f"item-{i}" for i in range(34)]
    c = Interrupted([(f"x{i}", key) for i, key in enumerate(keys)], mode="interrupt")
    with pytest.raises(TimeoutError):
        delete_nodes(c, keys[:-1], Filter)
    assert [row.properties["doc_id"] for row in c.rows] == keys[32:]
    c.mode = "normal"
    delete_nodes(c, keys[:-1], Filter)
    delete_nodes(c, keys[:-1], Filter)
    assert len(c.rows) == 1 and c.rows[0].properties["doc_id"] == keys[-1]
    assert c.writes == 2


def test_two_logical_keys_cannot_authorize_the_same_physical_id():
    c = Collection([("one", "node"), ("one", "other")])
    with pytest.raises(RuntimeError, match="Ambiguous"):
        delete_nodes(c, ["node", "other"], Filter)
    assert c.writes == 0


def test_same_text_different_nodes_do_not_replace_each_other():
    from scripts.prepare_dify_weaviate import object_key

    def key(node, text):
        return object_key(SimpleNamespace(metadata={"doc_id": node}, page_content=text))

    assert key("a", "same") != key("b", "same")
    assert key("a", "same") == key("a", "edit")
    assert key("", "legacy") == "legacy"
    assert object_key(SimpleNamespace(metadata=None, page_content="legacy")) == "legacy"


@pytest.mark.parametrize(
    ("query", "scope", "called"),
    [
        ("顾客为什么会复购", ["a", "b"], True),
        ("顾客为什么会复购", [], False),
        ("如何*", ["a"], False),
        ("会员", ["a"], False),
        ("如何联系13900000000", ["a"], False),
    ],
)
def test_literal_candidates_are_scoped_and_bounded(query, scope, called):
    from scripts.prepare_dify_weaviate import literal_candidates

    def row(doc, node, content):
        return SimpleNamespace(properties={"document_id": doc, "doc_id": node, "text": content})

    selected = row("b", "n2", "正文顾客为什么会复购")
    initial = [row("a", "n1", "其他内容"), row("a", "n3", "片段")]
    calls = []

    def scan(pattern, limit):
        calls.append((pattern, limit))
        return [row("x", "outside", query), selected, selected, row("a", "n4", "其他内容")]

    result = literal_candidates(initial, query, scope, 2, scan)
    if called:
        assert result == [selected, initial[0]]
        assert calls == [("*顾客为什么会复购*", 2)]
        assert literal_candidates(result, query, scope, 2, scan) == result
        assert len(calls) == 1
    else:
        assert result == initial and not calls


@pytest.mark.parametrize(
    ("query", "scope", "limit"),
    [
        ("顾客为什么会复购", "a", 2),
        ("顾客为什么会复购", [None], 2),
        ("顾客为什么会复购", [" "], 2),
        ("顾客为什么会复购", [["a"]], 2),
        ("顾客为什么会复购", ["a"], True),
        ("顾客为什么会复购", ["a"], 2.5),
        ("顾客为什么会复购", ["a"], None),
        (None, ["a"], 2),
    ],
)
def test_literal_malformed_inputs_keep_bm25(query, scope, limit):
    from scripts.prepare_dify_weaviate import literal_candidates

    rows = [SimpleNamespace(properties={"text": "其他内容"})]
    assert literal_candidates(rows, query, scope, limit, lambda *_: pytest.fail()) is rows


@pytest.mark.parametrize("partial", [False, True])
def test_literal_scan_failure_keeps_all_bm25_rows(partial):
    from scripts.prepare_dify_weaviate import literal_candidates

    rows = [SimpleNamespace(properties={"doc_id": "n1", "text": "其他内容"})]

    def scan(pattern, limit):
        if partial:
            yield SimpleNamespace(
                properties={"doc_id": "n2", "document_id": "a", "text": "顾客为什么会复购"}
            )
        raise TimeoutError()

    assert literal_candidates(rows, "顾客为什么会复购", ["a"], 1, scan) is rows


@pytest.mark.parametrize(("node", "bad_text"), [("   ", False), (1, False), ("n2", True)])
def test_literal_scan_malformed_rows_are_ignored(node, bad_text):
    from scripts.prepare_dify_weaviate import literal_candidates

    query = "如何提升复购率"
    row = SimpleNamespace(
        properties={"doc_id": node, "document_id": "a", "text": [query] if bad_text else query}
    )
    rows = [SimpleNamespace(properties={"doc_id": "n1", "text": "其他内容"})]
    assert literal_candidates(rows, query, ["a"], 2, lambda *_: [row]) is rows


def test_lookup_only_preserves_all_other_worker_methods(monkeypatch):
    import hashlib

    from scripts import prepare_dify_weaviate as adapter

    source = b"""class WeaviateVector:
    def delete_by_ids(self, ids):
        return ids

    def _get_uuids(self, documents):
        return documents

    def search_by_full_text(self, query, **kwargs):
        res = self.lookup(query)
        for obj in res.objects:
            yield obj

    def other(self):
        return 1
"""
    with pytest.raises(ValueError, match="digest"):
        adapter.prepare_adapter(source, lookup_only=True)
    monkeypatch.setattr(adapter, "UPSTREAM_SHA256", hashlib.sha256(source).hexdigest())
    result = adapter.prepare_adapter(source, lookup_only=True)
    assert result.startswith(source.split(b"        for obj")[0])
    assert result.endswith(source.split(b"res.objects:")[1])
    assert b"def literal_candidates(" in result
    assert b"def delete_nodes(" not in result and b"def object_key(" not in result
