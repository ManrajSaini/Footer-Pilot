"""run lists

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-27

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0013'
down_revision: Union[str, Sequence[str], None] = '0012'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The mailboxes each run covers, and what became of each in that run.
    op.create_table(
        'deployment_items',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('deployment_id', sa.Uuid(), nullable=False),
        sa.Column('employee_id', sa.Uuid(), nullable=False),
        sa.Column('outcome', sa.String(length=20), nullable=False),
        sa.Column('forced', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "outcome IN ('pending', 'applied', 'skipped', 'removed', 'nothing_there', "
            "'left_alone', 'failed', 'superseded')",
            name=op.f('ck_deployment_items_outcome_valid'),
        ),
        sa.ForeignKeyConstraint(
            ['deployment_id'], ['deployments.id'],
            name=op.f('fk_deployment_items_deployment_id_deployments'), ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['employee_id'], ['employees.id'],
            name=op.f('fk_deployment_items_employee_id_employees'), ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_deployment_items')),
        sa.UniqueConstraint('deployment_id', 'employee_id', name='uq_deployment_items_mailbox'),
    )
    op.create_index(
        op.f('ix_deployment_items_deployment_id'), 'deployment_items', ['deployment_id'], unique=False
    )
    op.create_index(
        op.f('ix_deployment_items_employee_id'), 'deployment_items', ['employee_id'], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_deployment_items_employee_id'), table_name='deployment_items')
    op.drop_index(op.f('ix_deployment_items_deployment_id'), table_name='deployment_items')
    op.drop_table('deployment_items')
