"""vibe, ads va retention statistikasi

Revision ID: 9f2c1a7b4d10
Revises: 632473165291
Create Date: 2026-12-01 22:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '9f2c1a7b4d10'
down_revision: Union[str, None] = '632473165291'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column('vibe_text', sa.String(length=120), nullable=True))
        batch_op.add_column(
            sa.Column('vibe_expires_at', sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column('ping_count', sa.Integer(), server_default='0', nullable=False)
        )
        batch_op.add_column(
            sa.Column('active_days', sa.Integer(), server_default='0', nullable=False)
        )
        batch_op.add_column(sa.Column('last_active_date', sa.Date(), nullable=True))

    op.create_table(
        'ads',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('title', sa.String(length=120), nullable=False),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('image_file_id', sa.String(length=512), nullable=True),
        sa.Column('image_url', sa.String(length=1024), nullable=True),
        sa.Column('cta_text', sa.String(length=64), server_default='Batafsil', nullable=False),
        sa.Column('cta_url', sa.String(length=1024), nullable=True),
        sa.Column('is_active', sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )

    op.create_table(
        'ad_views',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=False),
        sa.Column('ad_id', sa.Integer(), nullable=False),
        sa.Column('seen_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['ad_id'], ['ads.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id', 'ad_id', name='uq_ad_views_user_ad'),
    )
    with op.batch_alter_table('ad_views', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_ad_views_user_id'), ['user_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_ad_views_ad_id'), ['ad_id'], unique=False)

    op.create_table(
        'vibe_logs',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=False),
        sa.Column('vibe_text', sa.String(length=120), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('vibe_logs', schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f('ix_vibe_logs_user_id'), ['user_id'], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table('vibe_logs', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_vibe_logs_user_id'))
    op.drop_table('vibe_logs')

    with op.batch_alter_table('ad_views', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_ad_views_ad_id'))
        batch_op.drop_index(batch_op.f('ix_ad_views_user_id'))
    op.drop_table('ad_views')
    op.drop_table('ads')

    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('last_active_date')
        batch_op.drop_column('active_days')
        batch_op.drop_column('ping_count')
        batch_op.drop_column('vibe_expires_at')
        batch_op.drop_column('vibe_text')
