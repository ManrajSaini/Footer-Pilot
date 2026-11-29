"""click counting is off for new organisations

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-28

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0016'
down_revision: Union[str, Sequence[str], None] = '0015'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Only the default for organisations created from now on. Existing ones keep
    # what they have: switching it off for them would rewrite every signature.
    op.alter_column('organizations', 'tracking_enabled', server_default='false')


def downgrade() -> None:
    op.alter_column('organizations', 'tracking_enabled', server_default='true')
