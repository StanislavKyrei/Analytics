"""channels: collector account subscription state, channel_invites, partial unique tg_id

Revision ID: 0026
Revises: 0025
Create Date: 2026-11-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literal copies: migrations must not import application code.
SUBSCRIPTIONS = ("none", "want_join", "joined", "pending", "want_leave", "error")
# Global unique constraint on tg_id from 0002 (PostgreSQL default name).
OLD_TG_ID_KEY = "channels_tg_id_key"


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.add_column(
        "channels",
        sa.Column("subscription", sa.String(), nullable=False, server_default="none"),
    )
    op.create_check_constraint(
        "ck_channels_subscription", "channels", _in_list("subscription", SUBSCRIPTIONS)
    )
    op.add_column("channels", sa.Column("subscription_error", sa.Text()))
    op.add_column("channels", sa.Column("subscription_at", sa.DateTime(timezone=True)))
    op.add_column(
        "channels",
        sa.Column(
            "subscribed_account_id",
            sa.Integer(),
            sa.ForeignKey(
                "tg_accounts.id", ondelete="SET NULL", name="fk_channels_subscribed_account_id"
            ),
            nullable=True,
        ),
    )
    op.add_column("channels", sa.Column("access_hash", sa.BigInteger()))

    # Invite hashes live apart from `channels`: MCP reads `channels` whole.
    op.create_table(
        "channel_invites",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "channel_id",
            sa.Integer(),
            sa.ForeignKey("channels.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("invite_enc", sa.Text(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )

    # Like the username: one live channel per tg_id, rejected rows do not count.
    op.drop_constraint(OLD_TG_ID_KEY, "channels", type_="unique")
    op.create_index(
        "uq_channels_tg_id_live",
        "channels",
        ["tg_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'rejected'"),
    )

    # Channels already being collected need the account subscribed.
    op.execute(
        "UPDATE channels SET subscription = 'want_join' "
        "WHERE status IN ('backfill', 'active', 'paused')"
    )


def downgrade() -> None:
    op.drop_index("uq_channels_tg_id_live", table_name="channels")
    # The global key allows one row per tg_id: a rejected duplicate of a live row
    # (or of an older rejected row) loses its tg_id.
    op.execute(
        "UPDATE channels c SET tg_id = NULL "
        "WHERE c.status = 'rejected' AND c.tg_id IS NOT NULL AND EXISTS ("
        "SELECT 1 FROM channels o WHERE o.tg_id = c.tg_id AND o.id <> c.id "
        "AND (o.status <> 'rejected' OR o.id < c.id))"
    )
    op.create_unique_constraint(OLD_TG_ID_KEY, "channels", ["tg_id"])

    op.drop_table("channel_invites")
    op.drop_column("channels", "access_hash")
    op.drop_constraint("fk_channels_subscribed_account_id", "channels", type_="foreignkey")
    op.drop_column("channels", "subscribed_account_id")
    op.drop_column("channels", "subscription_at")
    op.drop_column("channels", "subscription_error")
    op.drop_constraint("ck_channels_subscription", "channels", type_="check")
    op.drop_column("channels", "subscription")
