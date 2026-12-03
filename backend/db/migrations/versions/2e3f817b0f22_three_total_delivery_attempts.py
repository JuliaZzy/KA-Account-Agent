"""发布预算统一为包含首次的三次尝试

Revision ID: 2e3f817b0f22
Revises: 4543af190357
Create Date: 2026-11-29 04:45:53.933446
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '2e3f817b0f22'
down_revision = '4543af190357'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 自动生成器未比较 server_default，人工补齐默认值与存量发布预算。
    op.alter_column("outbox_jobs", "max_attempts", existing_type=sa.Integer(),
                    server_default="3", existing_nullable=False)
    op.execute("UPDATE outbox_jobs SET max_attempts = 3 WHERE max_attempts = 10")


def downgrade() -> None:
    op.alter_column("outbox_jobs", "max_attempts", existing_type=sa.Integer(),
                    server_default="10", existing_nullable=False)
    op.execute("UPDATE outbox_jobs SET max_attempts = 10 WHERE max_attempts = 3")
