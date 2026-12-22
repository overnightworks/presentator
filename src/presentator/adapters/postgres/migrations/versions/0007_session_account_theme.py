"""Add the light or dark choice webauth keeps in a session row.

The column is nullable, so the release before runs on beside the wider table.
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade() -> None:
    """Add the column under an exclusive table lock.

    The lock waits for every open transaction on `sessions` to end, and
    statements of the release before queue behind it until this transaction
    commits; one that queues past the statement timeout fails.
    """
    op.add_column("sessions", sa.Column("account_theme", sa.Text()))
