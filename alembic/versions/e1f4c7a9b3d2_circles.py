"""doiralar (circles) va a'zolik

Revision ID: e1f4c7a9b3d2
Revises: d8e3b6a52c14
Create Date: 2026-12-06 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e1f4c7a9b3d2'
down_revision: Union[str, None] = 'd8e3b6a52c14'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'circles',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('owner_id', sa.BigInteger(), nullable=False),
        sa.Column('name', sa.String(length=40), nullable=False),
        sa.Column('emoji', sa.String(length=8), server_default='', nullable=False),
        sa.Column(
            'kind', sa.String(length=16), server_default='custom', nullable=False
        ),
        sa.Column(
            'is_default', sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column(
            'is_public_mode', sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column(
            'is_sharing_enabled', sa.Boolean(), server_default=sa.true(), nullable=False
        ),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'owner_id', 'kind', 'name', name='uq_circles_owner_kind_name'
        ),
    )
    with op.batch_alter_table('circles', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_circles_owner_id'), ['owner_id'], unique=False)

    op.create_table(
        'circle_members',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('circle_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=False),
        sa.Column(
            'status', sa.String(length=16), server_default='pending', nullable=False
        ),
        sa.Column('invited_by', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('responded_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['circle_id'], ['circles.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('circle_id', 'user_id', name='uq_circle_members_pair'),
    )
    with op.batch_alter_table('circle_members', schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f('ix_circle_members_circle_id'), ['circle_id'], unique=False
        )
        batch_op.create_index(
            batch_op.f('ix_circle_members_user_id'), ['user_id'], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table('circle_members', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_circle_members_user_id'))
        batch_op.drop_index(batch_op.f('ix_circle_members_circle_id'))
    op.drop_table('circle_members')

    with op.batch_alter_table('circles', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_circles_owner_id'))
    op.drop_table('circles')
