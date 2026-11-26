"""paid through

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-25

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0009'
down_revision: Union[str, Sequence[str], None] = '0008'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Subscriptions are now cancelled at Razorpay at once, never "at the end of the
    # cycle". Time that was already paid for is kept here instead.
    op.add_column('subscriptions', sa.Column('paid_through', sa.DateTime(timezone=True), nullable=True))
    op.drop_column('subscriptions', 'cancel_at_cycle_end')


def downgrade() -> None:
    op.add_column('subscriptions', sa.Column('cancel_at_cycle_end', sa.BOOLEAN(), server_default='false', nullable=False))
    op.drop_column('subscriptions', 'paid_through')
