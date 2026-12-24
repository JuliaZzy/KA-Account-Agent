"""区分明确维护的品牌配置、合同商业条款及订单期望到货日期。"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '73004213cff7'
down_revision = '6e96f6164c68'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('brand_agent_settings', sa.Column('explicit_terms', sa.Boolean(), nullable=True))
    op.add_column('contracts', sa.Column('payment_terms', sa.String(length=16), nullable=True))
    op.add_column('contracts', sa.Column('incoterms', sa.String(length=8), nullable=True))
    op.add_column('contracts', sa.Column('shipping_method', sa.String(length=16), nullable=True))
    op.add_column('purchase_orders', sa.Column('requested_date', sa.String(length=10), nullable=True))


def downgrade() -> None:
    op.drop_column('purchase_orders', 'requested_date')
    op.drop_column('contracts', 'shipping_method')
    op.drop_column('contracts', 'incoterms')
    op.drop_column('contracts', 'payment_terms')
    op.drop_column('brand_agent_settings', 'explicit_terms')
