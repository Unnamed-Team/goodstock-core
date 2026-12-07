from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "operator_sessions__new",
        sa.Column("workspace_id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("operator_name", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("store_name", sa.Text(), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_at_ms", sa.Integer(), nullable=False),
        sa.CheckConstraint("role IN ('SUPERVISOR', 'RESTOCKER')", name="ck_operator_sessions_role"),
        sa.PrimaryKeyConstraint("workspace_id", "session_id"),
    )
    op.execute(
        "INSERT INTO operator_sessions__new ("
        "workspace_id, session_id, operator_name, role, store_name, active, updated_at_ms"
        ") SELECT "
        "workspace_id, "
        "session_id, "
        "operator_name, "
        "CASE WHEN role IN ('SUPERVISOR', 'RESTOCKER') THEN role ELSE 'SUPERVISOR' END, "
        "store_name, "
        "active, "
        "updated_at_ms "
        "FROM operator_sessions"
    )
    op.drop_table("operator_sessions")
    op.rename_table("operator_sessions__new", "operator_sessions")


def downgrade() -> None:
    op.create_table(
        "operator_sessions__old",
        sa.Column("workspace_id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("operator_name", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("store_name", sa.Text(), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_at_ms", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "session_id"),
    )
    op.execute(
        "INSERT INTO operator_sessions__old ("
        "workspace_id, session_id, operator_name, role, store_name, active, updated_at_ms"
        ") SELECT "
        "workspace_id, session_id, operator_name, role, store_name, active, updated_at_ms "
        "FROM operator_sessions"
    )
    op.drop_table("operator_sessions")
    op.rename_table("operator_sessions__old", "operator_sessions")
