"""所有 Run 的绝对截止时间

Revision ID: 4543af190357
Revises: 14135f7a1160
Create Date: 2026-11-29 03:16:28.922133
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '4543af190357'
down_revision = '14135f7a1160'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('agent_runs', sa.Column('deadline_at', sa.DateTime(timezone=True), nullable=True))

    # 固定迁移时的默认值，不导入未来可能变化的运行策略。
    op.execute("""
        UPDATE agent_runs SET
            max_model_calls = coalesce(max_model_calls, CASE run_type
                WHEN 'chat' THEN 8 WHEN 'open' THEN 4 WHEN 'brand' THEN 8
                WHEN 'contract' THEN 96 WHEN 'report' THEN 96
                WHEN 'review' THEN 32 WHEN 'revise' THEN 32 ELSE 16 END),
            max_tokens = coalesce(max_tokens, CASE run_type
                WHEN 'chat' THEN 32000 WHEN 'open' THEN 8000 WHEN 'brand' THEN 32000
                WHEN 'contract' THEN 192000 WHEN 'report' THEN 192000
                WHEN 'review' THEN 96000 WHEN 'revise' THEN 96000 ELSE 64000 END),
            max_duration_seconds = coalesce(max_duration_seconds, CASE run_type
                WHEN 'chat' THEN 7200 WHEN 'open' THEN 120
                WHEN 'contract' THEN 900 WHEN 'report' THEN 900
                WHEN 'review' THEN 600 WHEN 'revise' THEN 600
                WHEN 'data' THEN 180 WHEN 'brand' THEN 180 ELSE 300 END)
    """)
    op.execute("""
        UPDATE agent_runs SET deadline_at = created_at + max_duration_seconds * interval '1 second'
    """)
    # 标题精修在聊天结束后独立执行，关联来源而非依附存活父任务。
    op.execute("""
        UPDATE agent_runs SET parent_run_id = coalesce(parent_run_id, owner_run_id), owner_run_id = NULL
        WHERE run_type = 'open'
    """)
    # 递归传播祖先截止时间，覆盖已经存在的多层任务。
    op.execute("""
        WITH RECURSIVE deadlines AS (
            SELECT id, deadline_at FROM agent_runs WHERE owner_run_id IS NULL
            UNION ALL
            SELECT child.id, least(child.deadline_at, parent.deadline_at)
            FROM agent_runs child JOIN deadlines parent ON child.owner_run_id = parent.id
        ) UPDATE agent_runs r SET deadline_at = d.deadline_at FROM deadlines d WHERE r.id = d.id
    """)


def downgrade() -> None:
    op.drop_column('agent_runs', 'deadline_at')
