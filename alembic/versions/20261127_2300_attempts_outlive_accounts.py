"""checkout attempts: whether Razorpay was asked, and they outlive the account

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-27

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0015'
down_revision: Union[str, Sequence[str], None] = '0014'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # When Razorpay was asked (empty: it never was), and until when the
    # subscription could be approved.
    op.add_column('checkout_attempts', sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('checkout_attempts', sa.Column('expire_by', sa.DateTime(timezone=True), nullable=True))
    # Attempts that are still open were made before this was recorded: treated as
    # sent, with the longest time a subscription can be approved in (an hour).
    op.execute(
        "UPDATE checkout_attempts SET sent_at = created_at, "
        "expire_by = created_at + interval '1 hour' WHERE resolved_at IS NULL"
    )

    # An open attempt is the only record a stray subscription can be found by, so
    # deleting the account no longer deletes it.
    op.drop_constraint(
        op.f('fk_checkout_attempts_org_id_organizations'), 'checkout_attempts', type_='foreignkey'
    )
    op.alter_column('checkout_attempts', 'org_id', nullable=True)
    op.create_foreign_key(
        op.f('fk_checkout_attempts_org_id_organizations'),
        'checkout_attempts', 'organizations', ['org_id'], ['id'], ondelete='SET NULL',
    )


def downgrade() -> None:
    op.execute("DELETE FROM checkout_attempts WHERE org_id IS NULL")
    op.drop_constraint(
        op.f('fk_checkout_attempts_org_id_organizations'), 'checkout_attempts', type_='foreignkey'
    )
    op.alter_column('checkout_attempts', 'org_id', nullable=False)
    op.create_foreign_key(
        op.f('fk_checkout_attempts_org_id_organizations'),
        'checkout_attempts', 'organizations', ['org_id'], ['id'], ondelete='CASCADE',
    )
    op.drop_column('checkout_attempts', 'expire_by')
    op.drop_column('checkout_attempts', 'sent_at')
