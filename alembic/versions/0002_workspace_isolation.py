from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _ws_expr() -> str:
    return "CASE WHEN scenario_id = 'live_camera' THEN 'shared' ELSE 'default' END"


def upgrade() -> None:
    op.create_table(
        "workspaces",
        sa.Column("workspace_id", sa.Text(), nullable=False),
        sa.Column("created_at_ms", sa.Integer(), nullable=False),
        sa.Column("last_seen_at_ms", sa.Integer(), nullable=False),
        sa.Column("expires_at_ms", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id"),
    )
    op.create_index("idx_workspaces_expires", "workspaces", ["expires_at_ms"], unique=False)

    op.create_table(
        "scenario_seq__new",
        sa.Column("workspace_id", sa.Text(), nullable=False),
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "scenario_id"),
    )
    op.execute(
        f"INSERT INTO scenario_seq__new (workspace_id, scenario_id, seq) "
        f"SELECT {_ws_expr()}, scenario_id, seq FROM scenario_seq"
    )
    op.drop_table("scenario_seq")
    op.rename_table("scenario_seq__new", "scenario_seq")

    op.create_table(
        "inventory_state__new",
        sa.Column("workspace_id", sa.Text(), nullable=False),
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
        sa.Column(
            "estimated_cart_stock",
            sa.Float(),
            server_default=sa.text("0.0"),
            nullable=False,
        ),
        sa.Column(
            "stockout_probability",
            sa.Float(),
            server_default=sa.text("0.0"),
            nullable=False,
        ),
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
        sa.PrimaryKeyConstraint("workspace_id", "scenario_id", "sku_id"),
    )
    op.execute(
        f"INSERT INTO inventory_state__new ("
        f"workspace_id, scenario_id, sku_id, erp_stock, accounting_stock, "
        f"observed_shelf_stock, pending_removals, active_cart_qty, misplaced_qty, "
        f"backroom_stock, active_reservations, available_online, estimated_cart_stock, "
        f"stockout_probability, updated_at_ms"
        f") SELECT {_ws_expr()}, scenario_id, sku_id, erp_stock, accounting_stock, "
        f"observed_shelf_stock, pending_removals, active_cart_qty, misplaced_qty, "
        f"backroom_stock, active_reservations, available_online, estimated_cart_stock, "
        f"stockout_probability, updated_at_ms FROM inventory_state"
    )
    op.drop_table("inventory_state")
    op.rename_table("inventory_state__new", "inventory_state")

    op.create_table(
        "processed_events__new",
        sa.Column("workspace_id", sa.Text(), nullable=False),
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("created_at_ms", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "event_id"),
    )
    op.execute(
        f"INSERT INTO processed_events__new ("
        f"workspace_id, event_id, scenario_id, sku_id, event_type, quantity, "
        f"response_json, created_at_ms"
        f") SELECT {_ws_expr()}, event_id, scenario_id, sku_id, event_type, quantity, "
        f"response_json, created_at_ms FROM processed_events"
    )
    op.drop_table("processed_events")
    op.rename_table("processed_events__new", "processed_events")
    op.create_index(
        "idx_processed_events_ws_scenario",
        "processed_events",
        ["workspace_id", "scenario_id"],
        unique=False,
    )

    op.execute("DROP INDEX IF EXISTS idx_pending_lots_fifo")
    op.create_table(
        "pending_removal_lots__new",
        sa.Column("workspace_id", sa.Text(), nullable=False),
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
        sa.PrimaryKeyConstraint("workspace_id", "lot_id"),
    )
    op.execute(
        f"INSERT INTO pending_removal_lots__new ("
        f"workspace_id, lot_id, scenario_id, sku_id, remaining_qty, confidence, "
        f"created_at_ms, expires_at_ms, alerted, cart_id, lot_state"
        f") SELECT {_ws_expr()}, lot_id, scenario_id, sku_id, remaining_qty, confidence, "
        f"created_at_ms, expires_at_ms, alerted, cart_id, lot_state FROM pending_removal_lots"
    )
    op.drop_table("pending_removal_lots")
    op.rename_table("pending_removal_lots__new", "pending_removal_lots")
    op.create_index(
        "idx_pending_lots_fifo",
        "pending_removal_lots",
        ["workspace_id", "scenario_id", "sku_id", "created_at_ms"],
        unique=False,
    )

    op.execute("DROP INDEX IF EXISTS idx_misplaced_scenario_status")
    op.create_table(
        "misplaced_items__new",
        sa.Column("workspace_id", sa.Text(), nullable=False),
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
        sa.PrimaryKeyConstraint("workspace_id", "drop_id"),
    )
    op.execute(
        f"INSERT INTO misplaced_items__new ("
        f"workspace_id, drop_id, scenario_id, sku_id, product_name, home_bay_id, "
        f"found_zone_id, found_label, pos_x, pos_y, pos_z, quantity, status, "
        f"created_at_ms, recovered_at_ms"
        f") SELECT {_ws_expr()}, drop_id, scenario_id, sku_id, product_name, home_bay_id, "
        f"found_zone_id, found_label, pos_x, pos_y, pos_z, quantity, status, "
        f"created_at_ms, recovered_at_ms FROM misplaced_items"
    )
    op.drop_table("misplaced_items")
    op.rename_table("misplaced_items__new", "misplaced_items")
    op.create_index(
        "idx_misplaced_scenario_status",
        "misplaced_items",
        ["workspace_id", "scenario_id", "status", "created_at_ms"],
        unique=False,
    )

    op.execute("DROP INDEX IF EXISTS idx_alerts_scenario_created")
    op.create_table(
        "alerts__new",
        sa.Column("workspace_id", sa.Text(), nullable=False),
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
        sa.PrimaryKeyConstraint("workspace_id", "alert_id"),
    )
    op.execute(
        f"INSERT INTO alerts__new ("
        f"workspace_id, alert_id, scenario_id, sku_id, product_name, bay_id, alert_kind, "
        f"status, quantity, confidence, message, created_at_ms, resolved_at_ms, resolution_note"
        f") SELECT {_ws_expr()}, alert_id, scenario_id, sku_id, product_name, bay_id, alert_kind, "
        f"status, quantity, confidence, message, created_at_ms, resolved_at_ms, resolution_note "
        f"FROM alerts"
    )
    op.drop_table("alerts")
    op.rename_table("alerts__new", "alerts")
    op.create_index(
        "idx_alerts_scenario_created",
        "alerts",
        ["workspace_id", "scenario_id", sa.literal_column("created_at_ms DESC")],
        unique=False,
    )

    op.create_table(
        "ab_metrics__new",
        sa.Column("workspace_id", sa.Text(), nullable=False),
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column(
            "erp_blind_stockouts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "erp_lost_revenue_clp",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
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
        sa.Column(
            "completed_restocks",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "engine_latency_ms",
            sa.Float(),
            server_default=sa.text("0.0"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("workspace_id", "scenario_id"),
    )
    op.execute(
        f"INSERT INTO ab_metrics__new ("
        f"workspace_id, scenario_id, erp_blind_stockouts, erp_lost_revenue_clp, "
        f"goodstock_rescued_sales, goodstock_rescued_revenue_clp, prevented_online_oversells, "
        f"completed_restocks, engine_latency_ms"
        f") SELECT {_ws_expr()}, scenario_id, erp_blind_stockouts, erp_lost_revenue_clp, "
        f"goodstock_rescued_sales, goodstock_rescued_revenue_clp, prevented_online_oversells, "
        f"completed_restocks, engine_latency_ms FROM ab_metrics"
    )
    op.drop_table("ab_metrics")
    op.rename_table("ab_metrics__new", "ab_metrics")

    op.create_table(
        "restock_assignments__new",
        sa.Column("workspace_id", sa.Text(), nullable=False),
        sa.Column("scenario_id", sa.Text(), nullable=False),
        sa.Column("sku_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("dispatched_at_ms", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "scenario_id", "sku_id"),
    )
    op.execute(
        f"INSERT INTO restock_assignments__new ("
        f"workspace_id, scenario_id, sku_id, status, dispatched_at_ms"
        f") SELECT {_ws_expr()}, scenario_id, sku_id, status, dispatched_at_ms "
        f"FROM restock_assignments"
    )
    op.drop_table("restock_assignments")
    op.rename_table("restock_assignments__new", "restock_assignments")

    op.create_table(
        "store_settings__new",
        sa.Column("workspace_id", sa.Text(), nullable=False),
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
        sa.PrimaryKeyConstraint("workspace_id", "scenario_id"),
    )
    op.execute(
        f"INSERT INTO store_settings__new ("
        f"workspace_id, scenario_id, reconciliation_window_seconds, "
        f"low_confidence_threshold, shopper_sim_enabled, updated_at_ms"
        f") SELECT {_ws_expr()}, scenario_id, reconciliation_window_seconds, "
        f"low_confidence_threshold, shopper_sim_enabled, updated_at_ms FROM store_settings"
    )
    op.drop_table("store_settings")
    op.rename_table("store_settings__new", "store_settings")

    op.execute("DROP INDEX IF EXISTS idx_metrics_history_scenario_id")
    op.create_table(
        "metrics_history__new",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("workspace_id", sa.Text(), nullable=False),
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
    op.execute(
        f"INSERT INTO metrics_history__new ("
        f"id, workspace_id, scenario_id, seq, ts_ms, erp_blind_stockouts, "
        f"erp_lost_revenue_clp, goodstock_rescued_revenue_clp, completed_restocks, total_cbar_clp"
        f") SELECT id, {_ws_expr()}, scenario_id, seq, ts_ms, erp_blind_stockouts, "
        f"erp_lost_revenue_clp, goodstock_rescued_revenue_clp, completed_restocks, total_cbar_clp "
        f"FROM metrics_history"
    )
    op.drop_table("metrics_history")
    op.rename_table("metrics_history__new", "metrics_history")
    op.create_index(
        "idx_metrics_history_scenario_id",
        "metrics_history",
        ["workspace_id", "scenario_id", sa.literal_column("id DESC")],
        unique=False,
    )

    op.create_table(
        "operator_sessions__new",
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
        "INSERT INTO operator_sessions__new ("
        "workspace_id, session_id, operator_name, role, store_name, active, updated_at_ms"
        ") SELECT 'default', session_id, operator_name, role, store_name, active, updated_at_ms "
        "FROM operator_sessions"
    )
    op.drop_table("operator_sessions")
    op.rename_table("operator_sessions__new", "operator_sessions")


def downgrade() -> None:
    op.drop_index("idx_workspaces_expires", table_name="workspaces")
    op.drop_table("workspaces")
