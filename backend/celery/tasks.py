"""Compose 里 `worker` / `title-worker` 服务执行的任务。

从 `backend.celery.worker` 引入 `celery`，用 `@celery.task` 装饰。
worker 启动时会通过 `celery.conf.include` 加载本模块。
API 侧用 `task.delay(...)` / `apply_async(..., queue=...)` 入队——该调用在任务实际执行前就会返回。
"""

from __future__ import annotations

import logging
import os
import random
import time
import uuid

from ..memory import FOLD_HARD_LIMIT_SECONDS, FOLD_SOFT_LIMIT_SECONDS
from ..resilience.attempts import MAX_ATTEMPTS, MAX_RETRIES
from .worker import celery

log = logging.getLogger(__name__)


_db = None
_db_pid: int | None = None


def _database():
    """每个 worker 子进程首次使用时创建一份 Database。

    每个任务创建连接池会让空闲 worker 持有大量数据库连接，直到垃圾回收才释放。
    检查 pid 防止 fork 子进程复用父进程已经打开的连接池。
    """
    global _db, _db_pid
    pid = os.getpid()
    if _db is None or _db_pid != pid:
        from ..db import Database

        _db = Database()
        _db_pid = pid
    return _db


@celery.task(
    name="ka_account.fold_session", acks_late=True, max_retries=0,
    soft_time_limit=FOLD_SOFT_LIMIT_SECONDS, time_limit=FOLD_HARD_LIMIT_SECONDS,
)
def fold_session(session_id: str, run_id: str | None = None, failures: int | None = None) -> None:
    """回复已经落库之后再折叠。失败留在任务里，不回到聊天那一轮。"""
    started = time.monotonic()
    from ..services.fold_entry import run_fold

    run_fold(_database(), session_id, run_id, failures, started=started)


@celery.task(name="ka_account.ping")
def ping() -> str:
    """消息往返探活，返回 pong 说明 worker 正在接收任务。"""
    return "pong"


@celery.task(
    bind=True, name="ka_account.execute_run", max_retries=None,
    # 任务跑完再 ack，at-least-once，要求任务本身幂等
    acks_late=True,
    # 若 worker 挂了，则重新入队
    reject_on_worker_lost=True,
)
def execute_run(self, run_id: str, trace_id: str | None = None) -> str:
    """领取前数据库拒绝连接时短暂重试，首次加两次重试。

    此时尚未认领 run，不能直接 ack。抖动让同时被拒绝的 worker 错开重连；
    三次仍连不上就抛出原异常，数据库恢复后的 sweeper 负责补投。
    """
    del trace_id
    from psycopg import OperationalError as PsycopgOperationalError
    from sqlalchemy.exc import OperationalError as SqlOperationalError

    try:
        return _execute_run(self, run_id)
    except (SqlOperationalError, PsycopgOperationalError) as exc:
        if self.request.retries >= DB_CONNECT_MAX_RETRIES:
            raise
        log.warning("execute_run %s: database unavailable, retrying: %s", run_id, exc)
        raise self.retry(countdown=db_retry_countdown(self.request.retries), exc=exc) from exc


DB_CONNECT_MAX_RETRIES = MAX_RETRIES


def db_retry_countdown(retries: int) -> float:
    """首次重试等待 2–6 秒，第二次 4–12 秒，让连接失败的 worker 分散重连。"""
    return (2.0 + random.random() * 4.0) * (retries + 1)


