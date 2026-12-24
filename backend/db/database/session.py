"""会话。确认令牌的消费不在这里单独提交，和建单在同一个事务里。"""

from __future__ import annotations

import copy
import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, func, or_, select, update

from .. import orm
from .support import _history_ids, _row_dict, utcnow

log = logging.getLogger(__name__)


def _fold_delay(attempt):
    """把同一条退避曲线用于认领和失败收尾，次数再大也只生成有限个分支。"""
    from ...memory import FOLD_BACKOFF_CAP_SECONDS, fold_backoff_seconds

    cap = timedelta(seconds=FOLD_BACKOFF_CAP_SECONDS)
    choices = []
    count = 1
    while (delay := fold_backoff_seconds(count)) < cap:
        choices.append((attempt <= count, delay))
        count += 1
    return case(*choices, else_=cap)


class SessionMixin:
    def create_session(self, id: str, partnership_id: str, user_id: str | None = None) -> dict[str, Any]:
        ts = utcnow()
        with self.tx() as s:
            s.add(orm.ChatSession(
                id=id, partnership_id=partnership_id, user_id=user_id, title=None, tags=[], slots={}, history=[],
                created_at=ts, updated_at=ts,
            ))
        return self.session(id)  # type: ignore[return-value]

    def session(self, id: str) -> dict[str, Any] | None:
        with self.tx() as s:
            row = s.get(orm.ChatSession, id)
            return _row_dict(row) if row else None

    def session_user_id(self, session_id: str) -> str | None:
        """查数和报表只补查身份，避免为此再次读取会话全文、摘要和游标。"""
        with self.tx() as s:
            return s.scalar(select(orm.ChatSession.user_id).where(orm.ChatSession.id == session_id))

    def list_sessions(self, partnership_id: str, limit: int = 50, user_id: str | None = None) -> list[dict[str, Any]]:
        """侧栏按最近活动排序。指定用户时只列个人会话。"""
        with self.tx() as s:
            q = select(orm.ChatSession).where(orm.ChatSession.partnership_id == partnership_id)
            if user_id is not None:
                q = q.where(orm.ChatSession.user_id == user_id)
            rows = s.scalars(
                q.order_by(orm.ChatSession.updated_at.desc(), orm.ChatSession.created_at.desc()).limit(limit)
            ).all()
            return [_row_dict(r) for r in rows]

    def drop_session_chart(self, session_id: str, history_index: int, chart_id: str) -> None:
        """只删除独立图表，保留报告自带的图。"""
        chart_id = str(chart_id or "").strip()
        if not chart_id:
            raise ValueError("chart_id is required")
        with self.tx() as s:
            row = s.get(orm.ChatSession, session_id, with_for_update=True)
            if row is None:
                raise KeyError(f"session {session_id} not found")
            history = copy.deepcopy(list(row.history or []))
            if history_index < 0 or history_index >= len(history):
                raise KeyError("chart not found")
            message = history[history_index]
            if not isinstance(message, dict) or not _drop_standalone_chart(message, chart_id):
                raise KeyError("chart not found")
            row.history = history
            row.updated_at = utcnow()

    def update_session(self, id: str, **fields: Any) -> None:
        with self.tx() as s:
            row = s.get(orm.ChatSession, id)
            if row is None:
                raise KeyError(f"session {id} not found")
            for k, v in fields.items():
                setattr(row, k, v)
            row.updated_at = utcnow()

    def claim_session_fold(
        self, session_id: str, *, expected_through: int | None = None, expected_failures: int | None = None,
    ) -> datetime | None:
        """用一次条件更新占住窗口。算前缀之后游标或次数已变，就放弃这份快照。"""
        from ...memory import FOLD_CLAIM_WINDOW_SECONDS, unfolded_tokens

        chat = orm.ChatSession
        now = utcnow()
        attempt = chat.fold_failures + 1
        window = func.greatest(timedelta(seconds=FOLD_CLAIM_WINDOW_SECONDS), _fold_delay(attempt))
        claim = update(chat).where(
            chat.id == session_id, or_(chat.fold_not_before.is_(None), chat.fold_not_before <= now),
        )
        if expected_through is not None:
            claim = claim.where(chat.folded_through == expected_through)
        if expected_failures is not None:
            claim = claim.where(chat.fold_failures == expected_failures)
        with self.tx() as s:
            row = s.execute(
                claim.values(fold_failures=attempt, fold_not_before=now + window).returning(
                    chat.fold_not_before, chat.fold_failures, chat.folded_through,
                    case((chat.fold_failures >= 4, chat.history)),
                )
            ).one_or_none()
        if row is None:
            return None
        until, failures, cursor, history = row
        if failures >= 4:
            log.error(
                "fold still failing session_id=%s failures=%s unfolded_tokens=%s",
                session_id, failures, unfolded_tokens(history, cursor),
            )
        return until

    def hold_fold_window(self, session_id: str, *, expected_failures: int | None = None) -> datetime | None:
        """开工时只延长窗口，不缩短，也不在窗口已经被清掉之后再造一个。

        次数已经不是这次认领的值时不延长，调用方也不再折这一段。
        """
        from ...memory import FOLD_CLAIM_WINDOW_SECONDS

        chat = orm.ChatSession
        hold = update(chat).where(chat.id == session_id, chat.fold_not_before.is_not(None))
        if expected_failures is not None:
            hold = hold.where(chat.fold_failures == expected_failures)
        # 排队可能比认领窗口更久。只要还没被再次认领，原任务仍能开工。
        floor = utcnow() + timedelta(seconds=FOLD_CLAIM_WINDOW_SECONDS)
        with self.tx() as s:
            return s.scalar(hold.values(
                fold_not_before=func.greatest(chat.fold_not_before, floor),
            ).returning(chat.fold_not_before))

    def release_fold_claim(self, session_id: str, *, expected_not_before: datetime) -> None:
        """前缀已经不够折。窗口仍是自己开工时的值才清掉。"""
        chat = orm.ChatSession
        with self.tx() as s:
            s.execute(update(chat).where(
                chat.id == session_id, chat.fold_not_before == expected_not_before,
            ).values(fold_failures=0, fold_not_before=None))

    def note_fold_result(
        self, session_id: str, *, folded_through: int, summary: str, failed: bool,
        expected_through: int, expected_not_before: datetime | None = None,
    ) -> bool:
        """写下折叠结果。游标必须仍是这次读到的值，否则这一写作废。

        次数在认领时已经加过。失败只在窗口仍是开工时写下的值时改退避，不再加次数。
        对不上就不动次数和窗口。
        """
        chat = orm.ChatSession
        write = update(chat).where(chat.id == session_id, chat.folded_through == expected_through)
        if failed:
            if expected_not_before is None:
                return False
            write = write.where(chat.fold_not_before == expected_not_before).values(
                fold_not_before=utcnow() + _fold_delay(chat.fold_failures),
            )
        elif folded_through > expected_through:
            write = write.values(
                folded_through=folded_through, summary=summary or None, fold_failures=0, fold_not_before=None,
            )
        else:
            return False
        # PostgreSQL 条件更新在行锁内复查游标，和追加 history 的写入互不覆盖。
        with self.tx() as s:
            return s.scalar(write.returning(chat.id)) is not None

    def delete_session(self, id: str) -> None:
        """只移除会话。订单、合同和报告保留，备忘和查询日志解除关联。"""
        with self.tx() as s:
            row = s.get(orm.ChatSession, id)
            if row is None:
                raise KeyError(f"session {id} not found")
            s.delete(row)

    def purge_session(self, id: str) -> None:
        """删除会话及其订单、合同、规则和报告。备忘和查询日志只解除关联。"""
        with self.tx() as s:
            row = s.get(orm.ChatSession, id)
            if row is None:
                raise KeyError(f"session {id} not found")
            po_id = row.po_id
            contract_ids = _history_ids(row.history, "contract_id")
            reports = s.scalars(select(orm.NarrativeReport).where(orm.NarrativeReport.session_id == id))
            for report in reports:
                s.delete(report)
            if contract_ids:
                rules = s.scalars(select(orm.CommercialRule).where(orm.CommercialRule.contract_id.in_(contract_ids)))
                for rule in rules:
                    s.delete(rule)
                contracts = s.scalars(select(orm.Contract).where(orm.Contract.id.in_(contract_ids)))
                for contract in contracts:
                    s.delete(contract)
            # 会话引用订单，删除订单前先清掉外键。
            if po_id:
                row.po_id = None
                s.flush()
                po = s.get(orm.PurchaseOrder, po_id)
                if po is not None:
                    s.delete(po)
            s.delete(row)

    def cancel_confirm_token(self, session_id: str, token: str) -> bool:
        """草稿已经变了，清掉还没被用掉的令牌。已经提交的会话不动。"""
        with self.tx() as s:
            row = s.get(orm.ChatSession, session_id, with_for_update=True)
            if row is None or row.confirm_token != token or row.stage == "submitted":
                return False
            row.stage = "gathering"
            row.confirm_token = None
            row.confirm_hash = None
            row.confirm_expires_at = None
            row.updated_at = utcnow()
            return True

    def session_by_token(self, token: str) -> dict[str, Any] | None:
        with self.tx() as s:
            row = s.scalars(select(orm.ChatSession).where(orm.ChatSession.confirm_token == token)).first()
            return _row_dict(row) if row else None


def _drop_standalone_chart(message: dict[str, Any], chart_id: str) -> bool:
    """月报自己的图留在报告里。单独要的图在 query_charts，没有月报时在 charts。"""
    if isinstance(message.get("query_charts"), list):
        return _take_chart(message, "query_charts", chart_id)
    if message.get("report_draft"):
        return False
    return _take_chart(message, "charts", chart_id)


def _take_chart(message: dict[str, Any], key: str, chart_id: str) -> bool:
    charts = message.get(key)
    if not isinstance(charts, list):
        return False
    kept = [
        chart for chart in charts
        if not (isinstance(chart, dict) and str(chart.get("id") or "") == chart_id)
    ]
    if len(kept) == len(charts):
        return False
    if kept:
        message[key] = kept
    else:
        message.pop(key, None)
    return True
