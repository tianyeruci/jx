"""Synthetic checks for contextual author recognition at ingestion."""

import pytest

from ai_management.privacy import (
    discover_author_aliases,
    redact_article_identity,
    redact_identity_text,
)


@pytest.mark.parametrize("marker", ["第一", "第四", "第十二", "例如", "比如", "其次"])
def test_list_marker_is_not_a_signature(marker):
    source = f"{marker}，创始人要了解读者的需求。"
    assert marker not in discover_author_aliases("", source)


@pytest.mark.parametrize("role", ["主理人", "作者", "创始人", "领读人"])
def test_predicate_after_role_is_not_a_person(role):
    aliases = discover_author_aliases("", f"这是{role}提供的练习材料和操作说明。")
    assert aliases == {}
    assert redact_article_identity("", f"由{role}提供的材料。")[1] == f"由{role}提供的材料。"
    assert not discover_author_aliases("", f"由{role}提供的材料。")
    sentence = "例如提供作业点评。"
    assert redact_identity_text(sentence, aliases) == sentence


@pytest.mark.parametrize("name", ["第一", "例如", "提供", "青禾"])
def test_confirmed_identity_takes_precedence(name):
    title = f"{name}的笔记"
    body = f"例如，创始人提供的材料。\n作者：{name}\n{name}整理了清单。"
    assert name in discover_author_aliases("", body)
    assert name not in redact_article_identity("", f"作者：{name}\n文中提及{name}。")[1]
    assert name in discover_author_aliases("", "独立署名", provided_identities=[name])
    assert name in discover_author_aliases(title, f"内容由{name}整理。")
    assert name not in redact_article_identity(title, body)[1]
    assert name not in redact_identity_text(name, {name: "匿名主体"})


def test_real_signature_and_contact_are_still_protected():
    source = "青禾，毕业于某校。\n主理人林青的记录。\n作者松乔认为有用。\n联系 editor@example.org"
    _, text, audit = redact_article_identity("", source)
    assert {"青禾", "林青", "松乔"} <= set(audit["forbidden_public_names"])
    assert all(s not in text for s in ("青禾", "林青", "松乔", "editor@example.org"))


def test_role_predicate_is_not_reused_as_an_alias():
    text = "作者推荐的书。请推荐一本。"
    assert redact_article_identity("", text)[1] == text
