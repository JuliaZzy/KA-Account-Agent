"""会话。确认令牌的消费不在这里单独提交，和建单在同一个事务里。"""

from __future__ import annotations

import copy
import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from .. import orm
from .support import _history_ids, _row_dict, utcnow

log = logging.getLogger(__name__)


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

    def list_sessions(self, partnership_id: str, limit: int = 50, user_id: str | None = None) -> list[dict[str, Any]]:
        """A partnership's chats, most recently touched first (the sidebar's chat list).

        Pass `user_id` to see one person's chats. Omit it and every chat on the partnership comes back.
        """
        with self.tx() as s:
            q = select(orm.ChatSession).where(orm.ChatSession.partnership_id == partnership_id)
            if user_id is not None:
                q = q.where(orm.ChatSession.user_id == user_id)
            rows = s.scalars(
                q.order_by(orm.ChatSession.updated_at.desc(), orm.ChatSession.created_at.desc()).limit(limit)
            ).all()
            return [_row_dict(r) for r in rows]

    def drop_session_chart(self, session_id: str, history_index: int, chart_id: str) -> None:
        """Take one standalone chart off a saved reply. A report's own charts stay."""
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

    def claim_session_fold(self, session_id: str) -> datetime | None:
        """窗口已过才认领。次数加一，窗口设为 max(80 秒, backoff)。没有返回值表示没占到。"""
        from ...memory import FOLD_CLAIM_WINDOW_SECONDS, fold_backoff_seconds, unfolded_tokens

        with self.tx() as s:
            row = s.get(orm.ChatSession, session_id, with_for_update=True)
            if row is None:
                return None
            now = utcnow()
            if row.fold_not_before is not None and row.fold_not_before > now:
                return None
            failures = int(row.fold_failures or 0) + 1
            until = now + max(timedelta(seconds=FOLD_CLAIM_WINDOW_SECONDS), fold_backoff_seconds(failures))
            row.fold_failures = failures
            row.fold_not_before = until
            row.updated_at = now
            if failures >= 4:
                history = list(row.history or [])
                log.error(
                    "fold still failing session_id=%s failures=%s unfolded_tokens=%s",
                    session_id, failures, unfolded_tokens(history, int(row.folded_through or 0)),
                )
            return until

    def hold_fold_window(self, session_id: str, *, expected_failures: int | None = None) -> datetime | None:
        """开工时只延长窗口，不缩短，也不在窗口已经被清掉之后再造一个。

        次数已经不是这次认领的值时不延长，调用方也不再折这一段。
        """
        from ...memory import FOLD_CLAIM_WINDOW_SECONDS

        with self.tx() as s:
            row = s.get(orm.ChatSession, session_id, with_for_update=True)
            if row is None or row.fold_not_before is None:
                return None
            if expected_failures is not None and int(row.fold_failures or 0) != int(expected_failures):
                return None
            now = utcnow()
            if row.fold_not_before <= now:
                return None
            floor = now + timedelta(seconds=FOLD_CLAIM_WINDOW_SECONDS)
            if row.fold_not_before < floor:
                row.fold_not_before = floor
                row.updated_at = now
            return row.fold_not_before

    def release_fold_claim(self, session_id: str, *, expected_not_before: datetime) -> None:
        """前缀已经不够折。窗口仍是自己开工时的值才清掉。"""
        with self.tx() as s:
            row = s.get(orm.ChatSession, session_id, with_for_update=True)
            if row is None or row.fold_not_before != expected_not_before:
                return
            row.fold_failures = 0
            row.fold_not_before = None
            row.updated_at = utcnow()

    def note_fold_result(
        self, session_id: str, *, folded_through: int, summary: str, failed: bool,
        expected_through: int, expected_not_before: datetime | None = None,
    ) -> bool:
        """写下折叠结果。游标必须仍是这次读到的值，否则这一写作废。

        次数在认领时已经加过。失败只在窗口仍是开工时写下的值时改退避，不再加次数。
        对不上就不动次数和窗口。
        """
        from ...memory import fold_backoff_seconds

        with self.tx() as s:
            row = s.get(orm.ChatSession, session_id, with_for_update=True)
            if row is None or int(row.folded_through or 0) != int(expected_through):
                return False
            now = utcnow()
            if failed:
                if expected_not_before is None or row.fold_not_before != expected_not_before:
                    return False
                row.fold_not_before = now + fold_backoff_seconds(int(row.fold_failures or 0))
                row.updated_at = now
                return True
            if folded_through > int(row.folded_through or 0):
                row.folded_through = folded_through
            text = summary or ""
            if text != (row.summary or ""):
                row.summary = text or None
            row.fold_failures = 0
            row.fold_not_before = None
            row.updated_at = now
            return True

    def delete_session(self, id: str) -> None:
        """Remove the chat. What it filed stays: the order, the agreement, the write-up.

        A memory or query log that pointed here keeps its row and loses the link.
        The order stays because `po_id` points from the chat at the order, not the other way.
        """
        with self.tx() as s:
            row = s.get(orm.ChatSession, id)
            if row is None:
                raise KeyError(f"session {id} not found")
            s.delete(row)

    def purge_session(self, id: str) -> None:
        """Remove the chat and the records it filed.

        That is the order on `po_id`, agreements named in the transcript, and write-ups
        tied to this chat. Rules derived from those agreements go with them. A memory or
        query log keeps its row and loses the link. Another chat's records stay.
        """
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
            # The chat points at the order. Clear that before the order row goes.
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
