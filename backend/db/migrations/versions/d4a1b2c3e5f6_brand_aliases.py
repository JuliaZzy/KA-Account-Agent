"""品牌中文别名

Revision ID: d4a1b2c3e5f6
Revises: c5c7e90365b0
Create Date: 2026-12-03 03:40:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d4a1b2c3e5f6"
down_revision = "c5c7e90365b0"
branch_labels = None
depends_on = None

# 目录名是英文。问句里的中文名和常见写法写在这里，精确命中后再走模糊匹配。
_ALIASES = {
    "Barilla": ["百味来"],
    "Kellogg's": ["家乐氏"],
    "Nestlé": ["雀巢"],
    "Oreo": ["奥利奥"],
    "Haribo": ["哈瑞宝", "哈利波"],
    "Ferrero": ["费列罗"],
    "Lindt": ["瑞士莲"],
    "Heinz": ["亨氏"],
    "Pringles": ["品客"],
    "Milka": ["妙卡"],
    "Evian": ["依云"],
    "Bonduelle": ["博奈"],
    "Maggi": ["美极"],
    "Activia": ["碧悠"],
    "Red Bull": ["红牛"],
    "Lavazza": ["拉瓦萨"],
    "Lipton": ["立顿"],
    "Quaker": ["桂格"],
}


def upgrade() -> None:
    op.add_column(
        "brands",
        sa.Column(
            "aliases",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )
    for name, aliases in _ALIASES.items():
        rendered = "ARRAY[" + ", ".join("'" + item.replace("'", "''") + "'" for item in aliases) + "]"
        op.execute(
            sa.text("UPDATE brands SET aliases = " + rendered + " WHERE name = :name").bindparams(name=name)
        )


def downgrade() -> None:
    op.drop_column("brands", "aliases")
