"""checkout attempts, and the signature a removal row is about

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-27

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0014'
down_revision: Union[str, Sequence[str], None] = '0013'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Revision 0013 was changed once after it was first written (it gained
    # `created_at` and two more outcomes). A database that ran the first form is
    # brought to the same shape here; on any other database these do nothing new.
    op.execute("ALTER TABLE deployment_items ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ")
    op.execute(
        "UPDATE deployment_items SET created_at = deployments.created_at "
        "FROM deployments WHERE deployments.id = deployment_items.deployment_id "
        "AND deployment_items.created_at IS NULL"
    )
    op.alter_column('deployment_items', 'created_at', nullable=False)
    op.execute(
        "ALTER TABLE deployment_items DROP CONSTRAINT IF EXISTS ck_deployment_items_outcome_valid"
    )
    op.create_check_constraint(
        op.f('ck_deployment_items_outcome_valid'),
        'deployment_items',
        "outcome IN ('pending', 'applied', 'skipped', 'removed', 'nothing_there', "
        "'left_alone', 'failed', 'superseded')",
    )

    # Which signature a removal row is about: the mailbox's last write when the row
    # was made. Rows that exist already get it where the mailbox has not been
    # written since; the others stay empty and are never acted on.
    op.add_column(
        'deployment_items',
        sa.Column('expected_applied_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        "UPDATE deployment_items SET expected_applied_at = employees.applied_at "
        "FROM employees, deployments "
        "WHERE employees.id = deployment_items.employee_id "
        "AND deployments.id = deployment_items.deployment_id "
        "AND deployments.trigger = 'remove' "
        "AND employees.applied_at < deployment_items.created_at"
    )

    # A subscription about to be created at Razorpay, written down before asking.
    op.create_table(
        'checkout_attempts',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('org_id', sa.Uuid(), nullable=False),
        sa.Column('seats', sa.Integer(), nullable=False),
        sa.Column('starts_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('upfront_amount', sa.Integer(), nullable=False),
        sa.Column('currency', sa.String(length=8), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('stopped_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('razorpay_subscription_id', sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ['org_id'], ['organizations.id'],
            name=op.f('fk_checkout_attempts_org_id_organizations'), ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_checkout_attempts')),
    )
    op.create_index(
        op.f('ix_checkout_attempts_org_id'), 'checkout_attempts', ['org_id'], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_checkout_attempts_org_id'), table_name='checkout_attempts')
    op.drop_table('checkout_attempts')
    op.drop_column('deployment_items', 'expected_applied_at')
