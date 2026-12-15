"""Offline controls. Catalog and node evidence must be supplied independently."""

import json
from dataclasses import replace

import pytest

from scripts.acceptance_rag import Expected, Trace, evaluate

DOC = "private-document-ref"
POS = Expected("positive", {DOC: "source-1"}, route="general", critical=True, citation=True)
NEG = Expected("negative", {}, route="general", critical=False, citation=False)
HIT = Trace(
    "positive",
    "general",
    [(DOC, "article")],
    {DOC},
    {DOC},
    {DOC},
    {DOC},
    completed=True,
    supported=True,
    abstained=False,
    privacy_ok=True,
)
EMPTY = Trace(
    "negative",
    "general",
    [],
    set(),
    set(),
    set(),
    set(),
    completed=True,
    supported=True,
    abstained=True,
    privacy_ok=True,
)


def test_retrieval_only_does_not_prove_full_execution_or_response():
    ok = evaluate("business", [POS, NEG], [HIT, EMPTY])
    assert ok["passed"] and ok["executed"] == 2 and ok["negative_passed"] == 1
    assert DOC not in json.dumps(ok)
    for rows in ([HIT], [HIT, HIT], [HIT, EMPTY, EMPTY], [HIT, replace(EMPTY, key="other")]):
        with pytest.raises(ValueError):
            evaluate("business", [POS, NEG], rows)
    for row in [
        replace(HIT, carried=set(), used=set(), cited=set()),
        replace(HIT, used=set(), cited=set()),
        replace(HIT, completed=False),
        replace(HIT, privacy_ok=False),
        replace(HIT, supported=None),
        replace(HIT, supported="true"),
        replace(HIT, route="case"),
        replace(HIT, cited=set()),
        replace(HIT, cited={"invented"}),
        replace(HIT, filtered=set()),
        replace(HIT, ranked=[]),
    ]:
        assert not evaluate("business", [POS, NEG], [row, EMPTY])["passed"]


def test_negative_requires_verified_behavior_not_an_empty_document_list():
    for row in [
        replace(EMPTY, abstained=False),
        replace(EMPTY, completed=False),
        replace(EMPTY, supported=False),
        replace(EMPTY, used={"x"}),
        replace(EMPTY, cited={"x"}),
        replace(EMPTY, privacy_ok=False),
    ]:
        assert not evaluate("business", [POS, NEG], [HIT, row])["passed"]


@pytest.mark.parametrize("name", ["writing", "moments"])
def test_tools_do_not_use_books_cases_or_untyped_records(name):
    for kind in ("book", "consulting_case", None, "event"):
        bad = replace(HIT, ranked=[(DOC, kind)])
        assert not evaluate(name, [POS, NEG], [bad, EMPTY])["passed"]
        filtered = replace(HIT, ranked=[("other", kind), *HIT.ranked])
        assert evaluate(name, [POS, NEG], [filtered, EMPTY])["passed"]
    fifth = replace(HIT, ranked=[(str(i), "article") for i in range(4)] + HIT.ranked)
    assert not evaluate(name, [POS, NEG], [fifth, EMPTY])["passed"]
    assert evaluate("business", [POS, NEG], [fifth, EMPTY])["passed"]


def test_consultation_must_be_explicit_and_coverage_is_per_source():
    c = replace(HIT, ranked=[(DOC, "consulting_case")])
    assert not evaluate("business", [POS, NEG], [c, EMPTY])["passed"]
    assert evaluate(
        "business", [replace(POS, route="case"), NEG], [replace(c, route="case"), EMPTY]
    )["passed"]
    cases = [replace(POS, key=str(i)) for i in range(10)]
    cases[0] = replace(cases[0], relevant={"different": "other-source"})
    rows = [replace(HIT, key=str(i)) for i in range(10)]
    result = evaluate("business", cases + [NEG], rows + [EMPTY])
    assert result["critical_hit"] == 0.9 and result["raw_recall"] == 0.9
    assert result["source_coverage"] == 0.5 and not result["passed"]


