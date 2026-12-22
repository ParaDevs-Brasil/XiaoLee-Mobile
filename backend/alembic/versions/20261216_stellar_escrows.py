"""Escrow nativo Stellar por milestone (Instawards D1).

Revision ID: 20261216_stellar_escrows
Revises: 20261111_creator_extra_ids
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261216_stellar_escrows"
down_revision = "20261111_creator_extra_ids"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "stellar_escrows",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False, index=True),
        sa.Column("campaign_id", sa.Integer(), sa.ForeignKey("campaigns.id"), nullable=True, index=True),
        sa.Column("escrow_account", sa.String(56), nullable=False, unique=True),
        sa.Column("brand_account", sa.String(56), nullable=False, index=True),
        sa.Column("creator_account", sa.String(56), nullable=False, index=True),
        sa.Column("amount", sa.String(32), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False, index=True),
        sa.Column("refund_xdr", sa.Text(), nullable=False),
        sa.Column("refund_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="created", index=True),
        sa.Column("setup_tx_hashes", sa.Text(), nullable=False),
        sa.Column("fund_tx_hash", sa.String(64), nullable=True),
        sa.Column("close_tx_hash", sa.String(64), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("stellar_escrows")
