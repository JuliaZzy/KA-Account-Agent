"""恢复动作账本、embedding 预算预留和死信处置事务；对外仍只通过 Database。"""

import uuid
from typing import Any

from sqlalchemy import func, select

from ...resilience.decision import POLICY_VERSION
from ...run_policy import expired
from ...services.run_names import RunStatus
from .. import orm
from .support import _row_dict, utcnow


class RecoveryMixin:
    def record_recovery_action(
        self, run_id: str, error: dict[str, Any], decision: dict[str, Any], *, content_repair: bool = False,
    ) -> None:
        with self.tx() as s:
            run = self._lock_run(s, run_id)
            if (run is None or run.status != RunStatus.RUNNING or run.cancel_requested_at is not None
                    or expired(_row_dict(run), utcnow())):
                return
            if content_repair:
                run.content_repairs += 1
            self._append_event(s, run_id, "recovery.decided", {
                "error": error, **decision,
                "budgets": {"content_repairs": run.content_repairs,
                            "execution_failures": run.execution_failures,
                            "infrastructure_attempts": run.infrastructure_attempts},
            }, utcnow())

    def reserve_embedding_attempt(self, run_id: str) -> bool:
        """发送前原子扣除调用预算；崩溃或失败都不归还，避免并发超发。"""
        with self.tx() as s:
            run = self._lock_run(s, run_id)
            if (run is None or run.status != RunStatus.RUNNING or run.cancel_requested_at is not None
                    or expired(_row_dict(run), utcnow())):
                return False
            calls = s.scalar(select(func.count()).select_from(orm.ModelCall).where(
                orm.ModelCall.run_id == run_id, orm.ModelCall.provider != "embedding",
            )) or 0
            tokens = s.scalar(select(func.coalesce(func.sum(orm.UsageRecord.total_tokens), 0)).where(
                orm.UsageRecord.run_id == run_id,
            )) or 0
            if ((run.max_model_calls is not None and calls + run.embedding_attempts >= run.max_model_calls)
                    or (run.max_tokens is not None and tokens >= run.max_tokens)):
                return False
            run.embedding_attempts += 1
            return True

    def dead_letter_queue(self, org_id: str, disposition: str | None = None) -> list[dict[str, Any]]:
        with self.tx() as s:
            query = select(orm.DeadLetterJob).join(
                orm.AgentRun, orm.AgentRun.id == orm.DeadLetterJob.original_job_id,
            ).where(orm.AgentRun.org_id == org_id)
            if disposition is not None:
                query = query.where(orm.DeadLetterJob.disposition == disposition)
            return [_row_dict(row) for row in s.scalars(query.order_by(
                orm.DeadLetterJob.created_at.desc(), orm.DeadLetterJob.id,
            ).limit(100))]

    def dispose_dead_letter(
        self, org_id: str, user_id: str, job_id: str, action: str, note: str,
    ) -> dict[str, Any] | None:
        """加锁后处置，创建新 run 与处置记录同事务提交；重复 replay 不会创建第二条。"""
        if action not in {"handled", "discarded", "review", "replayed"}:
            raise ValueError("未知死信处置动作")
        with self.tx() as s:
            job = s.scalars(select(orm.DeadLetterJob).join(
                orm.AgentRun, orm.AgentRun.id == orm.DeadLetterJob.original_job_id,
            ).where(orm.DeadLetterJob.id == job_id, orm.AgentRun.org_id == org_id).with_for_update(
                of=orm.DeadLetterJob,
            )).first()
            if job is None:
                return None
            if job.disposition == action:
                return _row_dict(job)
            if job.disposition not in {"pending", "review"}:
                raise ValueError("死信已处置，不能覆盖原处置结果")
            now = utcnow()
            source = s.get(orm.AgentRun, job.original_job_id)
            if action == "replayed":
                if source.status not in {RunStatus.FAILED, RunStatus.CANCELLED}:
                    raise ValueError("原任务尚未失败，不能重放")
                replay = self._insert_queued_run(
                    s, run_id=f"run_{uuid.uuid4().hex}", org_id=org_id, user_id=user_id,
                    run_type=source.run_type, idempotency_key=f"dead-letter:{job.id}",
                    run_input=dict(source.input_json or {}), now=now, parent_run_id=source.id,
                    max_model_calls=source.max_model_calls, max_tokens=source.max_tokens,
                    max_tool_calls=source.max_tool_calls, max_duration_seconds=source.max_duration_seconds,
                )
                replay.replay_source_run_id = source.replay_source_run_id or source.id
                job.replay_run_id = replay.id
            job.disposition = action
            job.disposition_by = user_id
            job.disposition_note = note
            job.disposition_at = now
            s.add(orm.AuditLog(
                id=f"audit_{uuid.uuid4().hex}", org_id=org_id, user_id=user_id,
                run_id=source.id, action="dead_letter.disposed", target_type="dead_letter",
                target_id=job.id, metadata_json={"action": action, "note": note,
                    "replay_run_id": job.replay_run_id, "policy_version": POLICY_VERSION}, created_at=now,
            ))
            self._append_event(s, source.id, "dead_letter.disposed", {
                "action": action, "replay_run_id": job.replay_run_id, "policy_version": POLICY_VERSION,
            }, now)
            s.flush()
            return _row_dict(job)

    def recovery_facts(self, org_id: str) -> dict[str, int]:
        with self.tx() as s:
            run = orm.AgentRun
            counts = s.execute(select(
                func.coalesce(func.sum(run.infrastructure_attempts), 0),
                func.coalesce(func.sum(run.execution_failures), 0),
                func.coalesce(func.sum(run.content_repairs), 0),
                func.coalesce(func.sum(run.embedding_attempts), 0),
                func.coalesce(func.sum(run.worker_loss_redeliveries), 0),
            ).where(run.org_id == org_id)).one()
            pending = s.scalar(select(func.count()).select_from(orm.DeadLetterJob).join(
                run, run.id == orm.DeadLetterJob.original_job_id,
            ).where(run.org_id == org_id, orm.DeadLetterJob.disposition.in_(("pending", "review")))) or 0
            return dict(zip(("infrastructure", "business", "content", "embedding", "worker_loss"), counts, strict=True)) | {
                "dead_letters_pending": pending,
            }