def test_frozen_suite_is_not_replaced_by_one_success():
    from scripts.acceptance_rag import evaluate_suite

    with pytest.raises(ValueError):
        evaluate_suite("business", [POS, NEG], [HIT, EMPTY])


def test_wrong_event_data_does_not_fabricate_credit():
    row = replace(
        HIT,
        ranked=[(DOC, "article"), ("other", "article")],
        filtered={"other"},
        carried={"other"},
        used={"other"},
        cited={"other"},
    )
    assert not evaluate("business", [POS, NEG], [row, EMPTY])["passed"]
    assert not evaluate("business", [POS, NEG], [replace(HIT, abstained=True), EMPTY])["passed"]


@pytest.mark.parametrize("app", ["business", "moments", "writing"])
def test_suite_requires_evidence_to_survive_into_answer_and_consistent_sources(app):
    from scripts.acceptance_rag import evaluate_suite

    positive, count = (36, 15) if app == "business" else (11, 11)
    cases, rows = [], []
    for i in range(positive):
        doc = f"doc{i % count}"
        cases.append(replace(POS, key=str(i), relevant={doc: f"file{i % count}"}, citation=False))
        rows.append(
            replace(
                HIT,
                key=str(i),
                ranked=[(doc, "article")],
                filtered={doc},
                carried={doc},
                used={doc},
                cited=set(),
            )
        )
    for i in range(4):
        cases.append(replace(NEG, key=f"neg{i}"))
        rows.append(replace(EMPTY, key=f"neg{i}"))
    assert evaluate_suite(app, cases, rows)["passed"]
    wrong = [
        replace(c, relevant={"same": next(iter(c.relevant.values()))}) if c.relevant else c
        for c in cases
    ]
    with pytest.raises(ValueError):
        evaluate_suite(app, wrong, rows)
    if app == "business":
        for i in range(count, positive):
            rows[i] = replace(rows[i], abstained=True, used=set())
        report = evaluate_suite(app, cases, rows)
        assert report["used_hits"] == 15 and report["raw_recall"] == 1
        assert report["used_recall"] == 15 / 36
        assert not report["passed"]


def _source_suite(app):
    strategies = (
        ["zsxq_post"] * 4
        + ["wechat_public_account_cognition"] * 2
        + ["xiaobot_post"] * 3
        + ["lead_magnet"] * 2
        + ["book"] * 2
        + ["personal_business_consultation"] * 2
    )
    files = {
        f"f{i}": (code, "excluded" if i in (0, 1, 4) else "succeeded")
        for i, code in enumerate(strategies)
    }
    docs = {f"d{i}": f"f{i}" for i in range(15) if i not in (0, 1, 4)}
    excluded = {"n0": "f0", "n1": "f1", "n2": "f4"}
    expected, observed = [], []
    pool = [i for i in range(15 if app == "business" else 11) if i not in (0, 1, 4)]
    for j in range(36 if app == "business" else 11):
        i = pool[j % len(pool)]
        doc = f"d{i}"
        kind = "consulting_case" if i >= 13 else "book" if i >= 11 else "article"
        route = "case" if kind == "consulting_case" else "general"
        expected.append(
            replace(
                POS, key=str(j), relevant={doc: f"f{i}"}, route=route, citation=app == "business"
            )
        )
        observed.append(
            replace(
                HIT,
                key=str(j),
                route=route,
                ranked=[(doc, kind)],
                filtered={doc},
                carried={doc},
                used={doc},
                cited={doc} if app == "business" else set(),
            )
        )
    for j in range(4):
        expected.append(replace(NEG, key=f"n{j}"))
        observed.append(replace(EMPTY, key=f"n{j}"))
    return expected, observed, files, docs, excluded


