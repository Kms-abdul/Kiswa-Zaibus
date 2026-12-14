"""Stock batches: the edition / year of stock (e.g. 2026-27), given on the PO line and on opening stock, kept per location,
and chosen by the cashier when an item has more than one batch at the counter.

Only named batches are stored; stock without a batch is the rest of stock_balance (qty minus the named batches), so
existing stock needs no conversion.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-14
"""
from alembic import op
import sqlalchemy as sa

revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'stock_batches',
        sa.Column('branch_id', sa.String(16), primary_key=True),
        sa.Column('item_id', sa.String(24), primary_key=True),
        sa.Column('batch', sa.String(20), primary_key=True),
        sa.Column('qty', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('first_in', sa.Date(), nullable=False),
    )
    op.create_index('ix_stock_batches_item', 'stock_batches', ['item_id'])
    op.add_column('stock_ledger', sa.Column('batch', sa.String(20), nullable=True))
    op.add_column('purchase_order_lines', sa.Column('batch', sa.String(20), nullable=True))
    op.add_column('invoice_lines', sa.Column('batch', sa.String(20), nullable=True))


def downgrade() -> None:
    op.drop_column('invoice_lines', 'batch')
    op.drop_column('purchase_order_lines', 'batch')
    op.drop_column('stock_ledger', 'batch')
    op.drop_index('ix_stock_batches_item', 'stock_batches')
    op.drop_table('stock_batches')
