"""计划校验通过之后、派发子任务之前的鉴权。

模型只负责抽出公司名。`refers_to_current` 记在计划上，不参与放行。
放不放行、回哪句固定话术，都由这里决定。
库里有这家公司但当前用户没有合作关系，和库里根本没有，对外是同一句、同一种结果。
checkpoint 里也只记这一种 `denied`，避免从轨迹反推公司在不在库里。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from enum import Enum, StrEnum
from typing import Any

from ..db import Database

NOT_FOUND_MSG = "未查询到该公司相关信息。"
# 代词和通称不是公司。模型把它们放进 mentions 时不能当成「库里没有」。
_SKIP = frozenset({
    "我们", "咱们", "本公司", "本品牌", "这个品牌", "该品牌", "这家公司", "公司", "品牌",
})
_NON_WORD = re.compile(r"[\s\W_]+", re.UNICODE)


class AuthStatus(StrEnum):
    ALLOWED = "allowed"
    WRONG_CONTEXT = "wrong_context"
    NO_RELATION = "no_relation"
    NOT_FOUND = "not_found"


class _Hit(Enum):
    NONE = "none"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class AuthDecision:
    """对外结果。`outcome` 只有 allowed、denied、wrong_context。"""

    blocked: bool
    outcome: str
    message: str | None = None


@dataclass(frozen=True)
class _Resolved:
    status: AuthStatus
    # 切页面时用库里的品牌名。找不到或没有关系时不带名字。
    public_name: str | None = None


def wrong_context_msg(brand_name: str) -> str:
    return f"该问题涉及 {brand_name}，请切换到 {brand_name} 页面后再咨询。"


def canonical_brand_name(name: str, aliases: dict[str, str]) -> str:
    """中文别名换成目录里的品牌名。没有别名时原样返回。"""
    folded = " ".join(str(name).split())
    return aliases.get(folded, folded)


def alias_names_in_text(message: str, aliases: dict[str, str]) -> list[str]:
    """问句里出现别名时，补上目录名。规划没抽出这个名字也要能鉴权。"""
    found: list[str] = []
    for alias, canonical in aliases.items():
        if _in_message(alias, message) and canonical not in found:
            found.append(canonical)
    return found


def _norm(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).casefold()
    return _NON_WORD.sub("", text)


def _in_message(name: str, message: str) -> bool:
    """品牌名出现在原文里。英文按词边界，避免短名字嵌在别的词里。"""
    cleaned = name.strip()
    if len(cleaned) < 2:
        return False
    if cleaned.isascii():
        return re.search(rf"(?<!\w){re.escape(cleaned)}(?!\w)", message, re.IGNORECASE) is not None
    return cleaned.casefold() in message.casefold()


def choose_match(mention: str, rows: list[dict[str, Any]]) -> tuple[str, str] | _Hit:
    """唯一命中返回 (id, 规范名)。没有是 NONE，多个分不开是 AMBIGUOUS。"""
    wanted = _norm(mention)
    if len(wanted) < 2:
        return _Hit.NONE
    exact = [row for row in rows if _norm(str(row.get("name") or "")) == wanted]
    if len(exact) == 1:
        return str(exact[0]["id"]), str(exact[0]["name"])
    if len(exact) > 1:
        return _Hit.AMBIGUOUS
    scored: list[tuple[float, str, str]] = []
    for row in rows:
        try:
            score = float(row.get("score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        if score >= 0.72 and row.get("id") and row.get("name"):
            scored.append((score, str(row["id"]), str(row["name"])))
    scored.sort(reverse=True)
    if not scored:
        return _Hit.NONE
    if len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.12:
        return scored[0][1], scored[0][2]
    return _Hit.AMBIGUOUS


def _distributor_rows(mention: str, distributors: list[dict[str, str]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in distributors:
        name = str(item.get("name") or "")
        if not name:
            continue
        rows.append({
            "id": item["id"],
            "name": name,
            "score": SequenceMatcher(None, _norm(mention), _norm(name)).ratio(),
        })
    return rows


def _surfaces(mentions: list[str], found: list[str]) -> list[str]:
    """模型抽出的名字和词典命中的名字取并集。代词丢掉。"""
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in [*mentions, *found]:
        name = " ".join(str(raw).split())
        key = name.casefold()
        if not name or name in _SKIP or len(_norm(name)) < 2 or key in seen:
            continue
        seen.add(key)
        ordered.append(name)
    return ordered


def _status_for_brand(
    brand_id: str, brand_name: str, *, current_brand_id: str, related: dict[str, str],
) -> _Resolved:
    if brand_id == current_brand_id:
        return _Resolved(AuthStatus.ALLOWED)
    if brand_id not in related:
        return _Resolved(AuthStatus.NO_RELATION)
    return _Resolved(AuthStatus.WRONG_CONTEXT, related.get(brand_id) or brand_name)


def _resolve(
    surface: str,
    *,
    brands: list[dict[str, Any]],
    distributors: list[dict[str, str]],
    current_brand_id: str,
    current_distributor_id: str,
    related: dict[str, str],
) -> _Resolved:
    brand = choose_match(surface, brands)
    distributor = choose_match(surface, _distributor_rows(surface, distributors))
    brand_hit = brand if isinstance(brand, tuple) else None
    distributor_hit = distributor if isinstance(distributor, tuple) else None
    if brand is _Hit.AMBIGUOUS or distributor is _Hit.AMBIGUOUS:
        return _Resolved(AuthStatus.NOT_FOUND)
    if brand_hit and distributor_hit:
        same_page = brand_hit[0] == current_brand_id and distributor_hit[0] == current_distributor_id
        if same_page:
            return _Resolved(AuthStatus.ALLOWED)
        return _Resolved(AuthStatus.NOT_FOUND)
    if brand_hit:
        return _status_for_brand(
            brand_hit[0], brand_hit[1], current_brand_id=current_brand_id, related=related,
        )
    if distributor_hit:
        if distributor_hit[0] == current_distributor_id:
            return _Resolved(AuthStatus.ALLOWED)
        return _Resolved(AuthStatus.NO_RELATION)
    return _Resolved(AuthStatus.NOT_FOUND)


def decide(
    surfaces: list[str],
    *,
    candidates_for,
    distributors: list[dict[str, str]],
    current_brand_id: str,
    current_distributor_id: str,
    related: dict[str, str],
) -> AuthDecision:
    """先把每个名字都解析完，再按优先级收口。无权限/不存在压过「请切换页面」。"""
    if not surfaces:
        return AuthDecision(False, "allowed")
    resolved = [
        _resolve(
            surface,
            brands=candidates_for(surface),
            distributors=distributors,
            current_brand_id=current_brand_id,
            current_distributor_id=current_distributor_id,
            related=related,
        )
        for surface in surfaces
    ]
    if any(item.status in (AuthStatus.NOT_FOUND, AuthStatus.NO_RELATION) for item in resolved):
        return AuthDecision(True, "denied", NOT_FOUND_MSG)
    wrong: list[str] = []
    for item in resolved:
        if item.status != AuthStatus.WRONG_CONTEXT or not item.public_name:
            continue
        if item.public_name not in wrong:
            wrong.append(item.public_name)
    if wrong:
        return AuthDecision(True, "wrong_context", wrong_context_msg("、".join(wrong)))
    return AuthDecision(False, "allowed")


def authorize(db: Database, session: dict[str, Any], message: str, mentions: list[str]) -> AuthDecision:
    """会话上的品牌是当前页面。合作关系按这个经销商查，不读模型传来的 id。"""
    partnership = db.partnership(str(session.get("partnership_id") or ""))
    if partnership is None:
        raise ValueError("chat session has no partnership")
    related = db.auth_related_brands(partnership.distributor_id)
    distributors = db.auth_distributors()
    aliases = db.auth_alias_map()
    in_text = [row["name"] for row in db.auth_brands_in_text(message) if _in_message(row["name"], message)]
    in_text.extend(row["name"] for row in distributors if _in_message(row["name"], message))
    in_text.extend(alias_names_in_text(message, aliases))
    surfaces = _surfaces([canonical_brand_name(name, aliases) for name in mentions], in_text)
    return decide(
        surfaces,
        candidates_for=db.auth_brand_candidates,
        distributors=distributors,
        current_brand_id=partnership.brand_id,
        current_distributor_id=partnership.distributor_id,
        related=related,
    )
