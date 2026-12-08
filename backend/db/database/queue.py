"""发布、执行重试与死信。

outbox 的次数和错误只属于消息发布。业务失败、基础设施等待、进程丢失计数存于 run。
每次执行重排创建新的 outbox，发布预算从零开始；发布失败不会改变执行预算。
"""

from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ...resilience import to_error_json
from ...resilience.attempts import MAX_ATTEMPTS
from ...resilience.decision import RecoveryContext, decide
from ...run_policy import expired
from ...services.run_names import OutboxStatus, RunStatus, RunType, StepEvent
from .. import orm
from ..outcome import Outcome, over_duration_outcome
from .support import _row_dict, utcnow

# 执行失败共三次总尝试：首次加两次重排，发布预算另计。
EXECUTION_MAX_ATTEMPTS = MAX_ATTEMPTS
# 从创建算起超过这段时间就不再重试。排队加上重试会把整份月报拖住。
RETRY_WALL = timedelta(seconds=45)
# 进程丢失使用独立的持久化计数，避免有毒任务反复杀死 worker。
WORKER_LOST_MAX_ATTEMPTS = MAX_ATTEMPTS


class QueueMixin:
    def purge_dispatched_outbox(self, older_than: datetime, limit: int = 1000) -> int:
        """仅删除 run 已终态的旧 dispatched 行。

        使用 SKIP LOCKED 避免阻塞派发，不能删除仍在排队任务的唯一投递证据。
        """
        terminal = {
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }
        active_run = select(orm.AgentRun.id).where(
            orm.AgentRun.id == orm.OutboxJob.payload_json["run_id"].as_string(),
            orm.AgentRun.status.not_in(terminal),
        ).exists()
        with self.tx() as s:
            jobs = list(s.scalars(
                select(orm.OutboxJob)
                .where(
                    orm.OutboxJob.status == OutboxStatus.DISPATCHED,
                    orm.OutboxJob.dispatch_at < older_than,
                    ~active_run,
                )
                .order_by(orm.OutboxJob.dispatch_at, orm.OutboxJob.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            ))
            removed = 0
            for job in jobs:
                if job.job_type == "execute_run":
                    payload = job.payload_json if isinstance(job.payload_json, dict) else {}
                    run_id = payload.get("run_id")
                    run = s.get(orm.AgentRun, run_id) if isinstance(run_id, str) else None
                    if run is not None and run.status not in terminal:
                        continue
                s.delete(job)
                removed += 1
            s.flush()
            return removed

    def record_worker_loss_redelivery(
        self, run_id: str, *, max_attempts: int = WORKER_LOST_MAX_ATTEMPTS,
    ) -> tuple[str, list[str]]:
        """持久化 broker 重投次数，反复丢失的任务进入死信。

        仅本次写入终态时返回 run id，调用方在提交后通知父任务。
        """
        now = utcnow()
        with self.tx() as s:
            run = s.scalars(
                select(orm.AgentRun).where(orm.AgentRun.id == run_id).with_for_update()
            ).first()
            if run is None or run.status in (
                RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.WAITING_FOR_USER,
            ):
                return "ack", []
            count = int(run.worker_loss_redeliveries) + 1
            run.worker_loss_redeliveries = count
            error = {
                "kind": "worker_lost",
                "code": "WORKER_LOST_REDELIVERY",
                "message": "Celery redelivered the task after worker loss",
                "worker_loss_redeliveries": count,
            }
            if count < max_attempts:
                s.flush()
                return "continue", []
            if run.status == RunStatus.QUEUED:
                self._transition(
                    s, run, RunStatus.RUNNING, {"reason": "worker_lost_dead_letter"}, now,
                    actor_type="sweeper", actor_id="worker-loss",
                )
            terminal: list[str] = []
            if run.status in (RunStatus.RUNNING, RunStatus.WAITING_FOR_TASKS):
                self._fail_locked_run(
                    s, run, error, "dead_letter", now,
                    actor_type="sweeper", actor_id="worker-loss", attempts=count,
                )
                terminal.append(run.id)
            s.flush()
            return "dead_letter", terminal

    def exhaust_delivery_wait(self, run_id: str, attempts: int) -> bool:
        """领取前等待用尽时原子收尾，不能关闭已被其他 worker 认领的 run。"""
        now = utcnow()
        with self.tx() as s:
            run = s.scalars(select(orm.AgentRun).where(
                orm.AgentRun.id == run_id, orm.AgentRun.status == RunStatus.QUEUED,
            ).with_for_update()).first()
            if run is None:
                return False
            self._transition(s, run, RunStatus.RUNNING, {"reason": "delivery_wait_exhausted"}, now)
            self._write_terminal(s, run, Outcome(kind="failed", reason="delivery_wait_exhausted",
                error={"kind": "permanent", "code": "RETRY_ATTEMPTS_EXHAUSTED", "message": "delivery wait exhausted"},
                dead_letter=True), now, attempts=attempts)
            return True

    def defer_pending_outbox(self, outbox_id: str, seconds: int = 5) -> None:
        """推迟一条 pending 消息，避免阻塞扫描队首，但不重置等待起点。"""
        now = utcnow()
        with self.tx() as s:
            job = s.scalars(
                select(orm.OutboxJob)
                .where(orm.OutboxJob.id == outbox_id, orm.OutboxJob.status == OutboxStatus.PENDING)
                .with_for_update()
            ).first()
            if job is None:
                return
            job.next_attempt_at = now + timedelta(seconds=seconds)

    def find_pending_outbox_jobs(self, limit: int = 100) -> list[dict[str, Any]]:
        """按到期时间读取 pending outbox，最早到期的在前。"""
        now = utcnow()
        with self.tx() as s:
            rows = s.scalars(
                select(orm.OutboxJob)
                .where(orm.OutboxJob.status == OutboxStatus.PENDING, orm.OutboxJob.next_attempt_at <= now)
                .order_by(orm.OutboxJob.next_attempt_at)
                .limit(limit)
            )
            return [_row_dict(row) for row in rows]

    def mark_outbox_retry(self, outbox_id: str, error: str | BaseException) -> tuple[dict[str, Any] | None, list[str]]:
        """发布失败后推迟 pending 消息，第三次失败收尾。

        queued 先转 running，再通过统一出口写 failed 与死信；返回本次终态 id，
        由调用方在事务提交后通知父任务。
        """
        now = utcnow()
        detail = to_error_json(error) if isinstance(error, BaseException) else {"message": error}
        cap_seconds = timedelta(minutes=15).total_seconds()
        with self.tx() as s:
            # 先锁 run 再锁 outbox，与重排和发布完成事务保持相同锁序。
            peeked = s.get(orm.OutboxJob, outbox_id)
            if peeked is None or peeked.status != OutboxStatus.PENDING:
                return None, []
            payload = peeked.payload_json if isinstance(peeked.payload_json, dict) else {}
            run_id = payload.get("run_id")
            run = None
            if isinstance(run_id, str):
                run = s.scalars(
                    select(orm.AgentRun).where(orm.AgentRun.id == run_id).with_for_update()
                ).first()
            job = s.scalars(
                select(orm.OutboxJob).where(orm.OutboxJob.id == outbox_id).with_for_update()
            ).first()
            if job is None or job.status != OutboxStatus.PENDING:
                return None, []
            attempts = int(job.attempts) + 1
            job.attempts = attempts
            job.last_error_json = detail
            exhausted = attempts >= int(job.max_attempts)
            if isinstance(error, BaseException):
                exhausted = exhausted or decide(detail, RecoveryContext()).action == "fail"
            if exhausted:
                job.status = OutboxStatus.FAILED
                terminal: list[str] = []
                # queued 没有直达 failed 的状态边，先经过 running 再统一收尾。
                if run is not None and run.status == RunStatus.QUEUED:
                    failure = detail if isinstance(error, BaseException) else {"kind": "dead_letter", "message": error}
                    self._transition(
                        s, run, RunStatus.RUNNING, {"reason": "outbox_dead_letter"}, now,
                        actor_type="dispatcher", actor_id="outbox",
                    )
                    self._write_terminal(
                        s, run, Outcome(
                            kind="failed", error=failure, reason="dead_letter", dead_letter=True,
                        ), now, actor_type="dispatcher", actor_id="outbox", attempts=attempts,
                    )
                    terminal.append(run.id)
                s.flush()
                return _row_dict(job), terminal
            delay_seconds = min(cap_seconds, 2 ** (attempts - 1))
            job.next_attempt_at = now + timedelta(seconds=delay_seconds)
            s.flush()
            return _row_dict(job), []

    def list_dead_letter_jobs(self, original_job_id: str) -> list[dict[str, Any]]:
        """按创建时间查询原始消息或 run 对应的死信。"""
        with self.tx() as s:
            rows = s.scalars(
                select(orm.DeadLetterJob)
                .where(orm.DeadLetterJob.original_job_id == original_job_id)
                .order_by(orm.DeadLetterJob.created_at, orm.DeadLetterJob.id)
            )
            return [_row_dict(row) for row in rows]

    def mark_outbox_dispatched(self, outbox_id: str) -> dict[str, Any] | None:
        """发布成功后在独立事务中标记 dispatched。

        先锁 run 再锁 outbox，与 schedule_retry 相同，避免并发重排造成死锁。
        """
        now = utcnow()
        with self.tx() as s:
            peeked = s.get(orm.OutboxJob, outbox_id)
            if peeked is None or peeked.status != OutboxStatus.PENDING:
                return None
            payload = peeked.payload_json if isinstance(peeked.payload_json, dict) else {}
            run_id = payload.get("run_id")
            if not isinstance(run_id, str):
                return None
            run = s.scalars(
                select(orm.AgentRun).where(orm.AgentRun.id == run_id).with_for_update()
            ).first()
            if run is None:
                return None
            job = s.scalars(
                select(orm.OutboxJob).where(orm.OutboxJob.id == outbox_id).with_for_update()
            ).first()
            if job is None or job.status != OutboxStatus.PENDING:
                return None
            job.status = OutboxStatus.DISPATCHED
            job.dispatch_at = now
            self._append_event(s, run_id, StepEvent.RUN_ENQUEUED, {"outbox_job_id": job.id}, now)
            s.flush()
            return _row_dict(job)

    def schedule_retry(
        self,
        run_id: str,
        error: dict[str, Any],
        delays: tuple[timedelta, ...],
        *,
        lease_owner: str,
        spend_attempt: bool = True,
        delay: timedelta | None = None,
        attempt_limit: int | None = None,
    ) -> str | None:
        """分别记录业务失败或基础设施等待，重排与计数在同一事务提交。

        spend_attempt=False 不消耗业务次数；delay 可覆盖基础设施退避。
        本次认领值必须匹配且租约未过期；拿锁后检查取消和截止时间。
        拒绝过期或旧认领时不修改状态、预算、回复、事件或 outbox。
        """
        with self.tx() as s:
            run = self._lock_running_run(s, run_id, lease_owner)
            # 时间必须在拿到行锁之后读取，不能使用等待锁之前的旧时间。
            now = utcnow()
            if run is None or run.lease_expires_at is None or run.lease_expires_at <= now:
                return None
            if run.cancel_requested_at is not None or expired(_row_dict(run), now):
                self._write_terminal(
                    s, run, over_duration_outcome(run.cancel_requested_at is not None), now,
                )
                return "dead_letter"
            if (
                run.run_type in (RunType.DATA, RunType.TOOL)
                and run.created_at is not None
                and now - run.created_at >= RETRY_WALL
            ):
                error = {**error, "reason": "retry_wall"}
                self._write_terminal(s, run, Outcome(
                    kind="failed", error=error, reason="retry_wall", dead_letter=True,
                ), now)
                return "dead_letter"
            if not spend_attempt:
                if error.get("kind") == "capacity" and run.capacity_wait_since is None:
                    run.capacity_wait_since = now
                infrastructure_attempts = int(run.infrastructure_attempts) + 1
                run.infrastructure_attempts = infrastructure_attempts
                error = {**error, "infrastructure_attempts": infrastructure_attempts}
                total = int(run.execution_failures) + infrastructure_attempts
                decision = decide(error, RecoveryContext(remaining=EXECUTION_MAX_ATTEMPTS - total))
                if total >= (EXECUTION_MAX_ATTEMPTS if attempt_limit is None else attempt_limit):
                    self._write_terminal(s, run, Outcome(
                        kind="failed", error=error, reason="dead_letter", dead_letter=True,
                    ), now, attempts=total)
                    return "dead_letter"
                if delay is not None:
                    if run.deadline_at is not None and delay >= run.deadline_at - now:
                        self._write_terminal(s, run, over_duration_outcome(False), now, attempts=total)
                        return "dead_letter"
                    when = now + delay
                else:
                    base_seconds = max(1.0, delays[0].total_seconds()) if delays else 1.0
                    backoff = min(60.0, base_seconds * (2 ** min(infrastructure_attempts - 1, 6)))
                    jittered = max(0.05, random.uniform(0.0, backoff))
                    when = now + timedelta(seconds=jittered)
                if run.deadline_at is not None and when >= run.deadline_at:
                    self._write_terminal(s, run, over_duration_outcome(False), now, attempts=total)
                    return "dead_letter"
                run.output_json = {"text": "", "generation_id": uuid.uuid4().hex}
                self._add_execute_outbox(
                    s, run, now, available_at=when, reason="superseded_by_retry",
                )
                self._transition(
                    s, run, RunStatus.QUEUED,
                    {"kind": "infrastructure", "available_at": when.isoformat(), "error": error,
                     "handling": decision.record(remaining=EXECUTION_MAX_ATTEMPTS - total,
                                                  wait_seconds=(when - now).total_seconds())},
                    now, error=error,
                )
                s.flush()
                return "retry"
            attempts = int(run.execution_failures) + 1
            run.execution_failures = attempts
            # 所有执行失败共用三次总尝试，业务和基础设施错误切换不能重置额度。
            limit = EXECUTION_MAX_ATTEMPTS if attempt_limit is None else attempt_limit
            total = attempts + int(run.infrastructure_attempts)
            if total >= limit:
                self._write_terminal(
                    s, run, Outcome(
                        kind="failed", error=error, reason="dead_letter", dead_letter=True,
                    ), now, attempts=total,
                )
                s.flush()
                return "dead_letter"
            run.output_json = {"text": "", "generation_id": uuid.uuid4().hex}
            when = now + delays[min(attempts, len(delays)) - 1]
            if run.deadline_at is not None and when >= run.deadline_at:
                self._write_terminal(s, run, over_duration_outcome(False), now, attempts=total)
                return "dead_letter"
            self._add_execute_outbox(
                s, run, now, available_at=when, reason="superseded_by_retry",
            )
            self._transition(
                s, run, RunStatus.QUEUED,
                {"attempts": attempts, "available_at": when.isoformat(), "error": error,
                 "handling": decide(error, RecoveryContext(remaining=limit - total)).record(
                     remaining=limit - total, wait_seconds=(when - now).total_seconds())},
                now, error=error,
            )
            s.flush()
            return "retry"

    def _lock_running_run(self, s: Session, run_id: str, lease_owner: str) -> orm.AgentRun | None:
        """只锁住本次认领仍持有的 run，空认领值也不能绕过校验。"""
        if not lease_owner:
            return None
        return s.scalars(
            select(orm.AgentRun)
            .where(
                orm.AgentRun.id == run_id, orm.AgentRun.status == RunStatus.RUNNING,
                orm.AgentRun.lease_owner == lease_owner,
            )
            .with_for_update()
        ).first()

    def _latest_execute_outbox(self, s: Session, run_id: str) -> orm.OutboxJob | None:
        return s.scalars(
            select(orm.OutboxJob)
            .where(
                orm.OutboxJob.job_type == "execute_run",
                orm.OutboxJob.payload_json["run_id"].as_string() == run_id,
            )
            .order_by(orm.OutboxJob.created_at.desc())
            .limit(1)
            .with_for_update()
        ).first()

    def record_plan_failure(self, run_id: str, error: dict[str, Any]) -> None:
        """记一条计划不可用的事件。对话还要继续回答，所以这不是死信。"""
        now = utcnow()
        with self.tx() as s:
            run = s.get(orm.AgentRun, run_id)
            if run is None:
                return
            self._append_event(s, run_id, "plan.unusable", error, now)

    def _dead_letter(
        self, s: Session, run: orm.AgentRun, error: dict[str, Any], now: datetime, *, attempts: int,
    ) -> None:
        error = dict(error)
        call_id = self._latest_failed_model_call(s, run.id)
        if call_id:
            error["failed_model_call_id"] = call_id
        box = self._latest_execute_outbox(s, run.id)
        if box is not None and isinstance(box.payload_json, dict):
            payload = dict(box.payload_json)
            box.status = OutboxStatus.FAILED
        else:
            payload = self._execute_payload(run)
        # 终态后关闭同一 run 遗留的待发布消息，避免重复消息触发无效投递。
        s.execute(update(orm.OutboxJob).where(
            orm.OutboxJob.job_type == "execute_run",
            orm.OutboxJob.payload_json["run_id"].as_string() == run.id,
            orm.OutboxJob.status == OutboxStatus.PENDING,
        ).values(status=OutboxStatus.FAILED))
        # 每个 run 只有一封死信，唯一键不依赖最近的 outbox。

        s.execute(pg_insert(orm.DeadLetterJob).values(
            id=f"dlj_{uuid.uuid4().hex}",
            original_job_id=run.id,
            job_type="execute_run",
            payload_json=payload,
            attempts=attempts,
            error_json=error,
            created_at=now,
        ).on_conflict_do_nothing(constraint="uq_dead_letter_original_job"))

    @staticmethod
    def _latest_failed_model_call(s: Session, run_id: str) -> str | None:
        """放弃这条 Run 时，指向最近一次失败的模型调用。没有就空着。"""
        row = s.scalars(
            select(orm.ModelCall)
            .where(orm.ModelCall.run_id == run_id, orm.ModelCall.status == "failed")
            .order_by(orm.ModelCall.created_at.desc(), orm.ModelCall.id.desc())
            .limit(1)
        ).first()
        return None if row is None else row.id

    def _fail_locked_run(
        self,
        s: Session,
        run: orm.AgentRun,
        error: dict[str, Any],
        reason: str,
        now: datetime,
        *,
        actor_type: str = "worker",
        actor_id: str | None = None,
        attempts: int | None = None,
    ) -> None:
        """对本事务已锁定的行统一收尾，死信也由 _write_terminal 同事务写入。"""
        self._write_terminal(
            s, run, Outcome(
                kind="failed", error=error, reason=reason, dead_letter=True,
            ), now, actor_type=actor_type, actor_id=actor_id, attempts=attempts,
        )
