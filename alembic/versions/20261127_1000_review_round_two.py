"""review round two

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-27

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0012'
down_revision: Union[str, Sequence[str], None] = '0011'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Ownership belongs to the Google account that proved it, not to an address.
    op.add_column('organizations', sa.Column('owner_google_sub', sa.String(length=255), nullable=True))
    op.execute(
        "UPDATE organizations SET owner_google_sub = users.google_sub "
        "FROM users WHERE users.id = organizations.owner_user_id"
    )
    # What the last attempt tried to write, and what Gmail held after our last write.
    op.add_column('employees', sa.Column('attempted_hash', sa.String(length=64), nullable=True))
    op.add_column('employees', sa.Column('mailbox_hash', sa.String(length=64), nullable=True))
    op.execute("UPDATE employees SET attempted_hash = applied_hash")
    # A removal from everyone that has been asked for and may not have finished.
    op.add_column('signatures', sa.Column('removal_requested_at', sa.DateTime(timezone=True), nullable=True))
    # Stored files of deleted accounts, waiting to be removed.
    op.create_table(
        'pending_file_removals',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('prefix', sa.Text(), nullable=False),
        sa.Column('requested_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('last_swept_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('failures', sa.Integer(), server_default='0', nullable=False),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_pending_file_removals')),
        sa.UniqueConstraint('prefix', name=op.f('uq_pending_file_removals_prefix')),
    )


def downgrade() -> None:
    op.drop_table('pending_file_removals')
    op.drop_column('signatures', 'removal_requested_at')
    op.drop_column('employees', 'mailbox_hash')
    op.drop_column('employees', 'attempted_hash')
    op.drop_column('organizations', 'owner_google_sub')
