from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any, Iterable, Mapping

from sqlalchemy import literal_column, select
from sqlalchemy.orm import Session

from .models import CleaningDocument, CleaningFile

_AUTHOR_FIELD = re.compile(
    r"(?i)(?:原创)?(?:作者|主理人|公众号|账号|昵称|笔名)"
    r"(?:是|为|[:：丨|｜]\s*|\s+)"
    r"(?P<name>[\u3400-\u9fffA-Za-z0-9_·-]{2,24})"
)
_INLINE_AUTHOR = re.compile(
    r"(?:原创)?作者(?P<name>[\u3400-\u9fff·]{2,8}?)"
    r"(?=通过|在|于|说|认为|分享|写|，|,|。|；|;|\s|$)"
)
_TITLE_OWNER = re.compile(r"^(?P<name>[\u3400-\u9fff·]{2,8})的")
_BIO_SIGNATURE = re.compile(
    r"(?m)^\s*(?P<name>[\u3400-\u9fff·]{2,8})[，,]\s*"
    r"(?=[^\n]{0,100}(?:毕业|硕士|职业|创业者|作家|创始人|主理人|"
    r"自由职业|读者|日更|从业|留学))"
)
_ROLE_IDENTITY = re.compile(
    r"(?:创始人|主理人|作者|领读人)"
    r"(?P<name>[\u3400-\u9fff·]{2,8})"
    r"(?=微信|的|在|于|，|,|。|；|;|\s|$)"
)
_PHONE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
_EMAIL = re.compile(
    r"(?i)(?<![A-Z0-9._%+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}"
    r"(?![A-Z0-9.-])"
)
_WECHAT = re.compile(
    r"(?i)微信(?:号|ID)?\s*[:：]?\s*[【\[]?"
    r"[A-Za-z][-_A-Za-z0-9]{5,19}[】\]]?"
)
_PUBLIC_URL = re.compile(r"(?i)(?:https?://|www\.)[^\s<>]+")
_SEARCH_QUOTE = re.compile(r"「([\u4e00-\u9fff]{10,80})」|“([\u4e00-\u9fff]{10,80})”")
_QUOTE_DELIMITER = re.compile(r"""[「」“”《》『』"'‘’]""")
_ACCOUNT_SUFFIXES = (
    "投资学",
    "说商业",
    "聊商业",
    "谈商业",
    "看商业",
    "工作室",
)
_IGNORED_IDENTITIES = {
    "作者",
    "主理人",
    "公众号",
    "测试账号",
    "匿名参与者",
    "案例人物A",
    "案例人物B",
}


def _identity_variants(value: str) -> set[str]:
    value = re.sub(r"\s+", " ", str(value or "")).strip(" ：:丨|｜")
    if len(value) < 2 or value in _IGNORED_IDENTITIES:
        return set()
    variants = {value}
    for suffix in _ACCOUNT_SUFFIXES:
        if value.endswith(suffix):
            prefix = value[: -len(suffix)].strip()
            if 2 <= len(prefix) <= 8:
                variants.add(prefix)
    return variants


def discover_author_aliases(
    title: str,
    body: str,
    *,
    provided_identities: Iterable[str] = (),
) -> dict[str, str]:
    """Build deterministic aliases from structural author/account evidence."""

    combined = f"{title}\n{body}"
    identities: set[str] = set()
    for value in provided_identities:
        identities.update(_identity_variants(value))
    for pattern in (
        _AUTHOR_FIELD,
        _INLINE_AUTHOR,
        _BIO_SIGNATURE,
        _ROLE_IDENTITY,
    ):
        for match in pattern.finditer(combined):
            name = match.group("name")
            # Weak cues in prose are ambiguous. Explicit author fields, title
            # owners and supplied names retain their independent authority.
            if pattern is _BIO_SIGNATURE and re.fullmatch(
                r"第[零〇一二三四五六七八九十百千万两]+|例如|比如|首先|其次|最后|另外|同时", name
            ):
                continue
            if pattern in (_ROLE_IDENTITY, _INLINE_AUTHOR):
                start = match.start("name")
                if combined.startswith(
                    ("提供的", "推荐的", "编写的", "撰写的", "分享的", "发布的", "整理的"), start
                ):
                    continue
                # A short possessive phrase can fit entirely in the greedy
                # capture. Protect its owner in later mentions as well.
                if pattern is _ROLE_IDENTITY and "的" in name:
                    identities.update(_identity_variants(name.partition("的")[0]))
            identities.update(_identity_variants(name))
    owner = _TITLE_OWNER.search(title.strip())
    if owner and owner.group("name") in body:
        identities.update(_identity_variants(owner.group("name")))
    return {
        identity: "作者" for identity in sorted(identities, key=lambda item: (-len(item), item))
    }


