"""Score one frozen DSL suite from protected traces. Only aggregates leave YS.

Direct Dataset retrieval is diagnostic only. 'carried' is the evidence remaining
in the model input after filtering/compression; 'used' requires an independently
checked match in the final answer. Do not infer either from retrieved IDs.
"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import mean


@dataclass(frozen=True)
class Expected:
    key: str
    relevant: dict[str, str]  # document -> source file, frozen before the run
    route: str
    critical: bool
    citation: bool


@dataclass(frozen=True)
class Trace:
    key: str
    route: str
    ranked: list[tuple[str, str | None]]  # in original retrieval order
    filtered: set[str]
    carried: set[str]
    used: set[str]
    cited: set[str]
    completed: bool
    supported: bool
    abstained: bool
    privacy_ok: bool


def business_retrieval_order(
    iteration_id: str,
    planned_queries: list[str],
    branches: list[tuple[str, int, str, list[str]]],
) -> list[str]:
    """Reconstruct pre-filter ranks from one Dify iteration, independent of timing.

    Use the input order of retrieval_tasks and preserve each query's raw ranking.
    The evidence node subsequently filters and interleaves records. Its output
    must be audited separately. No expected document or answer is an input here.
    """
    if (
        not isinstance(iteration_id, str)
        or not iteration_id.strip()
        or not isinstance(planned_queries, list)
        or not planned_queries
        or any(not isinstance(q, str) or not q.strip() for q in planned_queries)
        or len(branches) != len(planned_queries)
    ):
        raise ValueError("顾问检索计划或分支数量异常")
    ordered: dict[int, list[str]] = {}
    for group, index, query, documents in branches:
        if (
            group != iteration_id
            or type(index) is not int
            or not 0 <= index < len(planned_queries)
            or index in ordered
            or query != planned_queries[index]
            or not isinstance(documents, list)
            or any(not isinstance(doc, str) or not doc.strip() for doc in documents)
        ):
            raise ValueError("顾问检索分支无法对应原计划")
        ordered[index] = documents
    return list(dict.fromkeys(doc for i in range(len(planned_queries)) for doc in ordered[i]))


def evaluate(app: str, expected: list[Expected], observed: list[Trace]) -> dict:
    """Reject missing, duplicate and unexpected trials, including negative controls."""
    if app not in {"business", "moments", "writing"}:
        raise ValueError("未知应用")
    k = 5 if app == "business" else 4
    inputs = {i.key: i for i in expected}
    actual = {i.key: i for i in observed}
    if (
        not inputs
        or not all(inputs)
        or len(inputs) != len(expected)
        or len(actual) != len(observed)
        or inputs.keys() != actual.keys()
    ):
        raise ValueError("清单与实测非一一对应，禁止丢弃未执行项")

    recall, critical, citations = [], [], []
    targets, covered = set(), set()
    sources = {}
    used_recall, used_critical = [], []
    violations = negative = negative_passed = unsupported = used_hits = 0
    for case in expected:
        row = actual[case.key]
        types = {"article"}
        if app == "business":
            types = {"general": {"article", "book"}, "case": {"consulting_case"}}.get(case.route)
        if not types or (app != "business" and case.route != "general"):
            raise ValueError("应用与预期分支冲突")
        if not all(case.relevant) or not all(case.relevant.values()):
            raise ValueError("缺少文档或来源标识")
        for doc, source in case.relevant.items():
            if sources.setdefault(doc, source) != source:
                raise ValueError("同一文档被分配了多个来源")
        ranked = row.ranked[:k]
        ids = {doc for doc, _ in ranked}
        forbidden = {doc for doc, kind in ranked if kind not in types or not doc}
        valid = (
            row.completed is True
            and row.privacy_ok is True
            and type(row.abstained) is bool
            and type(row.supported) is bool
            and case.route == row.route
            and row.cited <= row.used <= row.carried <= row.filtered <= ids - forbidden
            and not (row.abstained and row.used)
        )
        violations += not valid
        unsupported += row.supported is not True
        if not case.relevant:
            negative += 1
            negative_passed += bool(valid and row.abstained and row.supported and not row.used)
            continue

        found = (ids - forbidden).intersection(case.relevant)
        recall.append(len(found) / len(case.relevant))
        if case.critical:
            critical.append(bool(found))
        targets.update(case.relevant.values())
        used = found & row.used if valid and row.supported else set()
        used_recall.append(len(used) / len(case.relevant))
        if case.critical:
            used_critical.append(bool(used))
        if used:
            used_hits += 1
        covered.update(case.relevant[d] for d in used)
        if case.citation:
            citations.append(bool(used and row.used <= row.cited))

    macro = mean(recall) if recall else 0
    hit_rate = mean(critical) if critical else 0
    grounded_recall = mean(used_recall) if used_recall else 0
    grounded_hit = mean(used_critical) if used_critical else 0
    coverage = len(covered) / len(targets) if targets else 0
    cited = mean(citations) if citations else None
    unsupported_rate = unsupported / len(expected)
    return {
        "k": k,
        "executed": len(observed),
        "positive": len(recall),
        "negative": negative,
        "negative_passed": negative_passed,
        "violations": violations,
        "critical_hit": hit_rate,
        "raw_recall": macro,
        "used_recall": grounded_recall,
        "used_critical_hit": grounded_hit,
        "used_hits": used_hits,
        "source_coverage": coverage,
        "citation_completeness": cited,
        "unsupported_rate": unsupported_rate,
        "passed": (
            violations == 0
            and negative_passed == negative
            and coverage == 1
            and hit_rate >= 0.9
            and macro >= 0.8
            and grounded_recall >= 0.8
            and grounded_hit >= 0.9
            and (cited is None or cited >= 0.9)
            and unsupported_rate <= 0.05
        ),
    }


def evaluate_suite(app: str, expected: list[Expected], observed: list[Trace]) -> dict:
    """Score the V3 core only. Holdouts and activity checks run separately."""
    sizes = {"business": (36, 4, 15), "moments": (11, 4, 11), "writing": (11, 4, 11)}
    positive = [e for e in expected if e.relevant]
    sources = {s for e in positive for s in e.relevant.values()}
    if (len(positive), len(expected) - len(positive), len(sources)) != sizes.get(app):
        raise ValueError("核心用例数、负例数或来源覆盖范围不符")
    if not any(i.critical for i in positive):
        raise ValueError("缺少关键问题")
    return evaluate(app, expected, observed)


def evaluate_source_suite(
    app: str,
    expected: list[Expected],
    observed: list[Trace],
    originals: dict[str, tuple[str, str]],
    indexed: dict[str, str],
    exclusions: dict[str, str],
) -> dict:
    """Score the confirmed 15-file corpus. Retain the original all-positive comparison.

    Keys are private references from the frozen original manifest. Indexed maps an
    independently checked remote document to its original file. Exclusions binds
    each whole-file policy exclusion to a distinct predeclared negative question.
    Never classify a missing, mixed, or failed file as an exclusion.
    """
    from collections import Counter

    counts = {
        "zsxq_post": 4,
        "wechat_public_account_cognition": 2,
        "xiaobot_post": 3,
        "lead_magnet": 2,
        "book": 2,
        "personal_business_consultation": 2,
    }
    if app not in {"business", "moments", "writing"} or not all(originals):
        raise ValueError("缺少应用或原件")
    if Counter(strategy for strategy, _ in originals.values()) != counts:
        raise ValueError("必须提供冻结的 15 个原件和对应策略")
    if any(state not in {"succeeded", "excluded"} for _, state in originals.values()):
        raise ValueError("尚有未完整处理的原件")
    kinds = {"personal_business_consultation": "consulting_case", "book": "book"}
    types = {f: kinds.get(strategy, "article") for f, (strategy, _) in originals.items()}
    published = {f for f, (_, status) in originals.items() if status == "succeeded"}
    if not all(indexed) or set(indexed.values()) != published:
        raise ValueError("发布回读和成功原件不一致")
    if {originals[f][0] for f in published} != counts.keys():
        raise ValueError("六类中仍有策略缺少成功入库正例")
    scope = {f for f, kind in types.items() if app == "business" or kind == "article"}
    targets = scope & published
    negatives = {c.key: c for c in expected if not c.relevant}
    positives = [c for c in expected if c.relevant]
    if len(positives) != (36 if app == "business" else 11) or len(negatives) != 4:
        raise ValueError("原题量和正负题数不得改变")
    if set(exclusions) - negatives.keys() or Counter(exclusions.values()) != Counter(
        scope - targets
    ):
        raise ValueError("整份排除必须有独立负例")
    routes = {f: "case" if t == "consulting_case" else "general" for f, t in types.items()}
    if any(negatives[k].route != routes[f] for k, f in exclusions.items()):
        raise ValueError("负例分支不符")
    if not any(c.critical for c in positives) or (
        app == "business" and not any(c.citation for c in positives)
    ):
        raise ValueError("缺少关键题或商业引用题")
    tested = set()
    for case in positives:
        for doc, src in case.relevant.items():
            if src not in targets or indexed.get(doc) != src or case.route != routes[src]:
                raise ValueError("问题的文档、来源或分支不符")
            tested.add(src)
    if tested != targets:
        raise ValueError("遗漏应入库的来源")
    for trace in observed:
        if any(d not in indexed or t != types[indexed[d]] for d, t in trace.ranked):
            raise ValueError("命中范围外文档或文档类型与清单冲突")
    score = evaluate(app, expected, observed)
    actual = {v.key: v for v in observed}
    excluded_ok = sum(
        evaluate(app, [negatives[k]], [actual[k]])["negative_passed"] for k in exclusions
    )
    verified = round(score["source_coverage"] * len(targets)) + excluded_ok
    return {
        **score,
        "passed": score["passed"] and verified == len(scope),
        "original_files": len(scope),
        "verified_files": verified,
        "positive_sources": len(targets),
        "excluded_sources": len(exclusions),
        "excluded_passed": excluded_ok,
        "legacy_positive_shortage": len(scope - targets),
        "legacy_passed": not exclusions and evaluate_suite(app, expected, observed)["passed"],
    }
