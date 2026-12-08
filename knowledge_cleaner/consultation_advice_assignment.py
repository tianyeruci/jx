"""Validate targeted advice attachments without regenerating case prose."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping, Sequence

from .consultation_advice import consultation_source_spans, verify_advice_selection

SECTION = "## 建议\n"
FAQ = "## 常见相似案例问法\n"


@dataclass(frozen=True)
class IssueRule:
    case_id: str
    question: str
    required: tuple[str, ...]
    excluded: tuple[str, ...] = ()
    lead_context: str = ""
    trim_at: str = ""


@dataclass(frozen=True)
class Assignment:
    issue_id: str
    source_id: str


def check_assignment(
    issue: IssueRule, source_id: str, source_blocks: Mapping[str, str],
    *, protected: tuple[str, ...] = (),
) -> tuple[str, str] | None:
    """Return verified contiguous evidence or abstain; never infer generic relevance."""
    review = verify_advice_selection(
        {"status": "present", "ids": [source_id]},
        source_blocks,
        protected=protected,
    )
    if review.status != "ready" or len(review.quotes) != 1 or not issue.required:
        return None
    block, quote = review.quotes[0]
    if issue.trim_at:
        quote = re.split(issue.trim_at, quote, maxsplit=1)[0]
    if issue.lead_context:
        # An explicit immediately preceding label may supply a missing scope.
        # Carry only the label, not another recommendation on the previous span.
        spans = consultation_source_spans(source_blocks)
        part = int(source_id.rsplit(":", 1)[1])
        previous = spans.get(f"{block}:{part - 1}", ("", ""))[1]
        lead = re.search(issue.lead_context, previous)
        if not lead or lead.end() != len(previous):
            return None
        quote = lead.group() + quote
    if not quote or any(not re.search(pattern, quote) for pattern in issue.required) or any(
        re.search(pattern, quote) for pattern in issue.excluded
    ):
        return None
    return block, quote


def attach_only(
    original: Mapping[str, str], issues: Mapping[str, IssueRule],
    candidates: Sequence[Assignment], source_blocks: Mapping[str, str],
    *, protected: tuple[str, ...] = (),
) -> tuple[dict[str, str], tuple[Assignment, ...]]:
    """Generate an advice-only review copy; reject unsupported or misrouted mappings."""
    rows: dict[str, dict[str, list[tuple[str, str]]]] = {}
    unresolved: list[Assignment] = []
    for row in dict.fromkeys(candidates):
        issue = issues.get(row.issue_id)
        if (
            issue is None or issue.case_id not in original
            or ("- " + issue.question) not in original[issue.case_id].splitlines()
        ):
            unresolved.append(row)
            continue
        verified = check_assignment(issue, row.source_id, source_blocks, protected=protected)
        if verified is None:
            unresolved.append(row)
            continue
        entries = rows.setdefault(issue.case_id, {}).setdefault(issue.question, [])
        if verified not in entries:
            entries.append(verified)
    result = dict(original)
    for case_id, by_question in rows.items():
        old = original[case_id]
        if SECTION in old or old.count(FAQ) != 1:
            raise ValueError("原稿已有建议或结构不确定，不得覆盖")
        i = old.index(FAQ)
        added = [SECTION]
        for question, pairs in by_question.items():
            added.append(f"**对应问题：{question}**\n\n")
            for block, quote in pairs:
                added.append(f"- {quote}〔原文片段 {block}〕\n")
            added.append("\n")
        part = "".join(added)
        result[case_id] = old[:i] + part + old[i:]
        if result[case_id][:i] + result[case_id][i + len(part):] != old:
            raise RuntimeError("改动越过建议段")
    return result, tuple(unresolved)