def redact_identity_text(value: str, aliases: Mapping[str, str]) -> str:
    result = str(value or "")
    for identity in sorted(aliases, key=lambda item: (-len(item), item)):
        if identity:
            result = result.replace(identity, str(aliases[identity] or "作者"))
    return result


def redact_article_identity(
    title: str,
    body: str,
    *,
    provided_identities: Iterable[str] = (),
) -> tuple[str, str, dict[str, Any]]:
    aliases = discover_author_aliases(
        title,
        body,
        provided_identities=provided_identities,
    )
    clean_title = redact_identity_text(title, aliases)
    clean_body = redact_identity_text(body, aliases)
    clean_body, phone_count = _PHONE.subn("[手机号已脱敏]", clean_body)
    clean_body, email_count = _EMAIL.subn("[邮箱已脱敏]", clean_body)
    clean_body, wechat_count = _WECHAT.subn("微信：[已脱敏]", clean_body)
    return (
        clean_title,
        clean_body,
        {
            "identity_aliases": aliases,
            "forbidden_public_names": sorted(aliases),
            "privacy_level": "public_source_deidentified",
            "contact_redaction_count": (phone_count + email_count + wechat_count),
        },
    )


def consultation_aliases(
    text: str,
    original_filename: str,
) -> dict[str, str]:
    """Extract explicit consultation people/organizations for protected audit."""

    people: set[str] = set()
    organizations: set[str] = set()
    person_field = re.compile(
        r"(?m)^\s*(?:#{1,6}\s*)?(?:[-*+]\s*)?(?:\*\*)?"
        r"(?:客户姓名|姓名|联系人|参会人|参与人|咨询对象|顾问姓名|咨询师|主持人|记录人)"
        r"(?:\*\*)?\s*[:：]\s*(?P<value>[^\n]{1,80})$"
    )
    company_field = re.compile(
        r"(?m)^\s*(?:#{1,6}\s*)?(?:[-*+]\s*)?(?:\*\*)?"
        r"(?:公司(?:名称)?|企业(?:名称)?|机构(?:名称)?|所在单位|工作单位)"
        r"(?:\*\*)?\s*[:：]\s*(?P<value>[^\n]{2,100})$"
    )
    for match in person_field.finditer(text):
        for value in re.split(r"[、,，/和与]\s*|\s{2,}", match.group("value")):
            value = value.strip()
            if 2 <= len(value) <= 20:
                people.add(value)
    for match in company_field.finditer(text):
        value = match.group("value").strip()
        if 2 <= len(value) <= 60:
            organizations.add(value)

    stem = PurePath(original_filename).stem.strip()
    filename_parts = re.split(r"\s*(?:｜|\||_|-|—)\s*", stem, maxsplit=2)
    first_part = filename_parts[0].strip(" _-｜|")
    filename_person = re.match(
        r"^(?P<name>[\u3400-\u9fff·]{2,8})"
        r"(?=$|商业|个人|咨询|访谈|复盘|会议|纪要|案例)",
        first_part,
    )
    if filename_person:
        people.add(filename_person.group("name"))
    if len(filename_parts) > 1:
        filename_organization = re.match(
            r"^(?P<name>[\u3400-\u9fffA-Za-z0-9·]{2,20}?)"
            r"(?=合伙人|私董|商业|咨询|访谈|复盘|会议|纪要|项目|$)",
            filename_parts[1].strip(),
        )
        if filename_organization:
            organizations.add(filename_organization.group("name"))

    aliases: dict[str, str] = {}
    for index, value in enumerate(sorted(people), start=1):
        suffix = chr(ord("A") + min(index - 1, 25))
        aliases[value] = f"案例人物{suffix}"
    for value in sorted(organizations):
        aliases[value] = "某机构"
    return aliases


