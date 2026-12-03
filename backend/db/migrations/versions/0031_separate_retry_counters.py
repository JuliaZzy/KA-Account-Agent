"""拆分 run 执行计数与 outbox 发布预算

Revision ID: 14135f7a1160
Revises: 0030
Create Date: 2026-11-29 03:04:56.663039
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '14135f7a1160'
down_revision = '0030'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('agent_runs', sa.Column('execution_failures', sa.Integer(), server_default='0', nullable=False))
    op.add_column('agent_runs', sa.Column('infrastructure_attempts', sa.Integer(), server_default='0', nullable=False))
    op.add_column('agent_runs', sa.Column('worker_loss_redeliveries', sa.Integer(), server_default='0', nullable=False))

    # 事件是追加账本，用事件条数恢复执行次数，避免复制已经混入发布失败的旧 attempts。
    op.execute("""
        UPDATE agent_runs AS r SET
            execution_failures = counts.business,
            infrastructure_attempts = counts.infrastructure
        FROM (
            SELECT run_id,
                count(*) FILTER (WHERE payload_json ? 'attempts') AS business,
                count(*) FILTER (WHERE payload_json ->> 'kind' = 'infrastructure') AS infrastructure
            FROM run_events WHERE event_type = 'run.retry_scheduled'
            GROUP BY run_id
        ) AS counts WHERE r.id = counts.run_id
    """)
    # 旧版进程丢失只有最近的错误快照；尽量保留仍可恢复的最大值，不猜测已被覆盖的历史。
    op.execute("""
        UPDATE agent_runs AS r SET worker_loss_redeliveries = counts.n
        FROM (
            SELECT payload_json ->> 'run_id' AS run_id,
                max((last_error_json ->> 'worker_loss_redeliveries')::integer) AS n
            FROM outbox_jobs
            WHERE job_type = 'execute_run'
                AND last_error_json ->> 'worker_loss_redeliveries' ~ '^[0-9]{1,9}$'
            GROUP BY payload_json ->> 'run_id'
        ) AS counts WHERE r.id = counts.run_id
    """)
    op.execute("""
        UPDATE agent_runs SET worker_loss_redeliveries = greatest(
            worker_loss_redeliveries, (error_json ->> 'worker_loss_redeliveries')::integer
        ) WHERE error_json ->> 'worker_loss_redeliveries' ~ '^[0-9]{1,9}$'
    """)
    # 旧执行 outbox 的混合次数无法精确拆解；只给仍待发布的记录重新分配纯发布预算。
    # 已结束的历史 outbox 原样保留，不能把其旧 attempts 当作新的执行计数。
    op.execute("""
        UPDATE outbox_jobs SET attempts = 0, max_attempts = 10, last_error_json = NULL
        WHERE job_type = 'execute_run' AND max_attempts = 3 AND status = 'pending'
    """)


def downgrade() -> None:
    op.drop_column('agent_runs', 'worker_loss_redeliveries')
    op.drop_column('agent_runs', 'infrastructure_attempts')
    op.drop_column('agent_runs', 'execution_failures')
