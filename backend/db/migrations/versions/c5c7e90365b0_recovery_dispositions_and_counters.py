"""恢复计数、重放来源与死信处置字段

Revision ID: c5c7e90365b0
Revises: 2e3f817b0f22
Create Date: 2026-11-29 05:37:44.050084
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'c5c7e90365b0'
down_revision = '2e3f817b0f22'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('agent_runs', sa.Column('content_repairs', sa.Integer(), server_default='0', nullable=False))
    op.add_column('agent_runs', sa.Column('embedding_attempts', sa.Integer(), server_default='0', nullable=False))
    op.add_column('agent_runs', sa.Column('replay_source_run_id', sa.String(length=64), nullable=True))
    op.create_index(op.f('ix_agent_runs_replay_source_run_id'), 'agent_runs', ['replay_source_run_id'], unique=False)
    op.create_foreign_key('agent_runs_replay_source_run_id_fkey', 'agent_runs', 'agent_runs', ['replay_source_run_id'], ['id'], ondelete='SET NULL')
    op.add_column('dead_letter_jobs', sa.Column('disposition', sa.String(length=32), server_default='pending', nullable=False))
    op.add_column('dead_letter_jobs', sa.Column('disposition_by', sa.String(length=64), nullable=True))
    op.add_column('dead_letter_jobs', sa.Column('disposition_note', sa.String(length=1000), nullable=True))
    op.add_column('dead_letter_jobs', sa.Column('disposition_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('dead_letter_jobs', sa.Column('replay_run_id', sa.String(length=64), nullable=True))
    op.create_index(op.f('ix_dead_letter_jobs_replay_run_id'), 'dead_letter_jobs', ['replay_run_id'], unique=False)
    op.create_foreign_key('dead_letter_jobs_replay_run_id_fkey', 'dead_letter_jobs', 'agent_runs', ['replay_run_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    op.drop_constraint('dead_letter_jobs_replay_run_id_fkey', 'dead_letter_jobs', type_='foreignkey')
    op.drop_index(op.f('ix_dead_letter_jobs_replay_run_id'), table_name='dead_letter_jobs')
    op.drop_column('dead_letter_jobs', 'replay_run_id')
    op.drop_column('dead_letter_jobs', 'disposition_at')
    op.drop_column('dead_letter_jobs', 'disposition_note')
    op.drop_column('dead_letter_jobs', 'disposition_by')
    op.drop_column('dead_letter_jobs', 'disposition')
    op.drop_constraint('agent_runs_replay_source_run_id_fkey', 'agent_runs', type_='foreignkey')
    op.drop_index(op.f('ix_agent_runs_replay_source_run_id'), table_name='agent_runs')
    op.drop_column('agent_runs', 'replay_source_run_id')
    op.drop_column('agent_runs', 'embedding_attempts')
    op.drop_column('agent_runs', 'content_repairs')
