"""referal (do'stlarni taklif qilish) ustunlari

Revision ID: c4a8e1f7b2d9
Revises: b7d4e2f9a1c3
Create Date: 2026-12-02 10:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c4a8e1f7b2d9'
down_revision: Union[str, None] = 'b7d4e2f9a1c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # `init_db()` startup migratsiyasi ustunlarni oldinroq qo'shgan bo'lsa,
    # bu migratsiya xato bermay o'tadi.
    existing = {
        column['name'] for column in sa.inspect(op.get_bind()).get_columns('users')
    }
    with op.batch_alter_table('users', schema=None) as batch_op:
        if 'referred_by' not in existing:
            batch_op.add_column(
                sa.Column('referred_by', sa.BigInteger(), nullable=True)
            )
        if 'referral_count' not in existing:
            batch_op.add_column(
                sa.Column(
                    'referral_count',
                    sa.Integer(),
                    server_default='0',
                    nullable=False,
                )
            )


def downgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('referral_count')
        batch_op.drop_column('referred_by')
