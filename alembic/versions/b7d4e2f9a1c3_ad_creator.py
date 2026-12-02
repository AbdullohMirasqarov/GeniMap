"""reklama muallifi (admin) ustunlari

Revision ID: b7d4e2f9a1c3
Revises: 9f2c1a7b4d10
Create Date: 2026-12-01 23:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7d4e2f9a1c3'
down_revision: Union[str, None] = '9f2c1a7b4d10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Ilova `init_db()` orqali ustunlarni allaqachon qo'shgan bo'lishi mumkin —
    # shu holatda migratsiya xato bermasdan o'tishi kerak.
    existing = {
        column['name'] for column in sa.inspect(op.get_bind()).get_columns('ads')
    }
    with op.batch_alter_table('ads', schema=None) as batch_op:
        if 'created_by' not in existing:
            batch_op.add_column(
                sa.Column('created_by', sa.BigInteger(), nullable=True)
            )
        if 'created_by_name' not in existing:
            batch_op.add_column(
                sa.Column('created_by_name', sa.String(length=120), nullable=True)
            )


def downgrade() -> None:
    with op.batch_alter_table('ads', schema=None) as batch_op:
        batch_op.drop_column('created_by_name')
        batch_op.drop_column('created_by')
