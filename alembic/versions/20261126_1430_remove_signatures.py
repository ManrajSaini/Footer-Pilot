"""remove signatures

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-26

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0010'
down_revision: Union[str, Sequence[str], None] = '0009'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

IN_PROGRESS = "status IN ('queued', 'running')"


def upgrade() -> None:
    # A new kind of run: "remove", which takes the signature out of every mailbox.
    op.drop_constraint(op.f('ck_deployments_trigger_valid'), 'deployments', type_='check')
    op.create_check_constraint(
        op.f('ck_deployments_trigger_valid'),
        'deployments',
        "trigger IN ('manual', 'test', 'sync', 'enforce', 'plan_change', 'remove')",
    )
    # Applying to everyone and removing from everyone must never run together, so
    # the "one at a time" rule now covers both.
    op.drop_index(
        'uq_deployments_one_manual_in_progress',
        table_name='deployments',
        postgresql_where=f"trigger = 'manual' AND {IN_PROGRESS}",
    )
    op.create_index(
        'uq_deployments_one_company_wide_in_progress',
        'deployments',
        ['org_id'],
        unique=True,
        postgresql_where=f"trigger IN ('manual', 'remove') AND {IN_PROGRESS}",
    )


def downgrade() -> None:
    op.drop_index(
        'uq_deployments_one_company_wide_in_progress',
        table_name='deployments',
        postgresql_where=f"trigger IN ('manual', 'remove') AND {IN_PROGRESS}",
    )
    op.execute("DELETE FROM deployments WHERE trigger = 'remove'")
    op.create_index(
        'uq_deployments_one_manual_in_progress',
        'deployments',
        ['org_id'],
        unique=True,
        postgresql_where=f"trigger = 'manual' AND {IN_PROGRESS}",
    )
    op.drop_constraint(op.f('ck_deployments_trigger_valid'), 'deployments', type_='check')
    op.create_check_constraint(
        op.f('ck_deployments_trigger_valid'),
        'deployments',
        "trigger IN ('manual', 'test', 'sync', 'enforce', 'plan_change')",
    )
