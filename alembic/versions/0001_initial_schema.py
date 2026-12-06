from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "products",
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("brand", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("price_clp", sa.Integer(), nullable=False),
        sa.Column("unit_margin_clp", sa.Integer(), nullable=False),
        sa.Column("shelf_capacity", sa.Integer(), nullable=False),
        sa.Column("initial_stock", sa.Integer(), nullable=False),
        sa.Column("bay_id", sa.Text(), nullable=False),
        sa.Column("aisle", sa.Text(), nullable=False),
        sa.Column("aisle_distance_m", sa.Float(), nullable=False),
        sa.Column("restock_seconds", sa.Integer(), nullable=False),
        sa.Column("hourly_velocity", sa.Float(), nullable=False),
        sa.Column("substitute_sku_ids_json", sa.Text(), nullable=False),
        sa.Column("image_slug", sa.Text(), nullable=False),
        sa.Column("image_url", sa.Text(), nullable=False),
        sa.Column("updated_at_ms", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("sku_id"),
    )

    op.create_table(
        "scenario_seq",
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.PrimaryKeyConstraint("scenario_id"),
    )

    op.create_table(
        "inventory_state",
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("erp_stock", sa.Integer(), nullable=False),
        sa.Column("accounting_stock", sa.Integer(), nullable=False),
        sa.Column("observed_shelf_stock", sa.Integer(), nullable=False),
        sa.Column("pending_removals", sa.Integer(), nullable=False),
        sa.Column("active_cart_qty", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("misplaced_qty", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("backroom_stock", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("active_reservations", sa.Integer(), nullable=False),
        sa.Column("available_online", sa.Integer(), nullable=False),
        sa.Column("estimated_cart_stock", sa.Float(), server_default=sa.text("0.0"), nullable=False),
        sa.Column("stockout_probability", sa.Float(), server_default=sa.text("0.0"), nullable=False),
        sa.Column("updated_at_ms", sa.Integer(), nullable=False),
        sa.CheckConstraint("erp_stock >= 0", name="ck_inv_erp_stock_nonneg"),
        sa.CheckConstraint("accounting_stock >= 0", name="ck_inv_accounting_stock_nonneg"),
        sa.CheckConstraint("observed_shelf_stock >= 0", name="ck_inv_observed_shelf_nonneg"),
        sa.CheckConstraint("pending_removals >= 0", name="ck_inv_pending_removals_nonneg"),
        sa.CheckConstraint("active_cart_qty >= 0", name="ck_inv_active_cart_nonneg"),
        sa.CheckConstraint("misplaced_qty >= 0", name="ck_inv_misplaced_nonneg"),
        sa.CheckConstraint("backroom_stock >= 0", name="ck_inv_backroom_nonneg"),
        sa.CheckConstraint("active_reservations >= 0", name="ck_inv_active_res_nonneg"),
        sa.CheckConstraint("available_online >= 0", name="ck_inv_available_online_nonneg"),
        sa.PrimaryKeyConstraint("scenario_id", "sku_id"),
    )

    op.create_table(
        "processed_events",
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("created_at_ms", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("event_id"),
    )

    op.create_table(
        "pending_removal_lots",
        sa.Column("lot_id", sa.Text(), nullable=False),
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("remaining_qty", sa.Integer(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("created_at_ms", sa.Integer(), nullable=False),
        sa.Column("expires_at_ms", sa.Integer(), nullable=False),
        sa.Column("alerted", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("cart_id", sa.Text(), nullable=True),
        sa.Column("lot_state", sa.Text(), server_default=sa.text("'IN_CART'"), nullable=False),
        sa.CheckConstraint("remaining_qty >= 0", name="ck_lots_remaining_qty_nonneg"),
        sa.PrimaryKeyConstraint("lot_id"),
    )
    op.create_index(
        "idx_pending_lots_fifo",
        "pending_removal_lots",
        ["scenario_id", "sku_id", "created_at_ms"],
        unique=False,
    )

    op.create_table(
        "misplaced_items",
        sa.Column("drop_id", sa.Text(), nullable=False),
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("product_name", sa.Text(), nullable=False),
        sa.Column("home_bay_id", sa.Text(), nullable=False),
        sa.Column("found_zone_id", sa.Text(), nullable=False),
        sa.Column("found_label", sa.Text(), nullable=False),
        sa.Column("pos_x", sa.Float(), nullable=False),
        sa.Column("pos_y", sa.Float(), server_default=sa.text("0.0"), nullable=False),
        sa.Column("pos_z", sa.Float(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_at_ms", sa.Integer(), nullable=False),
        sa.Column("recovered_at_ms", sa.Integer(), nullable=True),
        sa.CheckConstraint("quantity > 0", name="ck_misplaced_quantity_pos"),
        sa.PrimaryKeyConstraint("drop_id"),
    )
    op.create_index(
        "idx_misplaced_scenario_status",
        "misplaced_items",
        ["scenario_id", "status", "created_at_ms"],
        unique=False,
    )

    op.create_table(
        "alerts",
        sa.Column("alert_id", sa.Text(), nullable=False),
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("product_name", sa.Text(), nullable=False),
        sa.Column("bay_id", sa.Text(), nullable=False),
        sa.Column("alert_kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("created_at_ms", sa.Integer(), nullable=False),
        sa.Column("resolved_at_ms", sa.Integer(), nullable=True),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("alert_id"),
    )
    op.create_index(
        "idx_alerts_scenario_created",
        "alerts",
        ["scenario_id", sa.literal_column("created_at_ms DESC")],
        unique=False,
    )

    op.create_table(
        "ab_metrics",
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("erp_blind_stockouts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("erp_lost_revenue_clp", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "goodstock_rescued_sales",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "goodstock_rescued_revenue_clp",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "prevented_online_oversells",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("completed_restocks", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("engine_latency_ms", sa.Float(), server_default=sa.text("0.0"), nullable=False),
        sa.PrimaryKeyConstraint("scenario_id"),
    )

    op.create_table(
        "restock_assignments",
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("dispatched_at_ms", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("scenario_id", "sku_id"),
    )

    op.create_table(
        "store_settings",
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("reconciliation_window_seconds", sa.Integer(), nullable=False),
        sa.Column("low_confidence_threshold", sa.Float(), nullable=False),
        sa.Column(
            "shopper_sim_enabled",
            sa.Boolean(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("updated_at_ms", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("scenario_id"),
    )

    op.create_table(
        "metrics_history",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("ts_ms", sa.Integer(), nullable=False),
        sa.Column("erp_blind_stockouts", sa.Integer(), nullable=False),
        sa.Column("erp_lost_revenue_clp", sa.Integer(), nullable=False),
        sa.Column("goodstock_rescued_revenue_clp", sa.Integer(), nullable=False),
        sa.Column("completed_restocks", sa.Integer(), nullable=False),
        sa.Column("total_cbar_clp", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_metrics_history_scenario_id",
        "metrics_history",
        ["scenario_id", sa.literal_column("id DESC")],
        unique=False,
    )

    op.create_table(
        "operator_sessions",
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("operator_name", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("store_name", sa.Text(), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_at_ms", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("session_id"),
    )


def downgrade() -> None:
    op.drop_table("operator_sessions")
    op.drop_index("idx_metrics_history_scenario_id", table_name="metrics_history")
    op.drop_table("metrics_history")
    op.drop_table("store_settings")
    op.drop_table("restock_assignments")
    op.drop_table("ab_metrics")
    op.drop_index("idx_alerts_scenario_created", table_name="alerts")
    op.drop_table("alerts")
    op.drop_index("idx_misplaced_scenario_status", table_name="misplaced_items")
    op.drop_table("misplaced_items")
    op.drop_index("idx_pending_lots_fifo", table_name="pending_removal_lots")
    op.drop_table("pending_removal_lots")
    op.drop_table("processed_events")
    op.drop_table("inventory_state")
    op.drop_table("scenario_seq")
    op.drop_table("products")
