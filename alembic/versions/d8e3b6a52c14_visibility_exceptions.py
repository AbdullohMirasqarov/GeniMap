"""individual maxfiylik istisnolari (never_share / always_share)

Revision ID: d8e3b6a52c14
Revises: c4a8e1f7b2d9
Create Date: 2026-12-03 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd8e3b6a52c14'
down_revision: Union[str, None] = 'c4a8e1f7b2d9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # `init_db()` startupda jadvalni allaqachon yaratgan bo'lsa, xato bermay o'tadi.
    if 'visibility_exceptions' in sa.inspect(op.get_bind()).get_table_names():
        return

    op.create_table(
        'visibility_exceptions',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('owner_id', sa.BigInteger(), nullable=False),
        sa.Column('target_id', sa.BigInteger(), nullable=False),
        sa.Column(
            'mode',
            sa.String(length=16),
            server_default='never_share',
            nullable=False,
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'owner_id', 'target_id', name='uq_visibility_exceptions_pair'
        ),
    )
    with op.batch_alter_table('visibility_exceptions', schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f('ix_visibility_exceptions_owner_id'), ['owner_id'], unique=False
        )
        batch_op.create_index(
            batch_op.f('ix_visibility_exceptions_target_id'), ['target_id'], unique=False
        )


def downgrade() -> None:
    if 'visibility_exceptions' not in sa.inspect(op.get_bind()).get_table_names():
        return

    with op.batch_alter_table('visibility_exceptions', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_visibility_exceptions_target_id'))
        batch_op.drop_index(batch_op.f('ix_visibility_exceptions_owner_id'))
    op.drop_table('visibility_exceptions')
