"""Telegram setup in the database: accounts, bots, targets, drafts.target_id

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tg_accounts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("api_id", sa.Integer(), nullable=False),
        sa.Column("api_hash_enc", sa.Text(), nullable=False),
        sa.Column("phone", sa.Text()),
        sa.Column("session_enc", sa.Text()),
        sa.Column("login_state_enc", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False, server_default="new"),
        sa.Column("me", sa.Text()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_check_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "status IN ('new', 'code_sent', 'password_needed', 'authorized', 'error', 'disabled')",
            name="ck_tg_accounts_status",
        ),
    )
    op.create_index(
        "uq_tg_accounts_active",
        "tg_accounts",
        ["is_active"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )
    op.create_index("uq_tg_accounts_phone", "tg_accounts", ["phone"], unique=True)

    op.create_table(
        "tg_bots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("token_enc", sa.Text(), nullable=False),
        sa.Column("username", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    op.create_table(
        "tg_targets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("chat_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column(
            "bot_id",
            sa.Integer(),
            sa.ForeignKey("tg_bots.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column("check_result", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("kind IN ('publish', 'notify')", name="ck_tg_targets_kind"),
        sa.CheckConstraint(
            "NOT is_default OR kind = 'publish'", name="ck_tg_targets_default_publish"
        ),
    )
    op.create_index("uq_tg_targets_kind_chat", "tg_targets", ["kind", "chat_id"], unique=True)
    op.create_index(
        "uq_tg_targets_default_publish",
        "tg_targets",
        ["kind"],
        unique=True,
        postgresql_where=sa.text("is_default"),
    )

    op.add_column(
        "drafts",
        sa.Column(
            "target_id",
            sa.Integer(),
            sa.ForeignKey("tg_targets.id", ondelete="SET NULL", name="fk_drafts_target_id"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_constraint("fk_drafts_target_id", "drafts", type_="foreignkey")
    op.drop_column("drafts", "target_id")
    op.drop_index("uq_tg_targets_default_publish", table_name="tg_targets")
    op.drop_index("uq_tg_targets_kind_chat", table_name="tg_targets")
    op.drop_table("tg_targets")
    op.drop_table("tg_bots")
    op.drop_index("uq_tg_accounts_phone", table_name="tg_accounts")
    op.drop_index("uq_tg_accounts_active", table_name="tg_accounts")
    op.drop_table("tg_accounts")
