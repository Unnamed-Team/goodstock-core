from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "mcp_workspace_configs",
        sa.Column("workspace_id", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("token_hash", sa.Text(), nullable=True),
        sa.Column("token_prefix", sa.Text(), nullable=True),
        sa.Column("token_created_at_ms", sa.Integer(), nullable=True),
        sa.Column("last_used_at_ms", sa.Integer(), nullable=True),
        sa.Column("total_calls", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("permissions_json", sa.Text(), nullable=False),
        sa.Column("updated_at_ms", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id"),
    )
    op.create_index(
        "idx_mcp_configs_token_hash",
        "mcp_workspace_configs",
        ["token_hash"],
        unique=True,
        sqlite_where=sa.text("token_hash IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("idx_mcp_configs_token_hash", table_name="mcp_workspace_configs")
    op.drop_table("mcp_workspace_configs")