def _execute_run(self, run_id: str) -> str:
    """认领并执行 run；返回后确认消息。

    同会话已有执行时保持 queued，通过 Celery 延迟消息最多再试两次。
    OPEN 走独立标题队列，高峰时首次加两次重试后保留临时标题。
    """
    from ..repositories.run_repository import find_agent_run_by_id
    from ..services.chat_run import execute_chat
    from ..services.entry_guard import queue_enabled
    from ..services.run_names import RunType
    from ..services.run_worker import SoftBusy, work_once
    from ..services.session_title import (
        TITLE_BUSY_MAX_RETRIES,
        title_capacity_busy,
        title_retry_countdown,
    )

    # 若队列未启用，则 30 秒后重试
    db = _database()
    if not queue_enabled():
        if self.request.retries >= MAX_RETRIES:
            return _fail_waiting_run(db, run_id)
        _heartbeat(db, run_id)
        raise self.retry(countdown=30)

    # 进程丢失不会增加 Celery 的 request.retries，必须在数据库单独计数，
    # 才能让反复杀死 worker 的任务最终进入死信。
    if (self.request.delivery_info or {}).get("redelivered"):
        from ..db.database.queue import WORKER_LOST_MAX_ATTEMPTS
        from ..services.run_finalize import after_terminal_row

        outcome, terminal = db.record_worker_loss_redelivery(
            run_id, max_attempts=WORKER_LOST_MAX_ATTEMPTS,
        )
        for closed_id in terminal:
            after_terminal_row(db, closed_id)
        if outcome == "dead_letter":
            return run_id

    row = find_agent_run_by_id(db, run_id)
    is_open = row is not None and row.get("run_type") == RunType.OPEN
    if is_open and title_capacity_busy(db):
        if self.request.retries >= TITLE_BUSY_MAX_RETRIES:
            _skip_open_keep_provisional(db, run_id, worker_id=claim_owner())
            return run_id
        _heartbeat(db, run_id)
        raise self.retry(countdown=title_retry_countdown())

    # 同一进程下次认领也必须使用不同的随机后缀。
    worker_id = claim_owner()

    # SoftBusy 发布延迟重试消息；Celery 确认本次消息，数据库里的 run 仍为 queued。
    try:
        work_once(
            db, worker_id, execute_chat(db), run_id=run_id,
            take_run_gate=not is_open,
        )
    except SoftBusy as e:
        if self.request.retries >= MAX_RETRIES:
            return _fail_waiting_run(db, run_id)
        _heartbeat(db, run_id)
        raise self.retry(countdown=e.countdown) from e
    return run_id


def claim_owner() -> str:
    """本次认领的租约票，保留 pid 便于排查，随机后缀隔离后续认领。"""
    return f"celery:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _heartbeat(db, run_id: str) -> None:
    """写入等待心跳，让 sweeper 知道消息仍由 worker 持有。

    ETA 消息可能被预取到 worker 内存中等待，Redis 队列为空不代表丢失。
    心跳写入失败也不能阻止已经需要安排的重试。
    """
    try:
        db.touch_queue_heartbeat(run_id)
    except Exception:
        log.warning("queue heartbeat failed for run_id=%s", run_id, exc_info=True)


def _skip_open_keep_provisional(db, run_id: str, *, worker_id: str) -> None:
    """高峰下放弃精修，侧边栏保留首条消息生成的临时标题。"""
    from ..db.outcome import Outcome
    from ..repositories.run_repository import RunStatus, claim_chat_turn, find_agent_run_by_id
    from ..services.run_finalize import finalize_run
    from ..services.run_worker import _lease_deadline

    row = find_agent_run_by_id(db, run_id)
    if row is None or row["status"] != RunStatus.QUEUED:
        return
    claimed = claim_chat_turn(db, run_id, worker_id, _lease_deadline())
    if claimed is None:
        return
    finalize_run(
        db, run_id,
        Outcome(kind="succeeded", output={"ok": True, "skipped": "title_busy", "title": None, "tags": []}),
        lease_owner=worker_id,
    )


def _fail_waiting_run(db, run_id: str) -> str:
    """领取前的等待已尝试三次，结束 run 而不再创建新的 Celery 重试链。"""
    from ..services.run_finalize import after_terminal_row

    if db.exhaust_delivery_wait(run_id, MAX_ATTEMPTS):
        after_terminal_row(db, run_id)
    return run_id
