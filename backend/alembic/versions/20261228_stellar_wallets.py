"""Non-custodial Stellar wallet: linked public key, sponsored setup and encrypted backup (Instawards D2).

Revision ID: 20261228_stellar_wallets
Revises: 20261216_stellar_escrows
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261228_stellar_wallets"
down_revision = "20261216_stellar_escrows"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "stellar_wallets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False, unique=True),
        sa.Column("account", sa.String(56), nullable=False, unique=True),
        sa.Column("setup_at", sa.DateTime(timezone=True), nullable=True, index=True),
        sa.Column("setup_tx_hash", sa.String(64), nullable=True),
        sa.Column("ciphertext", sa.String(96), nullable=True),
        sa.Column("nonce", sa.String(32), nullable=True),
        sa.Column("salt", sa.String(44), nullable=True),
        sa.Column("credential_id", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("stellar_wallets")
