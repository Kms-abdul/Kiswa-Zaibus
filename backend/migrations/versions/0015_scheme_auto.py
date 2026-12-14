"""Discount schemes: auto = applied by itself at the counter (by default); otherwise the cashier chooses the scheme for a bill.
Existing schemes become chosen-by-the-cashier.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-14
"""
from alembic import op
import sqlalchemy as sa

revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('discount_schemes', sa.Column('auto', sa.Boolean(), nullable=False, server_default=sa.text('0')))


def downgrade() -> None:
    op.drop_column('discount_schemes', 'auto')
