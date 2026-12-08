"""首条消息先显示临时标题，再与聊天并行投递独立的 OPEN 精修任务。

标题队列使用 ka_account.title，不占聊天执行名额；每个会话用数据库幂等键只建一条。
聊天终态仍可补排漏掉的标题任务。高负载时标题让位，忙碌重试用尽后保留临时标题。
"""

from __future__ import annotations

import logging
import random
from typing import Any

from ..db import Database
from ..redis_store import client
from ..repositories.run_repository import create_agent_run
from ..resilience.attempts import MAX_RETRIES
from ..run_policy import run_budget_for
from .entry_guard import limits
from .run_names import RunType

log = logging.getLogger(__name__)

TITLE_QUEUE = "ka_account.title"
DEFAULT_QUEUE = "ka_account"
# 查数和联网检索不跟聊天父任务抢同一组 worker。
CHILD_QUEUE = "ka_account.child"
# 高优先级列表里最多先排这么多个恢复任务，其余跟新请求一起走。
RESUME_AHEAD_CAP = 2
PROVISIONAL_KEY = "session:title_provisional:{session_id}"
PROVISIONAL_TTL_SECONDS = 7 * 24 * 3600
TITLE_BUSY_RATIO = 0.8
TITLE_BUSY_MAX_RETRIES = MAX_RETRIES
TITLE_RETRY_MIN_SECONDS = 5.0
TITLE_RETRY_MAX_SECONDS = 30.0


def provisional_title(message: str, attachments: list[str] | None = None) -> str:
    """精修前用短文本填充侧栏，不依赖消息语言。"""
    text = " ".join((message or "").split())
    if text:
        return text[:80]
    for name in attachments or []:
        if isinstance(name, str) and name.strip():
            return name.strip()[:80]
    return "New chat"


def mark_provisional(session_id: str, title: str) -> None:
    try:
        client().set(PROVISIONAL_KEY.format(session_id=session_id), title, ex=PROVISIONAL_TTL_SECONDS)
    except Exception:
        log.exception("failed to mark provisional title session_id=%s", session_id)


def read_provisional(session_id: str) -> str | None:
    try:
        raw = client().get(PROVISIONAL_KEY.format(session_id=session_id))
    except Exception:
        log.exception("failed to read provisional title session_id=%s", session_id)
        return None
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def clear_provisional(session_id: str) -> None:
    try:
        client().delete(PROVISIONAL_KEY.format(session_id=session_id))
    except Exception:
        log.exception("failed to clear provisional title session_id=%s", session_id)


def apply_provisional_title(
    db: Database,
    session: dict[str, Any],
    message: str,
    attachments: list[str] | None = None,
) -> str | None:
    """仅为空标题填入首条消息，重新读库以免旧会话快照覆盖已经精修的标题。"""
    current = db.session(str(session["id"])) or session
    if current.get("title"):
        return None
    title = provisional_title(message, attachments)
    db.update_session(str(session["id"]), title=title)
    mark_provisional(str(session["id"]), title)
    return title


def title_capacity_busy(db: Database) -> bool:
    """顶层聊天运行数达到全局名额的八成时，让标题等待。"""
    cap = limits().global_running
    if cap <= 0:
        return False
    return db.count_running_chat_parents() >= cap * TITLE_BUSY_RATIO


def title_retry_countdown() -> float:
    return random.uniform(TITLE_RETRY_MIN_SECONDS, TITLE_RETRY_MAX_SECONDS)


def schedule_title_refine(db: Database, chat_run: dict[str, Any]) -> dict[str, Any] | None:
    """聊天创建后即可精修；终态补排复用同一个会话幂等键。"""
    if chat_run.get("run_type") != RunType.CHAT or chat_run.get("owner_run_id"):
        return None
    payload = chat_run.get("input_json") if isinstance(chat_run.get("input_json"), dict) else {}
    session_id = str(payload.get("session_id") or "")
    if not session_id:
        return None
    provisional = read_provisional(session_id)
    if not provisional:
        return None
    session = db.session(session_id)
    if session is None:
        return None
    current = str(session.get("title") or "")
    if current and current != provisional:
        # 用户或其他写入方已替换临时标题，后续精修不能覆盖。
        clear_provisional(session_id)
        return None
    attachments = [name for name in (payload.get("attachments") or []) if isinstance(name, str)]
    message = str(payload.get("message") or "")
    budget = run_budget_for(RunType.OPEN)
    opened, created = create_agent_run(
        db,
        str(chat_run["org_id"]),
        str(chat_run["user_id"]),
        RunType.OPEN,
        f"title:{session_id}",
        {
            "session_id": session_id,
            "message": message[:4000],
            "attachments": attachments,
            "provisional_title": provisional,
            "chat_run_id": chat_run["id"],
        },
        parent_run_id=str(chat_run["id"]),
        max_model_calls=budget.max_model_calls,
        max_tokens=budget.max_tokens,
    )
    if created:
        from .dispatcher import dispatch_pending

        dispatch_pending(db)
    return opened
