"""portal_invite_restores_login: an admin can re-invite a client who already has a login

At launch, clients who had set up their portal forgot how to get back in and
asked the publisher for a new invite, which was refused because the address
already had a login. The publisher's re-invite now goes through. Its link sets
a new password on that existing login instead of creating another one.

`restores_user_id` names the login such an invite recovers. `restores_stamp` is
that login's password fingerprint when the invite was made, so the link stops
working once the password changes by any route (the same rule reset links
follow). Both are null on ordinary invites.

Revision ID: d5e6f7a8b9c0
Revises: c4d5e6f7a8b9
"""

import sqlalchemy as sa
from alembic import op

revision = "d5e6f7a8b9c0"
down_revision = "c4d5e6f7a8b9"
branch_labels = None
depends_on = None


FK = "fk_portal_invite_restores_user_id"


def upgrade():
    op.add_column("portal_invite", sa.Column("restores_user_id", sa.Integer(), nullable=True))
    op.add_column("portal_invite", sa.Column("restores_stamp", sa.String(16), nullable=True))
    # SQLite (the local test databases) cannot ALTER in a constraint; the
    # production database can.
    if op.get_bind().dialect.name != "sqlite":
        op.create_foreign_key(FK, "portal_invite", "User", ["restores_user_id"], ["id"])


def downgrade():
    # Dropping the column drops its foreign key with it, whatever the key was
    # named (create_all on a fresh database names it differently).
    op.drop_column("portal_invite", "restores_stamp")
    op.drop_column("portal_invite", "restores_user_id")
