"""seats

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-25

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0008'
down_revision: Union[str, Sequence[str], None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # A subscription is for a fixed number of seats, and the paid plan covers that many
    # employees. Changing the seats creates a following subscription, so an organisation
    # can have more than one row.
    op.add_column('organizations', sa.Column('paid_seats', sa.Integer(), nullable=True))
    op.add_column('subscriptions', sa.Column('covered_quantity', sa.Integer(), nullable=True))
    op.add_column('subscriptions', sa.Column('starts_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('subscriptions', sa.Column('upfront_amount', sa.Integer(), server_default='0', nullable=False))
    op.add_column('subscriptions', sa.Column('currency', sa.String(length=8), nullable=True))
    op.drop_constraint(op.f('uq_subscriptions_org_id'), 'subscriptions', type_='unique')
    op.create_index(op.f('ix_subscriptions_org_id'), 'subscriptions', ['org_id'], unique=False)
    op.drop_column('subscriptions', 'seat_sync_error')
    op.drop_column('subscriptions', 'scheduled_quantity')
    # Organisations already on the paid plan are covered for the seats they pay for.
    op.execute(
        """
        UPDATE organizations AS o
        SET paid_seats = s.quantity
        FROM subscriptions AS s
        WHERE s.org_id = o.id
          AND o.plan = 'paid'
          AND s.status IN ('authenticated', 'active', 'pending')
        """
    )


def downgrade() -> None:
    op.add_column('subscriptions', sa.Column('scheduled_quantity', sa.INTEGER(), autoincrement=False, nullable=True))
    op.add_column('subscriptions', sa.Column('seat_sync_error', sa.TEXT(), autoincrement=False, nullable=True))
    op.drop_index(op.f('ix_subscriptions_org_id'), table_name='subscriptions')
    # Only possible while every organisation has at most one subscription row.
    op.create_unique_constraint(op.f('uq_subscriptions_org_id'), 'subscriptions', ['org_id'])
    op.drop_column('subscriptions', 'currency')
    op.drop_column('subscriptions', 'upfront_amount')
    op.drop_column('subscriptions', 'starts_at')
    op.drop_column('subscriptions', 'covered_quantity')
    op.drop_column('organizations', 'paid_seats')