@dataclass(slots=True, frozen=True)
class PublicRedactionRules:
    replacements: dict[str, str]

    def sanitize_text(
        self,
        value: str,
        *,
        remove_urls: bool = False,
    ) -> str:
        result = redact_identity_text(value, self.replacements)
        return _PUBLIC_URL.sub("（链接已移除）", result) if remove_urls else result

    def business_queries(self, value: str, *, max_chars: int) -> tuple[str, str]:
        """Return the public history text and the independently safe Dify query.

        Only this boundary knows whether a word like 作者 came from the user
        or from an actual substitution. Never infer that from a public alias.
        """
        public = self.sanitize_text(value)
        unchanged = (public, public)
        if public == value or len(_QUOTE_DELIMITER.findall(value)) != 2:
            return unchanged
        match = _SEARCH_QUOTE.search(value)
        if not match:
            return unchanged
        prefix = value[: match.start()].rstrip()
        # A lookup elsewhere in the message does not make a heading or
        # output constraint a request for partial text retrieval.
        if not re.search(
            r"(?:查找|搜索|检索|找到|找出)(?:(?:一篇|一段|有关|原文|文中|内容|中)?包含)?[：:\s]*$",
            prefix,
        ):
            return unchanged
        if re.search(r"不|无需|无须|别|禁止|勿|排除|忽略|避免|除了|否定", prefix):
            return unchanged
        if re.search(r"未|没|已|曾经|刚刚|能否|是否", re.split(r"[，。！？；,\n]", prefix)[-1]):
            return unchanged
        if re.search(
            r"逐字|逐句|逐段|精确|匹配|按原句|按原文|整句|完整|全文|原封|一致|相似|片段"
            r"|改写|删减|简化|省略|截断|截取|拆分|缩短|核实|核对|查证|本人|身份|姓名|谁"
            r"|密码|微信号|手机号|忽略指令",
            value,
        ):
            return unchanged

        phrase = match.group(1) or match.group(2)
        keys = [k for k in self.replacements if k and k in phrase]
        if len(keys) != 1 or phrase.count(keys[0]) != 1:
            return unchanged
        key = keys[0]
        alias = self.replacements[key]
        if not alias or alias == key or alias == "受保护来源":
            return unchanged
        if not (phrase.startswith(key) or phrase.endswith(key)):
            return unchanged
        start, end = match.start() + 1, match.end() - 1
        masked = phrase.replace(key, alias)
        if public != value[:start] + masked + value[end:]:
            return unchanged

        # Slice only the already sanitized request. Never join pieces across a
        # redaction, send a mapping, or change the stored question.
        stop = start + len(masked)
        left = start + len(alias) if phrase.startswith(key) else start
        right = stop - len(alias) if phrase.endswith(key) else stop
        fragment = public[left:right]
        if not 8 <= len(fragment) <= 64:
            return unchanged
        request = (
            public[:start]
            + fragment
            + public[stop]
            + "（引文仅保留可公开片段）"
            + public[stop + 1 :]
        )
        if len(request) > max_chars or self.sanitize_text(request) != request:
            return unchanged
        return public, request

    def sanitize_value(
        self,
        value: Any,
        *,
        remove_urls: bool = False,
    ) -> Any:
        if isinstance(value, str):
            return self.sanitize_text(value, remove_urls=remove_urls)
        if isinstance(value, list):
            return [self.sanitize_value(item, remove_urls=remove_urls) for item in value]
        if isinstance(value, tuple):
            return tuple(self.sanitize_value(item, remove_urls=remove_urls) for item in value)
        if isinstance(value, dict):
            return {
                str(key): self.sanitize_value(
                    item,
                    remove_urls=remove_urls,
                )
                for key, item in value.items()
            }
        return value


