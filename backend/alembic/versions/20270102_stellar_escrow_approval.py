"""Two-step release and lost answers of the Stellar escrow: brand approval and pending transaction (Instawards D1).

Revision ID: 20270102_stellar_escrow_approval
Revises: 20261228_stellar_wallets
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20270102_stellar_escrow_approval"
down_revision = "20261228_stellar_wallets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stellar_escrows", sa.Column("brand_signature", sa.String(88), nullable=True))
    op.add_column("stellar_escrows", sa.Column("pending_until", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("stellar_escrows", "pending_until")
    op.drop_column("stellar_escrows", "brand_signature")
