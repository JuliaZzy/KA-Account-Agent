"""采购单、明细与订单事件。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ...schemas import PurchaseOrder
from .. import orm
from .support import _row_dict, utcnow


class OrderMixin:
    def insert_po(self, po: PurchaseOrder, items: list[dict[str, Any]], rule_snapshot: list[dict[str, Any]]) -> None:
        ts = utcnow()
        with self.tx() as s:
            s.add(orm.PurchaseOrder(**po.model_dump(), created_at=ts, updated_at=ts))
            s.flush()  # 订单明细与快照引用主表。
            s.add_all(orm.PurchaseOrderItem(po_id=po.id, **{k: i[k] for k in ("product_id", "sku", "product_name", "quantity", "case_price", "line_total", "case_pack")}) for i in items)
            if rule_snapshot:
                s.add(orm.PoRuleEvaluation(po_id=po.id, evaluation_context="submission", submit_cycle_version=po.submit_cycle_version, snapshot=rule_snapshot, created_at=ts))

    def po(self, id: str) -> PurchaseOrder | None:
        with self.tx() as s:
            row = s.get(orm.PurchaseOrder, id)
            return PurchaseOrder(**_row_dict(row)) if row else None

    def po_items(self, id: str) -> list[dict[str, Any]]:
        with self.tx() as s:
            return [_row_dict(r) for r in s.scalars(select(orm.PurchaseOrderItem).where(orm.PurchaseOrderItem.po_id == id).order_by(orm.PurchaseOrderItem.id))]

    def list_pos(self, partnership_id: str | None = None) -> list[PurchaseOrder]:
        with self.tx() as s:
            q = select(orm.PurchaseOrder)
            if partnership_id:
                q = q.where(orm.PurchaseOrder.partnership_id == partnership_id)
            return [PurchaseOrder(**_row_dict(r)) for r in s.scalars(q.order_by(orm.PurchaseOrder.created_at.desc(), orm.PurchaseOrder.po_number.desc()))]

    def recent_order_terms(self, partnership_id: str) -> list[dict[str, str]]:
        """只为当前合作关系提供最近三单的条款，供对话询问是否沿用。"""
        po = orm.PurchaseOrder
        with self.tx() as s:
            query = (
                select(po.payment_terms, po.incoterms, po.shipping_method)
                .where(po.partnership_id == partnership_id, po.submitted_at.is_not(None), po.status != "cancelled")
                .order_by(po.submitted_at.desc(), po.id.desc()).limit(3)
            )
            return [dict(row) for row in s.execute(query).mappings()]

    def count_submitted_pos(self, partnership_id: str, since: date | None = None) -> int:
        """按 UTC 零点计算指定日期以来已提交的订单数。"""
        with self.tx() as s:
            q = select(func.count()).select_from(orm.PurchaseOrder).where(
                orm.PurchaseOrder.partnership_id == partnership_id, orm.PurchaseOrder.submitted_at.is_not(None),
            )
            if since:
                q = q.where(orm.PurchaseOrder.submitted_at >= datetime(since.year, since.month, since.day, tzinfo=UTC))
            return int(s.scalar(q) or 0)

    def update_po(self, id: str, **fields: Any) -> None:
        with self.tx() as s:
            row = s.get(orm.PurchaseOrder, id)
            if row is None:
                raise KeyError(f"purchase order {id} not found")
            for k, v in fields.items():
                setattr(row, k, v)
            row.updated_at = utcnow()

    def order_for_confirm(self, session_id: str, confirm_token: str) -> PurchaseOrder | None:
        """这张会话上，该确认令牌已经对应的订单。对不上则没有。"""
        with self.tx() as s:
            return _order_for_confirm(s, session_id, confirm_token)

    def commit_confirmed_order(
        self,
        *,
        session_id: str,
        confirm_token: str,
        po: PurchaseOrder,
        items: list[dict[str, Any]],
        rule_snapshot: list[dict[str, Any]],
        event: dict[str, Any],
    ) -> tuple[PurchaseOrder, bool] | None:
        """消费令牌、写入订单和明细、把会话指到这张订单，一次提交。

        返回 (订单, 是否本次新建)。令牌已经有订单时返回那张，不再插第二张。
        会话上没有这个令牌、也没有对应订单时返回 None。中途失败则整段回滚，令牌仍在。
        """
        try:
            with self.tx() as s:
                written = _commit_confirmed_order(
                    s, session_id=session_id, confirm_token=confirm_token, po=po,
                    items=items, rule_snapshot=rule_snapshot, event=event,
                )
        except IntegrityError as err:
            if not _confirm_token_conflict(err):
                raise
            return self._replay_confirm(session_id, confirm_token)
        return written

    def _replay_confirm(self, session_id: str, confirm_token: str) -> tuple[PurchaseOrder, bool] | None:
        with self.tx() as s:
            found = _order_for_confirm(s, session_id, confirm_token)
            return (found, False) if found is not None else None

    def add_po_event(self, po_id: str, kind: str, data: dict[str, Any]) -> None:
        with self.tx() as s:
            s.add(orm.PoEvent(po_id=po_id, kind=kind, data=data, created_at=utcnow()))

    def po_events(self, po_id: str) -> list[dict[str, Any]]:
        with self.tx() as s:
            rows = s.scalars(select(orm.PoEvent).where(orm.PoEvent.po_id == po_id).order_by(orm.PoEvent.id)).all()
            return [{"kind": r.kind, "data": r.data, "created_at": r.created_at} for r in rows]


def _order_for_confirm(s: Any, session_id: str, confirm_token: str) -> PurchaseOrder | None:
    po = s.scalars(select(orm.PurchaseOrder).where(orm.PurchaseOrder.confirm_token == confirm_token)).first()
    if po is None:
        return None
    session = s.get(orm.ChatSession, session_id)
    if session is None:
        return None
    if session.po_id == po.id or session.confirm_token == confirm_token:
        return PurchaseOrder(**_row_dict(po))
    return None


def _commit_confirmed_order(
    s: Any,
    *,
    session_id: str,
    confirm_token: str,
    po: PurchaseOrder,
    items: list[dict[str, Any]],
    rule_snapshot: list[dict[str, Any]],
    event: dict[str, Any],
) -> tuple[PurchaseOrder, bool] | None:
    ts = utcnow()
    session = s.get(orm.ChatSession, session_id, with_for_update=True)
    if session is None:
        return None
    existing = s.scalars(
        select(orm.PurchaseOrder).where(orm.PurchaseOrder.confirm_token == confirm_token)
    ).first()
    if existing is not None:
        if session.po_id != existing.id and session.confirm_token != confirm_token:
            return None
        _link_session(session, existing.id, ts)
        return PurchaseOrder(**_row_dict(existing)), False
    if session.confirm_token != confirm_token:
        return None
    s.add(orm.PurchaseOrder(**po.model_dump(), confirm_token=confirm_token, created_at=ts, updated_at=ts))
    s.flush()
    s.add_all(orm.PurchaseOrderItem(po_id=po.id, **_item_fields(i)) for i in items)
    if rule_snapshot:
        s.add(orm.PoRuleEvaluation(
            po_id=po.id, evaluation_context="submission", submit_cycle_version=po.submit_cycle_version,
            snapshot=rule_snapshot, created_at=ts,
        ))
    s.add(orm.PoEvent(po_id=po.id, kind="submitted", data=event, created_at=ts))
    _link_session(session, po.id, ts)
    stored = s.get(orm.PurchaseOrder, po.id)
    return PurchaseOrder(**_row_dict(stored)), True


_ITEM_FIELDS = ("product_id", "sku", "product_name", "quantity", "case_price", "line_total", "case_pack")


def _item_fields(item: dict[str, Any]) -> dict[str, Any]:
    return {key: item[key] for key in _ITEM_FIELDS}


def _link_session(session: Any, po_id: str, ts: datetime) -> None:
    if session.po_id == po_id and session.stage == "submitted" and session.confirm_token is None:
        return
    session.confirm_token = None
    session.confirmed_at = session.confirmed_at or ts
    session.stage = "submitted"
    session.po_id = po_id
    session.updated_at = ts


def _confirm_token_conflict(err: IntegrityError) -> bool:
    orig = getattr(err, "orig", None)
    diag = getattr(orig, "diag", None)
    name = getattr(diag, "constraint_name", None) if diag is not None else None
    return name == "uq_purchase_orders_confirm_token" or "uq_purchase_orders_confirm_token" in str(orig)