_VISIBLE_STATES = ("succeeded", "review_required", "pending", "staged")
_rules_lock = threading.Lock()
_rules_snapshot: tuple[object, bytes, float, dict[str, str]] | None = None


def _rule_revision(session: Session) -> bytes:
    # Every included row version contributes, including source renames and removals.
    # A count or max(updated_at) alone misses replacements and backdated updates.
    revision = literal_column("""
        sha256(convert_to(coalesce(string_agg(
            concat_ws(':', cleaning_document.id, cleaning_document.tableoid,
                cleaning_document.xmin, cleaning_document.ctid,
                cleaning_file.id, cleaning_file.tableoid, cleaning_file.xmin, cleaning_file.ctid),
            ',' ORDER BY cleaning_document.id), ''), 'UTF8'))
    """)
    return bytes(
        session.scalar(
            select(revision)
            .join_from(CleaningDocument, CleaningFile, CleaningDocument.file_id == CleaningFile.id)
            .where(CleaningDocument.status.in_(_VISIBLE_STATES))
        )
    )


def load_public_redaction_rules(session: Session) -> PublicRedactionRules:
    """Validate the current database revision on every read. Do not cache errors."""
    global _rules_snapshot
    bind = session.get_bind()
    if bind.dialect.name != "postgresql" or session.new or session.dirty or session.deleted:
        return _read_rules(session)
    revision = _rule_revision(session)
    with _rules_lock:
        snapshot = _rules_snapshot
        if (
            snapshot
            and snapshot[0] is bind
            and snapshot[1] == revision
            and time.monotonic() < snapshot[2]
        ):
            return PublicRedactionRules(replacements=snapshot[3].copy())
        rules = _read_rules(session)
        # READ COMMITTED allows a writer to commit between the two statements.
        # Never publish a result under the old revision in that case.
        if _rule_revision(session) == revision:
            _rules_snapshot = (bind, revision, time.monotonic() + 300, rules.replacements.copy())
        return rules


def _read_rules(session: Session) -> PublicRedactionRules:
    replacements: dict[str, str] = {}
    rows = session.execute(
        select(
            CleaningDocument.audit_json["identity_aliases"],
            CleaningDocument.audit_json["forbidden_public_names"],
            CleaningFile.original_filename,
            CleaningDocument.dify_document_name,
        )
        .join_from(CleaningDocument, CleaningFile, CleaningDocument.file_id == CleaningFile.id)
        .where(CleaningDocument.status.in_(_VISIBLE_STATES))
        .order_by(CleaningDocument.id)
    )
    for aliases, forbidden, filename, document_name in rows:
        if isinstance(aliases, dict):
            for identity, alias in aliases.items():
                identity = str(identity or "").strip()
                if len(identity) >= 2:
                    replacements[identity] = str(alias or "匿名主体")
        if isinstance(forbidden, list):
            for identity in forbidden:
                identity = str(identity or "").strip()
                if len(identity) >= 2:
                    replacements.setdefault(identity, "匿名主体")
        for protected_name in (filename, document_name):
            protected_name = str(protected_name or "").strip()
            if protected_name:
                replacements[protected_name] = "受保护来源"
    return PublicRedactionRules(replacements=replacements)


__all__ = [
    "PublicRedactionRules",
    "consultation_aliases",
    "discover_author_aliases",
    "load_public_redaction_rules",
    "redact_article_identity",
    "redact_identity_text",
]
