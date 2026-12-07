import sqlite3
from pathlib import Path

import pytest

from src.config import AppSettings
from src.gen.contracts import CatalogContract
from src.storage.repository import InventoryRepository


def test_app_settings_cors_and_ttl_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOODSTOCK_CORS_ORIGINS", "https://a.example.com/, https://b.example.com")
    monkeypatch.setenv("GOODSTOCK_LIVE_CAMERA_TTL_MS", "not-an-int")
    monkeypatch.setenv("GOODSTOCK_ENABLE_SHOPPER_SIM", "0")

    settings = AppSettings()
    assert settings.resolve_cors_origins() == ["https://a.example.com", "https://b.example.com"]
    assert settings.live_camera_ttl_ms == 60_000
    assert settings.enable_shopper_sim is False


async def test_legacy_pre_alembic_database_is_stamped_and_readable(
    tmp_path: Path,
    catalog: CatalogContract,
) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE products (
                sku_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                brand TEXT NOT NULL,
                category TEXT NOT NULL,
                price_clp INTEGER NOT NULL,
                unit_margin_clp INTEGER NOT NULL,
                shelf_capacity INTEGER NOT NULL,
                initial_stock INTEGER NOT NULL,
                bay_id TEXT NOT NULL,
                aisle TEXT NOT NULL,
                aisle_distance_m REAL NOT NULL,
                restock_seconds INTEGER NOT NULL,
                hourly_velocity REAL NOT NULL,
                substitute_sku_ids_json TEXT NOT NULL,
                image_slug TEXT NOT NULL,
                image_url TEXT NOT NULL,
                updated_at_ms INTEGER NOT NULL
            );
            CREATE TABLE scenario_seq (
                scenario_id TEXT PRIMARY KEY,
                seq INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE inventory_state (
                scenario_id TEXT NOT NULL,
                sku_id TEXT NOT NULL,
                erp_stock INTEGER NOT NULL,
                accounting_stock INTEGER NOT NULL,
                observed_shelf_stock INTEGER NOT NULL,
                pending_removals INTEGER NOT NULL,
                active_reservations INTEGER NOT NULL,
                available_online INTEGER NOT NULL,
                estimated_cart_stock REAL NOT NULL DEFAULT 0.0,
                stockout_probability REAL NOT NULL DEFAULT 0.0,
                updated_at_ms INTEGER NOT NULL,
                PRIMARY KEY (scenario_id, sku_id)
            );
            CREATE TABLE processed_events (
                event_id TEXT PRIMARY KEY,
                scenario_id TEXT NOT NULL,
                sku_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                response_json TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL
            );
            CREATE TABLE pending_removal_lots (
                lot_id TEXT PRIMARY KEY,
                scenario_id TEXT NOT NULL,
                sku_id TEXT NOT NULL,
                remaining_qty INTEGER NOT NULL,
                confidence REAL NOT NULL,
                created_at_ms INTEGER NOT NULL,
                expires_at_ms INTEGER NOT NULL,
                alerted INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE misplaced_items (
                drop_id TEXT PRIMARY KEY,
                scenario_id TEXT NOT NULL,
                sku_id TEXT NOT NULL,
                product_name TEXT NOT NULL,
                home_bay_id TEXT NOT NULL,
                found_zone_id TEXT NOT NULL,
                found_label TEXT NOT NULL,
                pos_x REAL NOT NULL,
                pos_y REAL NOT NULL DEFAULT 0.0,
                pos_z REAL NOT NULL,
                quantity INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL,
                recovered_at_ms INTEGER
            );
            CREATE TABLE alerts (
                alert_id TEXT PRIMARY KEY,
                scenario_id TEXT NOT NULL,
                sku_id TEXT NOT NULL,
                product_name TEXT NOT NULL,
                bay_id TEXT NOT NULL,
                alert_kind TEXT NOT NULL,
                status TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                confidence REAL NOT NULL,
                message TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL,
                resolved_at_ms INTEGER,
                resolution_note TEXT
            );
            CREATE TABLE ab_metrics (
                scenario_id TEXT PRIMARY KEY,
                erp_blind_stockouts INTEGER NOT NULL DEFAULT 0,
                erp_lost_revenue_clp INTEGER NOT NULL DEFAULT 0,
                goodstock_rescued_sales INTEGER NOT NULL DEFAULT 0,
                goodstock_rescued_revenue_clp INTEGER NOT NULL DEFAULT 0,
                prevented_online_oversells INTEGER NOT NULL DEFAULT 0,
                completed_restocks INTEGER NOT NULL DEFAULT 0,
                engine_latency_ms REAL NOT NULL DEFAULT 0.0
            );
            CREATE TABLE restock_assignments (
                scenario_id TEXT NOT NULL,
                sku_id TEXT NOT NULL,
                status TEXT NOT NULL,
                dispatched_at_ms INTEGER,
                PRIMARY KEY (scenario_id, sku_id)
            );
            CREATE TABLE store_settings (
                scenario_id TEXT PRIMARY KEY,
                reconciliation_window_seconds INTEGER NOT NULL,
                low_confidence_threshold REAL NOT NULL,
                shopper_sim_enabled INTEGER NOT NULL DEFAULT 0,
                updated_at_ms INTEGER NOT NULL
            );
            CREATE TABLE metrics_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scenario_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                ts_ms INTEGER NOT NULL,
                erp_blind_stockouts INTEGER NOT NULL,
                erp_lost_revenue_clp INTEGER NOT NULL,
                goodstock_rescued_revenue_clp INTEGER NOT NULL,
                completed_restocks INTEGER NOT NULL,
                total_cbar_clp INTEGER NOT NULL
            );
            CREATE TABLE operator_sessions (
                session_id TEXT PRIMARY KEY,
                operator_name TEXT NOT NULL,
                role TEXT NOT NULL,
                store_name TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                updated_at_ms INTEGER NOT NULL
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    repo = InventoryRepository(db_path=db_path, catalog=catalog)
    await repo.initialize()
    try:
        products = await repo.list_products()
        assert len(products) == len(catalog.products)
        inventory = await repo.get_inventory("sim_lider")
        assert len(inventory) == len(catalog.products)
    finally:
        await repo.close()

    verify_conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in verify_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "alembic_version" in tables
        assert "workspaces" in tables
        assert "mcp_workspace_configs" in tables
        version_row = verify_conn.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()
        assert version_row == ("0005",)
    finally:
        verify_conn.close()