@pytest.mark.parametrize("app", ["business", "moments", "writing"])
def test_policy_sources_require_actual_negative_and_keep_legacy_comparison(app):
    from scripts.acceptance_rag import evaluate_source_suite, evaluate_suite

    e, o, f, d, n = _source_suite(app)
    with pytest.raises(ValueError):
        evaluate_suite(app, e, o)
    r = evaluate_source_suite(app, e, o, f, d, n)
    assert r["passed"] and not r["legacy_passed"]
    assert r["original_files"] == (15 if app == "business" else 11)
    assert r["excluded_passed"] == r["excluded_sources"] == 3
    assert r["legacy_positive_shortage"] == 3
    assert r["verified_files"] == r["original_files"]
    assert not any(key in json.dumps(r) for key in ['"f0"', '"d2"'])
    o[-4] = replace(o[-4], abstained=False)
    r = evaluate_source_suite(app, e, o, f, d, n)
    assert (
        not r["passed"]
        and r["excluded_passed"] == 2
        and r["verified_files"] == r["original_files"] - 1
    )


@pytest.mark.parametrize(
    "failure",
    [
        "failed",
        "mixed",
        "review_required",
        "unmapped",
        "duplicated",
        "substitute",
        "type",
        "lost_file",
        "document",
        "route",
        "citation",
        "excluded_linked",
        "positive_exclusion",
        "alien",
        "renamed",
        "count",
    ],
)
def test_policy_coverage_is_not_satisfied_by_wrong_evidence(failure):
    from scripts.acceptance_rag import evaluate_source_suite

    e, o, f, d, n = _source_suite("business")
    if failure in ("failed", "mixed", "review_required"):
        f["f0"] = ("zsxq_post", failure)
    if failure == "unmapped":
        n.pop("n1")
    if failure == "duplicated":
        n["n1"] = "f0"
    if failure == "substitute":
        n["n0"] = "f2"
    if failure == "type":
        f["f13"] = ("book", "succeeded")
    if failure == "lost_file":
        f.pop("f3")
    if failure == "document":
        d["d2"] = "f3"
    if failure == "route":
        e = [replace(i, route="general") for i in e]
    if failure == "citation":
        e = [replace(i, citation=False) for i in e]
    if failure == "excluded_linked":
        d["ex"] = "f0"
    if failure == "positive_exclusion":
        n["0"] = n.pop("n2")
    if failure == "alien":
        o[0] = replace(o[0], ranked=[("rogue", "article")])
    if failure == "renamed":
        o[0] = replace(o[0], ranked=[("d2", "book")])
    if failure == "count":
        e.pop()
        o.pop()
    with pytest.raises(ValueError):
        evaluate_source_suite("business", e, o, f, d, n)


def test_business_rank_uses_plan_position_not_completion_time():
    from scripts.acceptance_rag import business_retrieval_order

    first = ("run", 0, "same", ["a", "b", "a"])
    second = ("run", 1, "same", ["b", "c", "d", "e", "f", "g"])
    queries = ["same", "same"]
    for rows in ([first, second], [second, first]):
        assert business_retrieval_order("run", queries, rows) == ["a", "b", "c", "d", "e", "f", "g"]


def test_business_rank_does_not_promote_a_target_outside_five():
    from scripts.acceptance_rag import business_retrieval_order

    rows = [("run", 1, "other", [DOC]), ("run", 0, "main", list("abcde"))]
    ids = business_retrieval_order("run", ["main", "other"], rows)
    assert ids[5] == DOC
    miss = replace(
        HIT,
        ranked=[(d, "article") for d in ids],
        filtered=set(),
        carried=set(),
        used=set(),
        cited=set(),
    )
    assert evaluate("business", [POS], [miss])["critical_hit"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [("run", 0, "one", ["a"]), ("run", 0, "one", ["b"])],
        [("run", 1, "one", ["a"])],
        [("run", -1, "one", ["a"])],
        [("run", False, "one", ["a"])],
        [("other", 0, "one", ["a"])],
        [("run", 0, "changed", ["a"])],
        [("run", 0, "one", [""])],
        [("run", 0, "one", "doc")],
    ],
)
def test_business_rank_rejects_unprovable_order(bad):
    from scripts.acceptance_rag import business_retrieval_order

    with pytest.raises(ValueError):
        business_retrieval_order("run", ["one"], bad)
    assert business_retrieval_order("run", ["one"], [("run", 0, "one", [])]) == []
