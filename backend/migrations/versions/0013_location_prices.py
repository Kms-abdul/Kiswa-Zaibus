"""Location prices: an item may sell below its standard price at chosen locations (e.g. Hyderabad Rs 400 against Rs 500).
The bill keeps the standard price (invoice_lines.std_rate) so the difference shows as a location discount.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-14
"""
from alembic import op
import sqlalchemy as sa

revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'item_prices',
        sa.Column('item_id', sa.String(24), sa.ForeignKey('items.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('branch_id', sa.String(16), sa.ForeignKey('branches.id'), primary_key=True),
        sa.Column('price', sa.Numeric(12, 2), nullable=False),
        sa.Column('approval_no', sa.String(30), nullable=True),
        sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    )
    op.create_index('ix_item_prices_branch', 'item_prices', ['branch_id'])
    op.add_column('invoice_lines', sa.Column('std_rate', sa.Numeric(12, 2), nullable=True))


def downgrade() -> None:
    op.drop_column('invoice_lines', 'std_rate')
    op.drop_index('ix_item_prices_branch', 'item_prices')
    op.drop_table('item_prices')
