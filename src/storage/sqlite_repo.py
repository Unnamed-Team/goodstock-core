import asyncio
import json
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from src.domain.exceptions import (
    AlertNotFoundError,
    InvalidStateTransitionError,
    ScenarioNotFoundError,
    SkuNotFoundError,
)
from src.domain.schemas import (
    AcceptSubstituteResponse,
    EventIngestResponse,
    MetricsHistoryPoint,
    OperatorRole,
    OperatorSession,
    ScenarioResetResponse,
    StoreSettings,
    UpdateSessionRequest,
    UpdateStoreSettingsRequest,
)
from src.domain.state_machine import (
    apply_human_alert_resolution,
    apply_store_event,
    build_expired_window_alert,
    build_initial_inventory_state,
)
from src.gen.contracts import (
    ABMetrics,
    AcceptSubstituteRequest,
    AlertReviewRequest,
    AssignmentStatus,
    CatalogContract,
    MisplacedItem,
    ProductSpec,
    ReconciliationAlert,
    RestockDispatchResponse,
    ScenarioId,
    SkuInventoryState,
    StoreEventPayload,
    Vec3,
)

SCENARIO_IDS: tuple[ScenarioId, ...] = ("sim_lider", "live_camera")


class SqliteInventoryRepository:
    def __init__(self, db_path: Path | str, catalog: CatalogContract) -> None:
        self._db_target: str = str(db_path)
        self._catalog: CatalogContract = catalog
        self._products: list[ProductSpec] = list(catalog.products)
        self._products_by_sku: dict[str, ProductSpec] = {
            product.sku_id: product for product in catalog.products
        }
        self._locks: dict[ScenarioId, asyncio.Lock] = {
            "sim_lider": asyncio.Lock(),
            "live_camera": asyncio.Lock(),
        }
        self._executor: ThreadPoolExecutor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="goodstock-sqlite",
        )
        self._conn: sqlite3.Connection | None = None
        self._inventory: dict[ScenarioId, dict[str, SkuInventoryState]] = {
            "sim_lider": {},
            "live_camera": {},
        }
        self._alerts: dict[ScenarioId, list[ReconciliationAlert]] = {
            "sim_lider": [],
            "live_camera": [],
        }
        self._metrics: dict[ScenarioId, ABMetrics] = {
            scenario_id: self._default_metrics(scenario_id) for scenario_id in SCENARIO_IDS
        }
        self._seqs: dict[ScenarioId, int] = {
            "sim_lider": 0,
            "live_camera": 0,
        }
        self._assignments: dict[ScenarioId, dict[str, tuple[AssignmentStatus, int | None]]] = {
            "sim_lider": {},
            "live_camera": {},
        }
        self._misplaced_items: dict[ScenarioId, list[MisplacedItem]] = {
            "sim_lider": [],
            "live_camera": [],
        }
        self._settings: dict[ScenarioId, StoreSettings] = {
            scenario_id: self._default_settings(scenario_id) for scenario_id in SCENARIO_IDS
        }
        self._metrics_history: dict[ScenarioId, list[MetricsHistoryPoint]] = {
            "sim_lider": [],
            "live_camera": [],
        }
        self._session: OperatorSession = self._default_session()
        self._session_lock: asyncio.Lock = asyncio.Lock()
        self._products_lock: asyncio.Lock = asyncio.Lock()

    def _default_settings(self, scenario_id: ScenarioId) -> StoreSettings:
        return StoreSettings(
            scenario_id=scenario_id,
            reconciliation_window_seconds=self._catalog.reconciliation_window_seconds,
            low_confidence_threshold=self._catalog.low_confidence_threshold,
            shopper_sim_enabled=False,
            updated_at_ms=0,
        )

    def _default_session(self) -> OperatorSession:
        return OperatorSession(
            session_id="default",
            operator_name="Operador Turno",
            role="SUPERVISOR",
            store_name=self._catalog.store_name,
            active=True,
            updated_at_ms=0,
        )

    @staticmethod
    def _default_metrics(scenario_id: ScenarioId) -> ABMetrics:
        return ABMetrics(
            scenario_id=scenario_id,
            erp_blind_stockouts=0,
            erp_lost_revenue_clp=0,
            goodstock_rescued_sales=0,
            goodstock_rescued_revenue_clp=0,
            prevented_online_oversells=0,
            completed_restocks=0,
            engine_latency_ms=0.0,
        )

    @staticmethod
    def _resolve_now_ms(now_ms: int | None) -> int:
        return now_ms if now_ms is not None else int(time.time() * 1000)

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Repository is not initialized.")
        return self._conn

    def _execute_in_tx[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        conn = self._require_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = fn(conn)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    async def _run_db[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._execute_in_tx, fn)

    def _require_scenario(self, scenario_id: ScenarioId) -> None:
        if scenario_id not in self._locks:
            raise ScenarioNotFoundError(scenario_id)

    def _require_product(self, sku_id: str) -> ProductSpec:
        product = self._products_by_sku.get(sku_id)
        if product is None:
            raise SkuNotFoundError(sku_id)
        return product

    @staticmethod
    def _row_to_product_spec(row: sqlite3.Row) -> ProductSpec:
        raw_subs: object = json.loads(str(row["substitute_sku_ids_json"]))
        subs = [str(item) for item in raw_subs] if isinstance(raw_subs, list) else []
        return ProductSpec.model_validate(
            {
                "sku_id": str(row["sku_id"]),
                "name": str(row["name"]),
                "brand": str(row["brand"]),
                "category": str(row["category"]),
                "price_clp": int(row["price_clp"]),
                "unit_margin_clp": int(row["unit_margin_clp"]),
                "shelf_capacity": int(row["shelf_capacity"]),
                "initial_stock": int(row["initial_stock"]),
                "bay_id": str(row["bay_id"]),
                "aisle": str(row["aisle"]),
                "aisle_distance_m": float(row["aisle_distance_m"]),
                "restock_seconds": int(row["restock_seconds"]),
                "hourly_velocity": float(row["hourly_velocity"]),
                "substitute_sku_ids": subs,
                "image_slug": str(row["image_slug"]),
                "image_url": str(row["image_url"]),
            }
        )

    @staticmethod
    def _row_to_inventory_state(row: sqlite3.Row) -> SkuInventoryState:
        return SkuInventoryState.model_validate(
            {
                "scenario_id": str(row["scenario_id"]),
                "sku_id": str(row["sku_id"]),
                "erp_stock": int(row["erp_stock"]),
                "accounting_stock": int(row["accounting_stock"]),
                "observed_shelf_stock": int(row["observed_shelf_stock"]),
                "pending_removals": int(row["pending_removals"]),
                "active_cart_qty": int(row["active_cart_qty"]),
                "misplaced_qty": int(row["misplaced_qty"]),
                "backroom_stock": int(row["backroom_stock"]),
                "active_reservations": int(row["active_reservations"]),
                "available_online": int(row["available_online"]),
                "estimated_cart_stock": float(row["estimated_cart_stock"]),
                "stockout_probability": float(row["stockout_probability"]),
                "updated_at_ms": int(row["updated_at_ms"]),
            }
        )

    @staticmethod
    def _row_to_alert(row: sqlite3.Row) -> ReconciliationAlert:
        resolved_raw = row["resolved_at_ms"]
        note_raw = row["resolution_note"]
        return ReconciliationAlert.model_validate(
            {
                "alert_id": str(row["alert_id"]),
                "scenario_id": str(row["scenario_id"]),
                "sku_id": str(row["sku_id"]),
                "product_name": str(row["product_name"]),
                "bay_id": str(row["bay_id"]),
                "alert_kind": str(row["alert_kind"]),
                "status": str(row["status"]),
                "quantity": int(row["quantity"]),
                "confidence": float(row["confidence"]),
                "message": str(row["message"]),
                "created_at_ms": int(row["created_at_ms"]),
                "resolved_at_ms": int(resolved_raw) if resolved_raw is not None else None,
                "resolution_note": str(note_raw) if note_raw is not None else None,
            }
        )

    @staticmethod
    def _row_to_metrics(row: sqlite3.Row) -> ABMetrics:
        return ABMetrics.model_validate(
            {
                "scenario_id": str(row["scenario_id"]),
                "erp_blind_stockouts": int(row["erp_blind_stockouts"]),
                "erp_lost_revenue_clp": int(row["erp_lost_revenue_clp"]),
                "goodstock_rescued_sales": int(row["goodstock_rescued_sales"]),
                "goodstock_rescued_revenue_clp": int(row["goodstock_rescued_revenue_clp"]),
                "prevented_online_oversells": int(row["prevented_online_oversells"]),
                "completed_restocks": int(row["completed_restocks"]),
                "engine_latency_ms": float(row["engine_latency_ms"]),
            }
        )

    @staticmethod
    def _row_to_misplaced_item(row: sqlite3.Row) -> MisplacedItem:
        return MisplacedItem.model_validate(
            {
                "drop_id": str(row["drop_id"]),
                "scenario_id": str(row["scenario_id"]),
                "sku_id": str(row["sku_id"]),
                "product_name": str(row["product_name"]),
                "home_bay_id": str(row["home_bay_id"]),
                "found_zone_id": str(row["found_zone_id"]),
                "found_label": str(row["found_label"]),
                "position": {
                    "x": float(row["pos_x"]),
                    "y": float(row["pos_y"]),
                    "z": float(row["pos_z"]),
                },
                "quantity": int(row["quantity"]),
                "status": str(row["status"]),
                "created_at_ms": int(row["created_at_ms"]),
            }
        )

    @staticmethod
    def _upsert_inventory_state(conn: sqlite3.Connection, state: SkuInventoryState) -> None:
        conn.execute(
            (
                "INSERT INTO inventory_state ("
                "scenario_id, sku_id, erp_stock, accounting_stock, observed_shelf_stock, "
                "pending_removals, active_cart_qty, misplaced_qty, backroom_stock, "
                "active_reservations, available_online, estimated_cart_stock, "
                "stockout_probability, updated_at_ms"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(scenario_id, sku_id) DO UPDATE SET "
                "erp_stock = excluded.erp_stock, "
                "accounting_stock = excluded.accounting_stock, "
                "observed_shelf_stock = excluded.observed_shelf_stock, "
                "pending_removals = excluded.pending_removals, "
                "active_cart_qty = excluded.active_cart_qty, "
                "misplaced_qty = excluded.misplaced_qty, "
                "backroom_stock = excluded.backroom_stock, "
                "active_reservations = excluded.active_reservations, "
                "available_online = excluded.available_online, "
                "estimated_cart_stock = excluded.estimated_cart_stock, "
                "stockout_probability = excluded.stockout_probability, "
                "updated_at_ms = excluded.updated_at_ms"
            ),
            (
                state.scenario_id,
                state.sku_id,
                state.erp_stock,
                state.accounting_stock,
                state.observed_shelf_stock,
                state.pending_removals,
                state.active_cart_qty,
                state.misplaced_qty,
                state.backroom_stock,
                state.active_reservations,
                state.available_online,
                state.estimated_cart_stock,
                state.stockout_probability,
                state.updated_at_ms,
            ),
        )

    @staticmethod
    def _insert_alert(conn: sqlite3.Connection, alert: ReconciliationAlert) -> None:
        conn.execute(
            (
                "INSERT INTO alerts ("
                "alert_id, scenario_id, sku_id, product_name, bay_id, alert_kind, "
                "status, quantity, confidence, message, created_at_ms, "
                "resolved_at_ms, resolution_note"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            (
                alert.alert_id,
                alert.scenario_id,
                alert.sku_id,
                alert.product_name,
                alert.bay_id,
                alert.alert_kind,
                alert.status,
                alert.quantity,
                alert.confidence,
                alert.message,
                alert.created_at_ms,
                alert.resolved_at_ms,
                alert.resolution_note,
            ),
        )

    @staticmethod
    def _increment_seq(conn: sqlite3.Connection, scenario_id: ScenarioId) -> int:
        conn.execute(
            "UPDATE scenario_seq SET seq = seq + 1 WHERE scenario_id = ?",
            (scenario_id,),
        )
        row = conn.execute(
            "SELECT seq FROM scenario_seq WHERE scenario_id = ?",
            (scenario_id,),
        ).fetchone()
        if row is None:
            raise ScenarioNotFoundError(scenario_id)
        return int(row["seq"])

    @staticmethod
    def _consume_pending_lots_fifo(
        conn: sqlite3.Connection,
        scenario_id: ScenarioId,
        sku_id: str,
        quantity: int,
        cart_id: str | None = None,
        lot_state: str = "IN_CART",
    ) -> None:
        if quantity <= 0:
            return
        to_consume = quantity
        if cart_id is not None:
            cart_rows = conn.execute(
                (
                    "SELECT lot_id, remaining_qty FROM pending_removal_lots "
                    "WHERE scenario_id = ? AND sku_id = ? AND cart_id = ? "
                    "AND lot_state = ? AND remaining_qty > 0 "
                    "ORDER BY created_at_ms ASC, lot_id ASC"
                ),
                (scenario_id, sku_id, cart_id, lot_state),
            ).fetchall()
            for row in cart_rows:
                if to_consume <= 0:
                    break
                lot_remaining = int(row["remaining_qty"])
                take = min(to_consume, lot_remaining)
                conn.execute(
                    "UPDATE pending_removal_lots SET remaining_qty = ? WHERE lot_id = ?",
                    (lot_remaining - take, str(row["lot_id"])),
                )
                to_consume -= take
        if to_consume <= 0:
            return
        rows = conn.execute(
            (
                "SELECT lot_id, remaining_qty FROM pending_removal_lots "
                "WHERE scenario_id = ? AND sku_id = ? AND lot_state = ? AND remaining_qty > 0 "
                "ORDER BY created_at_ms ASC, lot_id ASC"
            ),
            (scenario_id, sku_id, lot_state),
        ).fetchall()
        for row in rows:
            if to_consume <= 0:
                break
            lot_remaining = int(row["remaining_qty"])
            take = min(to_consume, lot_remaining)
            conn.execute(
                "UPDATE pending_removal_lots SET remaining_qty = ? WHERE lot_id = ?",
                (lot_remaining - take, str(row["lot_id"])),
            )
            to_consume -= take

    @staticmethod
    def _mark_pending_lots_misplaced(
        conn: sqlite3.Connection,
        scenario_id: ScenarioId,
        sku_id: str,
        quantity: int,
        cart_id: str | None,
        now_ms: int,
        expires_at_ms: int,
        drop_id: str,
    ) -> None:
        if quantity <= 0:
            return
        SqliteInventoryRepository._consume_pending_lots_fifo(
            conn=conn,
            scenario_id=scenario_id,
            sku_id=sku_id,
            quantity=quantity,
            cart_id=cart_id,
            lot_state="IN_CART",
        )
        conn.execute(
            (
                "INSERT INTO pending_removal_lots ("
                "lot_id, scenario_id, sku_id, remaining_qty, confidence, "
                "created_at_ms, expires_at_ms, alerted, cart_id, lot_state"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, 'MISPLACED')"
            ),
            (
                f"lot:misplaced:{drop_id}",
                scenario_id,
                sku_id,
                quantity,
                0.95,
                now_ms,
                expires_at_ms,
            ),
        )

    def _load_sku_state(
        self,
        conn: sqlite3.Connection,
        scenario_id: ScenarioId,
        sku_id: str,
    ) -> SkuInventoryState:
        row = conn.execute(
            "SELECT * FROM inventory_state WHERE scenario_id = ? AND sku_id = ?",
            (scenario_id, sku_id),
        ).fetchone()
        if row is None:
            raise SkuNotFoundError(sku_id)
        return self._row_to_inventory_state(row)

    def _load_metrics_row(self, conn: sqlite3.Connection, scenario_id: ScenarioId) -> ABMetrics:
        row = conn.execute(
            "SELECT * FROM ab_metrics WHERE scenario_id = ?",
            (scenario_id,),
        ).fetchone()
        if row is None:
            return self._default_metrics(scenario_id)
        return self._row_to_metrics(row)

    def _load_all_into_ram(self, conn: sqlite3.Connection) -> None:
        product_rows = conn.execute("SELECT * FROM products").fetchall()
        loaded_products_by_sku = {
            str(row["sku_id"]): self._row_to_product_spec(row)
            for row in product_rows
        }
        ordered_products: dict[str, ProductSpec] = {}
        for catalog_product in self._catalog.products:
            loaded = loaded_products_by_sku.get(catalog_product.sku_id)
            ordered_products[catalog_product.sku_id] = (
                loaded if loaded is not None else catalog_product
            )
        for sku_id, loaded in loaded_products_by_sku.items():
            if sku_id not in ordered_products:
                ordered_products[sku_id] = loaded
        self._products_by_sku = ordered_products
        self._products = list(ordered_products.values())

        for scenario_id in SCENARIO_IDS:
            seq_row = conn.execute(
                "SELECT seq FROM scenario_seq WHERE scenario_id = ?",
                (scenario_id,),
            ).fetchone()
            self._seqs[scenario_id] = int(seq_row["seq"]) if seq_row is not None else 0

            inv_rows = conn.execute(
                "SELECT * FROM inventory_state WHERE scenario_id = ?",
                (scenario_id,),
            ).fetchall()
            self._inventory[scenario_id] = {
                str(row["sku_id"]): self._row_to_inventory_state(row) for row in inv_rows
            }

            alert_rows = conn.execute(
                (
                    "SELECT * FROM alerts WHERE scenario_id = ? "
                    "ORDER BY created_at_ms DESC, alert_id DESC"
                ),
                (scenario_id,),
            ).fetchall()
            self._alerts[scenario_id] = [self._row_to_alert(row) for row in alert_rows]
            self._metrics[scenario_id] = self._load_metrics_row(conn, scenario_id)

            assign_rows = conn.execute(
                (
                    "SELECT sku_id, status, dispatched_at_ms "
                    "FROM restock_assignments WHERE scenario_id = ?"
                ),
                (scenario_id,),
            ).fetchall()
            loaded_assignments: dict[str, tuple[AssignmentStatus, int | None]] = {}
            for row in assign_rows:
                raw_status = str(row["status"])
                status: AssignmentStatus = (
                    "DISPATCHED"
                    if raw_status == "DISPATCHED"
                    else ("RESTOCKING" if raw_status == "RESTOCKING" else "IDLE")
                )
                dispatched_raw = row["dispatched_at_ms"]
                loaded_assignments[str(row["sku_id"])] = (
                    status,
                    int(dispatched_raw) if dispatched_raw is not None else None,
                )
            self._assignments[scenario_id] = loaded_assignments

            misplaced_rows = conn.execute(
                (
                    "SELECT * FROM misplaced_items "
                    "WHERE scenario_id = ? AND status != 'RECOVERED' "
                    "ORDER BY created_at_ms ASC, drop_id ASC"
                ),
                (scenario_id,),
            ).fetchall()
            self._misplaced_items[scenario_id] = [
                self._row_to_misplaced_item(row) for row in misplaced_rows
            ]

            settings_row = conn.execute(
                "SELECT * FROM store_settings WHERE scenario_id = ?",
                (scenario_id,),
            ).fetchone()
            if settings_row is not None:
                self._settings[scenario_id] = StoreSettings(
                    scenario_id=scenario_id,
                    reconciliation_window_seconds=int(
                        settings_row["reconciliation_window_seconds"]
                    ),
                    low_confidence_threshold=float(settings_row["low_confidence_threshold"]),
                    shopper_sim_enabled=bool(settings_row["shopper_sim_enabled"]),
                    updated_at_ms=int(settings_row["updated_at_ms"]),
                )

            history_rows = conn.execute(
                (
                    "SELECT scenario_id, seq, ts_ms, erp_blind_stockouts, "
                    "erp_lost_revenue_clp, goodstock_rescued_revenue_clp, "
                    "completed_restocks, total_cbar_clp "
                    "FROM metrics_history WHERE scenario_id = ? "
                    "ORDER BY id DESC LIMIT 60"
                ),
                (scenario_id,),
            ).fetchall()
            loaded_history: list[MetricsHistoryPoint] = [
                MetricsHistoryPoint(
                    scenario_id=scenario_id,
                    seq=int(h["seq"]),
                    ts_ms=int(h["ts_ms"]),
                    erp_blind_stockouts=int(h["erp_blind_stockouts"]),
                    erp_lost_revenue_clp=int(h["erp_lost_revenue_clp"]),
                    goodstock_rescued_revenue_clp=int(h["goodstock_rescued_revenue_clp"]),
                    completed_restocks=int(h["completed_restocks"]),
                    total_cbar_clp=int(h["total_cbar_clp"]),
                )
                for h in reversed(history_rows)
            ]
            self._metrics_history[scenario_id] = loaded_history

        session_row = conn.execute(
            "SELECT * FROM operator_sessions WHERE session_id = ?",
            ("default",),
        ).fetchone()
        if session_row is not None:
            raw_role = str(session_row["role"])
            role: OperatorRole = "RESTOCKER" if raw_role == "RESTOCKER" else "SUPERVISOR"
            self._session = OperatorSession(
                session_id=str(session_row["session_id"]),
                operator_name=str(session_row["operator_name"]),
                role=role,
                store_name=str(session_row["store_name"]),
                active=bool(session_row["active"]),
                updated_at_ms=int(session_row["updated_at_ms"]),
            )

    def _init_schema_sync(self, conn: sqlite3.Connection, now_ms: int) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS products ("
            "sku_id TEXT PRIMARY KEY, "
            "name TEXT NOT NULL, "
            "brand TEXT NOT NULL, "
            "category TEXT NOT NULL, "
            "price_clp INTEGER NOT NULL, "
            "unit_margin_clp INTEGER NOT NULL, "
            "shelf_capacity INTEGER NOT NULL, "
            "initial_stock INTEGER NOT NULL, "
            "bay_id TEXT NOT NULL, "
            "aisle TEXT NOT NULL, "
            "aisle_distance_m REAL NOT NULL, "
            "restock_seconds INTEGER NOT NULL, "
            "hourly_velocity REAL NOT NULL, "
            "substitute_sku_ids_json TEXT NOT NULL, "
            "image_slug TEXT NOT NULL, "
            "image_url TEXT NOT NULL, "
            "updated_at_ms INTEGER NOT NULL"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS scenario_seq ("
            "scenario_id TEXT PRIMARY KEY, "
            "seq INTEGER NOT NULL DEFAULT 0"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS inventory_state ("
            "scenario_id TEXT NOT NULL, "
            "sku_id TEXT NOT NULL, "
            "erp_stock INTEGER NOT NULL CHECK (erp_stock >= 0), "
            "accounting_stock INTEGER NOT NULL CHECK (accounting_stock >= 0), "
            "observed_shelf_stock INTEGER NOT NULL CHECK (observed_shelf_stock >= 0), "
            "pending_removals INTEGER NOT NULL CHECK (pending_removals >= 0), "
            "active_cart_qty INTEGER NOT NULL DEFAULT 0 CHECK (active_cart_qty >= 0), "
            "misplaced_qty INTEGER NOT NULL DEFAULT 0 CHECK (misplaced_qty >= 0), "
            "backroom_stock INTEGER NOT NULL DEFAULT 0 CHECK (backroom_stock >= 0), "
            "active_reservations INTEGER NOT NULL CHECK (active_reservations >= 0), "
            "available_online INTEGER NOT NULL CHECK (available_online >= 0), "
            "estimated_cart_stock REAL NOT NULL DEFAULT 0.0, "
            "stockout_probability REAL NOT NULL DEFAULT 0.0, "
            "updated_at_ms INTEGER NOT NULL, "
            "PRIMARY KEY (scenario_id, sku_id)"
            ")"
        )
        inv_columns = {
            str(col["name"])
            for col in conn.execute("PRAGMA table_info(inventory_state)").fetchall()
        }
        if "backroom_stock" not in inv_columns:
            conn.execute(
                "ALTER TABLE inventory_state "
                "ADD COLUMN backroom_stock INTEGER NOT NULL DEFAULT 0"
            )
        if "active_cart_qty" not in inv_columns:
            conn.execute(
                "ALTER TABLE inventory_state "
                "ADD COLUMN active_cart_qty INTEGER NOT NULL DEFAULT 0"
            )
        if "misplaced_qty" not in inv_columns:
            conn.execute(
                "ALTER TABLE inventory_state "
                "ADD COLUMN misplaced_qty INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS processed_events ("
            "event_id TEXT PRIMARY KEY, "
            "scenario_id TEXT NOT NULL, "
            "sku_id TEXT NOT NULL, "
            "event_type TEXT NOT NULL, "
            "quantity INTEGER NOT NULL, "
            "response_json TEXT NOT NULL, "
            "created_at_ms INTEGER NOT NULL"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS pending_removal_lots ("
            "lot_id TEXT PRIMARY KEY, "
            "scenario_id TEXT NOT NULL, "
            "sku_id TEXT NOT NULL, "
            "remaining_qty INTEGER NOT NULL CHECK (remaining_qty >= 0), "
            "confidence REAL NOT NULL, "
            "created_at_ms INTEGER NOT NULL, "
            "expires_at_ms INTEGER NOT NULL, "
            "alerted INTEGER NOT NULL DEFAULT 0, "
            "cart_id TEXT, "
            "lot_state TEXT NOT NULL DEFAULT 'IN_CART'"
            ")"
        )
        lot_columns = {
            str(col["name"])
            for col in conn.execute("PRAGMA table_info(pending_removal_lots)").fetchall()
        }
        if "cart_id" not in lot_columns:
            conn.execute("ALTER TABLE pending_removal_lots ADD COLUMN cart_id TEXT")
        if "lot_state" not in lot_columns:
            conn.execute(
                "ALTER TABLE pending_removal_lots "
                "ADD COLUMN lot_state TEXT NOT NULL DEFAULT 'IN_CART'"
            )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS misplaced_items ("
            "drop_id TEXT PRIMARY KEY, "
            "scenario_id TEXT NOT NULL, "
            "sku_id TEXT NOT NULL, "
            "product_name TEXT NOT NULL, "
            "home_bay_id TEXT NOT NULL, "
            "found_zone_id TEXT NOT NULL, "
            "found_label TEXT NOT NULL, "
            "pos_x REAL NOT NULL, "
            "pos_y REAL NOT NULL DEFAULT 0.0, "
            "pos_z REAL NOT NULL, "
            "quantity INTEGER NOT NULL CHECK (quantity > 0), "
            "status TEXT NOT NULL, "
            "created_at_ms INTEGER NOT NULL, "
            "recovered_at_ms INTEGER"
            ")"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_misplaced_scenario_status "
            "ON misplaced_items (scenario_id, status, created_at_ms)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS alerts ("
            "alert_id TEXT PRIMARY KEY, "
            "scenario_id TEXT NOT NULL, "
            "sku_id TEXT NOT NULL, "
            "product_name TEXT NOT NULL, "
            "bay_id TEXT NOT NULL, "
            "alert_kind TEXT NOT NULL, "
            "status TEXT NOT NULL, "
            "quantity INTEGER NOT NULL, "
            "confidence REAL NOT NULL, "
            "message TEXT NOT NULL, "
            "created_at_ms INTEGER NOT NULL, "
            "resolved_at_ms INTEGER, "
            "resolution_note TEXT"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ab_metrics ("
            "scenario_id TEXT PRIMARY KEY, "
            "erp_blind_stockouts INTEGER NOT NULL DEFAULT 0, "
            "erp_lost_revenue_clp INTEGER NOT NULL DEFAULT 0, "
            "goodstock_rescued_sales INTEGER NOT NULL DEFAULT 0, "
            "goodstock_rescued_revenue_clp INTEGER NOT NULL DEFAULT 0, "
            "prevented_online_oversells INTEGER NOT NULL DEFAULT 0, "
            "completed_restocks INTEGER NOT NULL DEFAULT 0, "
            "engine_latency_ms REAL NOT NULL DEFAULT 0.0"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS restock_assignments ("
            "scenario_id TEXT NOT NULL, "
            "sku_id TEXT NOT NULL, "
            "status TEXT NOT NULL, "
            "dispatched_at_ms INTEGER, "
            "PRIMARY KEY (scenario_id, sku_id)"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS store_settings ("
            "scenario_id TEXT PRIMARY KEY, "
            "reconciliation_window_seconds INTEGER NOT NULL, "
            "low_confidence_threshold REAL NOT NULL, "
            "shopper_sim_enabled INTEGER NOT NULL DEFAULT 0, "
            "updated_at_ms INTEGER NOT NULL"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS metrics_history ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "scenario_id TEXT NOT NULL, "
            "seq INTEGER NOT NULL, "
            "ts_ms INTEGER NOT NULL, "
            "erp_blind_stockouts INTEGER NOT NULL, "
            "erp_lost_revenue_clp INTEGER NOT NULL, "
            "goodstock_rescued_revenue_clp INTEGER NOT NULL, "
            "completed_restocks INTEGER NOT NULL, "
            "total_cbar_clp INTEGER NOT NULL"
            ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS operator_sessions ("
            "session_id TEXT PRIMARY KEY, "
            "operator_name TEXT NOT NULL, "
            "role TEXT NOT NULL, "
            "store_name TEXT NOT NULL, "
            "active INTEGER NOT NULL DEFAULT 1, "
            "updated_at_ms INTEGER NOT NULL"
            ")"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_metrics_history_scenario_id "
            "ON metrics_history (scenario_id, id DESC)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO operator_sessions ("
            "session_id, operator_name, role, store_name, active, updated_at_ms"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            (
                "default",
                "Operador Turno",
                "SUPERVISOR",
                self._catalog.store_name,
                1,
                now_ms,
            ),
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pending_lots_fifo "
            "ON pending_removal_lots (scenario_id, sku_id, created_at_ms)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_alerts_scenario_created "
            "ON alerts (scenario_id, created_at_ms DESC)"
        )

        for product in self._catalog.products:
            resolved_image_url = product.image_url or f"/products/{product.image_slug}.webp"
            conn.execute(
                (
                    "INSERT OR IGNORE INTO products ("
                    "sku_id, name, brand, category, price_clp, unit_margin_clp, "
                    "shelf_capacity, initial_stock, bay_id, aisle, aisle_distance_m, "
                    "restock_seconds, hourly_velocity, substitute_sku_ids_json, "
                    "image_slug, image_url, updated_at_ms"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                (
                    product.sku_id,
                    product.name,
                    product.brand,
                    product.category,
                    product.price_clp,
                    product.unit_margin_clp,
                    product.shelf_capacity,
                    product.initial_stock,
                    product.bay_id,
                    product.aisle,
                    product.aisle_distance_m,
                    product.restock_seconds,
                    product.hourly_velocity,
                    json.dumps(product.substitute_sku_ids),
                    product.image_slug,
                    resolved_image_url,
                    now_ms,
                ),
            )

        for scenario_id in SCENARIO_IDS:
            conn.execute(
                "INSERT OR IGNORE INTO scenario_seq (scenario_id, seq) VALUES (?, 0)",
                (scenario_id,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO ab_metrics (scenario_id) VALUES (?)",
                (scenario_id,),
            )
            default_settings = self._default_settings(scenario_id)
            conn.execute(
                "INSERT OR IGNORE INTO store_settings ("
                "scenario_id, reconciliation_window_seconds, "
                "low_confidence_threshold, shopper_sim_enabled, updated_at_ms"
                ") VALUES (?, ?, ?, ?, ?)",
                (
                    scenario_id,
                    default_settings.reconciliation_window_seconds,
                    default_settings.low_confidence_threshold,
                    int(default_settings.shopper_sim_enabled),
                    now_ms,
                ),
            )
            for product in self._products:
                initial_state = build_initial_inventory_state(scenario_id, product, now_ms)
                conn.execute(
                    (
                        "INSERT OR IGNORE INTO inventory_state ("
                        "scenario_id, sku_id, erp_stock, accounting_stock, "
                        "observed_shelf_stock, pending_removals, backroom_stock, "
                        "active_reservations, available_online, estimated_cart_stock, "
                        "stockout_probability, updated_at_ms"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                    ),
                    (
                        initial_state.scenario_id,
                        initial_state.sku_id,
                        initial_state.erp_stock,
                        initial_state.accounting_stock,
                        initial_state.observed_shelf_stock,
                        initial_state.pending_removals,
                        initial_state.backroom_stock,
                        initial_state.active_reservations,
                        initial_state.available_online,
                        initial_state.estimated_cart_stock,
                        initial_state.stockout_probability,
                        initial_state.updated_at_ms,
                    ),
                )

    async def initialize(self) -> None:
        if self._db_target != ":memory:" and not self._db_target.startswith("file:"):
            Path(self._db_target).parent.mkdir(parents=True, exist_ok=True)

        def _init_sync() -> None:
            conn = sqlite3.connect(
                self._db_target,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            self._conn = conn

            now_ms = int(time.time() * 1000)
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._init_schema_sync(conn, now_ms)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            self._load_all_into_ram(conn)

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, _init_sync)

    async def close(self) -> None:
        def _close_sync() -> None:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(self._executor, _close_sync)
        finally:
            self._executor.shutdown(wait=True)

    def get_products(self) -> list[ProductSpec]:
        return list(self._products_by_sku.values())

    async def list_products(self) -> list[ProductSpec]:
        async with self._products_lock:
            return list(self._products_by_sku.values())

    async def update_product_image(
        self,
        sku_id: str,
        image_url: str,
        now_ms: int | None = None,
    ) -> ProductSpec:
        cleaned_url = image_url.strip()
        if not cleaned_url or len(cleaned_url) > 2048:
            raise InvalidStateTransitionError(
                "La URL de imagen debe tener entre 1 y 2048 caracteres.",
                details={"sku_id": sku_id},
            )
        ts = self._resolve_now_ms(now_ms)
        async with self._products_lock:
            existing = self._require_product(sku_id)
            updated = existing.model_copy(update={"image_url": cleaned_url})

            def _tx(conn: sqlite3.Connection) -> None:
                cursor = conn.execute(
                    "UPDATE products SET image_url = ?, updated_at_ms = ? WHERE sku_id = ?",
                    (cleaned_url, ts, sku_id),
                )
                if cursor.rowcount == 0:
                    raise SkuNotFoundError(sku_id)

            await self._run_db(_tx)
            self._products_by_sku[sku_id] = updated
            self._products = list(self._products_by_sku.values())
            return updated

    def get_inventory(self, scenario_id: ScenarioId) -> list[SkuInventoryState]:
        self._require_scenario(scenario_id)
        inv_map = self._inventory[scenario_id]
        ordered: list[SkuInventoryState] = []
        for product in self._products:
            state = inv_map.get(product.sku_id)
            if state is not None:
                ordered.append(state)
        return ordered

    def get_inventory_map(self, scenario_id: ScenarioId) -> dict[str, SkuInventoryState]:
        self._require_scenario(scenario_id)
        return dict(self._inventory[scenario_id])

    def get_alerts(self, scenario_id: ScenarioId) -> list[ReconciliationAlert]:
        self._require_scenario(scenario_id)
        return list(self._alerts[scenario_id])

    def get_metrics(self, scenario_id: ScenarioId) -> ABMetrics:
        self._require_scenario(scenario_id)
        return self._metrics[scenario_id]

    def get_seq(self, scenario_id: ScenarioId) -> int:
        self._require_scenario(scenario_id)
        return self._seqs[scenario_id]

    def get_assignments(
        self,
        scenario_id: ScenarioId,
    ) -> dict[str, tuple[AssignmentStatus, int | None]]:
        self._require_scenario(scenario_id)
        return dict(self._assignments[scenario_id])

    def get_misplaced_items(self, scenario_id: ScenarioId) -> list[MisplacedItem]:
        self._require_scenario(scenario_id)
        return list(self._misplaced_items[scenario_id])

    async def mark_misplaced_dispatched(
        self,
        scenario_id: ScenarioId,
        drop_id: str,
    ) -> MisplacedItem | None:
        self._require_scenario(scenario_id)
        async with self._locks[scenario_id]:
            def _tx(conn: sqlite3.Connection) -> MisplacedItem | None:
                row = conn.execute(
                    "SELECT * FROM misplaced_items WHERE scenario_id = ? AND drop_id = ?",
                    (scenario_id, drop_id),
                ).fetchone()
                if row is None or str(row["status"]) != "MISPLACED":
                    return None
                conn.execute(
                    (
                        "UPDATE misplaced_items SET status = 'RETRIEVAL_DISPATCHED' "
                        "WHERE scenario_id = ? AND drop_id = ?"
                    ),
                    (scenario_id, drop_id),
                )
                updated_row = conn.execute(
                    "SELECT * FROM misplaced_items WHERE scenario_id = ? AND drop_id = ?",
                    (scenario_id, drop_id),
                ).fetchone()
                return self._row_to_misplaced_item(updated_row) if updated_row is not None else None

            updated = await self._run_db(_tx)
            if updated is not None:
                self._misplaced_items[scenario_id] = [
                    updated if item.drop_id == drop_id else item
                    for item in self._misplaced_items[scenario_id]
                ]
            return updated

    async def apply_event(
        self,
        event: StoreEventPayload,
        now_ms: int | None = None,
    ) -> EventIngestResponse:
        self._require_scenario(event.scenario_id)
        ts = (
            now_ms
            if now_ms is not None
            else (event.timestamp_ms if event.timestamp_ms is not None else int(time.time() * 1000))
        )

        async with self._locks[event.scenario_id]:
            existing_assign = self._assignments[event.scenario_id].get(event.sku_id)
            scenario_settings = self._settings[event.scenario_id]

            def _tx(
                conn: sqlite3.Connection,
            ) -> tuple[
                EventIngestResponse,
                SkuInventoryState | None,
                bool,
                tuple[AssignmentStatus, int | None] | None,
                ReconciliationAlert | None,
                ABMetrics | None,
                int | None,
                MisplacedItem | None,
                str | None,
            ]:
                existing = conn.execute(
                    "SELECT response_json FROM processed_events WHERE event_id = ?",
                    (event.event_id,),
                ).fetchone()
                if existing is not None:
                    stored = EventIngestResponse.model_validate_json(str(existing["response_json"]))
                    return (
                        stored.model_copy(update={"deduplicated": True}),
                        None,
                        False,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                    )

                product = self._require_product(event.sku_id)
                current = self._load_sku_state(conn, event.scenario_id, event.sku_id)
                outcome = apply_store_event(
                    current=current,
                    event=event,
                    product=product,
                    low_confidence_threshold=scenario_settings.low_confidence_threshold,
                    now_ms=ts,
                )

                self._upsert_inventory_state(conn, outcome.next_state)

                if outcome.matched_pending_removals > 0:
                    consume_state = (
                        "MISPLACED" if event.event_type == "MISPLACED_RECOVERED" else "IN_CART"
                    )
                    self._consume_pending_lots_fifo(
                        conn,
                        event.scenario_id,
                        event.sku_id,
                        outcome.matched_pending_removals,
                        cart_id=event.cart_id,
                        lot_state=consume_state,
                    )

                if outcome.new_pending_removal_qty > 0:
                    expires_at_ms = ts + scenario_settings.reconciliation_window_seconds * 1000
                    conn.execute(
                        (
                            "INSERT INTO pending_removal_lots ("
                            "lot_id, scenario_id, sku_id, remaining_qty, confidence, "
                            "created_at_ms, expires_at_ms, alerted, cart_id, lot_state"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 'IN_CART')"
                        ),
                        (
                            f"lot:{event.event_id}",
                            event.scenario_id,
                            event.sku_id,
                            outcome.new_pending_removal_qty,
                            event.confidence,
                            ts,
                            expires_at_ms,
                            event.cart_id,
                        ),
                    )

                new_misplaced: MisplacedItem | None = None
                recovered_drop_id: str | None = None
                if event.event_type == "ITEM_MISPLACED":
                    drop_id = event.drop_id or f"drop:{uuid4().hex[:10]}"
                    expires_at_ms = ts + scenario_settings.reconciliation_window_seconds * 1000
                    self._mark_pending_lots_misplaced(
                        conn=conn,
                        scenario_id=event.scenario_id,
                        sku_id=event.sku_id,
                        quantity=event.quantity,
                        cart_id=event.cart_id,
                        now_ms=ts,
                        expires_at_ms=expires_at_ms,
                        drop_id=drop_id,
                    )
                    pos = event.position or Vec3(x=-1.2, y=0.0, z=3.8)
                    zone_id = event.found_zone_id or "DECOR-01"
                    zone_label = event.found_label or "Góndola lateral"
                    conn.execute(
                        (
                            "INSERT INTO misplaced_items ("
                            "drop_id, scenario_id, sku_id, product_name, home_bay_id, "
                            "found_zone_id, found_label, pos_x, pos_y, pos_z, "
                            "quantity, status, created_at_ms, recovered_at_ms"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'MISPLACED', ?, NULL)"
                        ),
                        (
                            drop_id,
                            event.scenario_id,
                            product.sku_id,
                            product.name,
                            product.bay_id,
                            zone_id,
                            zone_label,
                            pos.x,
                            pos.y,
                            pos.z,
                            event.quantity,
                            ts,
                        ),
                    )
                    new_misplaced = MisplacedItem(
                        drop_id=drop_id,
                        scenario_id=event.scenario_id,
                        sku_id=product.sku_id,
                        product_name=product.name,
                        home_bay_id=product.bay_id,
                        found_zone_id=zone_id,
                        found_label=zone_label,
                        position=pos,
                        quantity=event.quantity,
                        status="MISPLACED",
                        created_at_ms=ts,
                    )
                elif event.event_type == "MISPLACED_RECOVERED":
                    target_drop_id = event.drop_id
                    if target_drop_id is None:
                        oldest = conn.execute(
                            (
                                "SELECT drop_id FROM misplaced_items "
                                "WHERE scenario_id = ? AND sku_id = ? AND status != 'RECOVERED' "
                                "ORDER BY created_at_ms ASC LIMIT 1"
                            ),
                            (event.scenario_id, event.sku_id),
                        ).fetchone()
                        if oldest is not None:
                            target_drop_id = str(oldest["drop_id"])
                    if target_drop_id is not None:
                        conn.execute(
                            (
                                "UPDATE misplaced_items SET status = 'RECOVERED', "
                                "recovered_at_ms = ? WHERE scenario_id = ? AND drop_id = ?"
                            ),
                            (ts, event.scenario_id, target_drop_id),
                        )
                        recovered_drop_id = target_drop_id

                generated_alert: ReconciliationAlert | None = None
                if outcome.alert_spec is not None:
                    generated_alert = ReconciliationAlert(
                        alert_id=f"alert:{uuid4().hex[:12]}",
                        scenario_id=event.scenario_id,
                        sku_id=product.sku_id,
                        product_name=product.name,
                        bay_id=product.bay_id,
                        alert_kind=outcome.alert_spec.alert_kind,
                        status="PENDING_REVIEW",
                        quantity=outcome.alert_spec.quantity,
                        confidence=outcome.alert_spec.confidence,
                        message=outcome.alert_spec.message,
                        created_at_ms=ts,
                        resolved_at_ms=None,
                        resolution_note=None,
                    )
                    self._insert_alert(conn, generated_alert)

                completed_via_replenish = (
                    event.event_type == "SHELF_REPLENISH"
                    and outcome.next_state.observed_shelf_stock >= product.shelf_capacity
                )
                assignment_next: tuple[AssignmentStatus, int | None] | None = None
                clear_assignment = False
                if event.event_type in ("RESTOCK_COMPLETED", "SHELF_REPLENISH"):
                    if outcome.next_state.observed_shelf_stock >= product.shelf_capacity:
                        conn.execute(
                            "DELETE FROM restock_assignments WHERE scenario_id = ? AND sku_id = ?",
                            (event.scenario_id, event.sku_id),
                        )
                        clear_assignment = True
                    elif (
                        event.event_type == "SHELF_REPLENISH"
                        and existing_assign is not None
                        and existing_assign[0] == "DISPATCHED"
                    ):
                            conn.execute(
                                "UPDATE restock_assignments SET status = 'RESTOCKING' "
                                "WHERE scenario_id = ? AND sku_id = ?",
                                (event.scenario_id, event.sku_id),
                            )
                            assignment_next = ("RESTOCKING", existing_assign[1])

                restock_delta = (
                    1 if (event.event_type == "RESTOCK_COMPLETED" or completed_via_replenish) else 0
                )
                blind_delta = outcome.erp_blind_stockout_delta
                next_metrics: ABMetrics | None = None
                if restock_delta > 0 or blind_delta > 0:
                    conn.execute(
                        (
                            "UPDATE ab_metrics SET "
                            "completed_restocks = completed_restocks + ?, "
                            "erp_blind_stockouts = erp_blind_stockouts + ? "
                            "WHERE scenario_id = ?"
                        ),
                        (restock_delta, blind_delta, event.scenario_id),
                    )
                    next_metrics = self._load_metrics_row(conn, event.scenario_id)

                next_seq = self._increment_seq(conn, event.scenario_id)
                response = EventIngestResponse(
                    event_id=event.event_id,
                    deduplicated=False,
                    scenario_id=event.scenario_id,
                    seq=next_seq,
                    state=outcome.next_state,
                    generated_alert=generated_alert,
                )
                conn.execute(
                    (
                        "INSERT INTO processed_events ("
                        "event_id, scenario_id, sku_id, event_type, quantity, "
                        "response_json, created_at_ms"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?)"
                    ),
                    (
                        event.event_id,
                        event.scenario_id,
                        event.sku_id,
                        event.event_type,
                        event.quantity,
                        response.model_dump_json(),
                        ts,
                    ),
                )
                return (
                    response,
                    outcome.next_state,
                    clear_assignment,
                    assignment_next,
                    generated_alert,
                    next_metrics,
                    next_seq,
                    new_misplaced,
                    recovered_drop_id,
                )

            (
                response,
                next_state,
                clear_assignment,
                assignment_next,
                generated_alert,
                next_metrics,
                next_seq,
                new_misplaced,
                recovered_drop_id,
            ) = await self._run_db(_tx)
            if next_state is None:
                return response

            self._inventory[event.scenario_id][event.sku_id] = next_state
            if clear_assignment:
                self._assignments[event.scenario_id].pop(event.sku_id, None)
            elif assignment_next is not None:
                self._assignments[event.scenario_id][event.sku_id] = assignment_next
            if new_misplaced is not None:
                self._misplaced_items[event.scenario_id].append(new_misplaced)
            if recovered_drop_id is not None:
                self._misplaced_items[event.scenario_id] = [
                    item
                    for item in self._misplaced_items[event.scenario_id]
                    if item.drop_id != recovered_drop_id
                ]
            if generated_alert is not None:
                self._alerts[event.scenario_id].insert(0, generated_alert)
            if next_metrics is not None:
                self._metrics[event.scenario_id] = next_metrics.model_copy(
                    update={"engine_latency_ms": self._metrics[event.scenario_id].engine_latency_ms}
                )
            if next_seq is not None:
                self._seqs[event.scenario_id] = next_seq
            return response

    async def reserve_checkout_item(
        self,
        scenario_id: ScenarioId,
        idempotency_key: str,
        sku_id: str,
        quantity: int,
        now_ms: int | None = None,
    ) -> tuple[bool, SkuInventoryState, int, bool]:
        self._require_scenario(scenario_id)
        product = self._require_product(sku_id)
        ts = self._resolve_now_ms(now_ms)
        event_id = f"checkout:{idempotency_key}:{sku_id}"

        async with self._locks[scenario_id]:
            cached_state = self._inventory[scenario_id][sku_id]
            cached_seq = self._seqs[scenario_id]

            def _tx(
                conn: sqlite3.Connection,
            ) -> tuple[bool, SkuInventoryState, int | None, ABMetrics | None, bool]:
                existing = conn.execute(
                    "SELECT response_json FROM processed_events WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                if existing is not None:
                    return (True, cached_state, None, None, True)

                current = self._load_sku_state(conn, scenario_id, sku_id)
                if current.available_online >= quantity:
                    reserve_event = StoreEventPayload(
                        event_id=event_id,
                        scenario_id=scenario_id,
                        sku_id=sku_id,
                        event_type="ORDER_RESERVED",
                        quantity=quantity,
                        confidence=1.0,
                        timestamp_ms=ts,
                    )
                    outcome = apply_store_event(
                        current=current,
                        event=reserve_event,
                        product=product,
                        low_confidence_threshold=self._catalog.low_confidence_threshold,
                        now_ms=ts,
                    )
                    self._upsert_inventory_state(conn, outcome.next_state)
                    next_seq = self._increment_seq(conn, scenario_id)
                    ingest_response = EventIngestResponse(
                        event_id=event_id,
                        deduplicated=False,
                        scenario_id=scenario_id,
                        seq=next_seq,
                        state=outcome.next_state,
                        generated_alert=None,
                    )
                    conn.execute(
                        (
                            "INSERT INTO processed_events ("
                            "event_id, scenario_id, sku_id, event_type, quantity, "
                            "response_json, created_at_ms"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?)"
                        ),
                        (
                            event_id,
                            scenario_id,
                            sku_id,
                            "ORDER_RESERVED",
                            quantity,
                            ingest_response.model_dump_json(),
                            ts,
                        ),
                    )
                    return (True, outcome.next_state, next_seq, None, False)

                updated_metrics: ABMetrics | None = None
                if current.erp_stock >= quantity:
                    lost_revenue = product.price_clp * quantity
                    conn.execute(
                        (
                            "UPDATE ab_metrics SET "
                            "prevented_online_oversells = prevented_online_oversells + 1, "
                            "erp_blind_stockouts = erp_blind_stockouts + 1, "
                            "erp_lost_revenue_clp = erp_lost_revenue_clp + ? "
                            "WHERE scenario_id = ?"
                        ),
                        (lost_revenue, scenario_id),
                    )
                    updated_metrics = self._load_metrics_row(conn, scenario_id)

                return (False, current, None, updated_metrics, False)

            reserved, state_result, next_seq, updated_metrics, deduplicated = await self._run_db(
                _tx
            )
            if deduplicated:
                return (True, cached_state, cached_seq, True)
            if reserved and next_seq is not None:
                self._inventory[scenario_id][sku_id] = state_result
                self._seqs[scenario_id] = next_seq
                return (True, state_result, next_seq, False)
            if updated_metrics is not None:
                self._metrics[scenario_id] = updated_metrics.model_copy(
                    update={"engine_latency_ms": self._metrics[scenario_id].engine_latency_ms}
                )
            return (False, state_result, cached_seq, False)

    async def record_substitute_accepted(
        self,
        request: AcceptSubstituteRequest,
        now_ms: int | None = None,
    ) -> AcceptSubstituteResponse:
        self._require_scenario(request.scenario_id)
        product = self._require_product(request.substitute_sku_id)
        ts = self._resolve_now_ms(now_ms)
        event_id = f"sub:{request.order_id}:{request.substitute_sku_id}"
        saved_revenue = request.discounted_price_clp * request.quantity

        async with self._locks[request.scenario_id]:
            cached_seq = self._seqs[request.scenario_id]

            def _tx(
                conn: sqlite3.Connection,
            ) -> tuple[bool, SkuInventoryState | None, ABMetrics | None, int]:
                existing = conn.execute(
                    "SELECT response_json FROM processed_events WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                if existing is not None:
                    return (True, None, None, cached_seq)

                current = self._load_sku_state(
                    conn,
                    request.scenario_id,
                    request.substitute_sku_id,
                )
                reserve_event = StoreEventPayload(
                    event_id=event_id,
                    scenario_id=request.scenario_id,
                    sku_id=request.substitute_sku_id,
                    event_type="ORDER_RESERVED",
                    quantity=request.quantity,
                    confidence=1.0,
                    timestamp_ms=ts,
                )
                outcome = apply_store_event(
                    current=current,
                    event=reserve_event,
                    product=product,
                    low_confidence_threshold=self._catalog.low_confidence_threshold,
                    now_ms=ts,
                )
                self._upsert_inventory_state(conn, outcome.next_state)
                conn.execute(
                    (
                        "UPDATE ab_metrics SET "
                        "goodstock_rescued_sales = goodstock_rescued_sales + 1, "
                        "goodstock_rescued_revenue_clp = goodstock_rescued_revenue_clp + ? "
                        "WHERE scenario_id = ?"
                    ),
                    (saved_revenue, request.scenario_id),
                )
                updated_metrics = self._load_metrics_row(conn, request.scenario_id)
                next_seq = self._increment_seq(conn, request.scenario_id)

                ingest_response = EventIngestResponse(
                    event_id=event_id,
                    deduplicated=False,
                    scenario_id=request.scenario_id,
                    seq=next_seq,
                    state=outcome.next_state,
                    generated_alert=None,
                )
                conn.execute(
                    (
                        "INSERT INTO processed_events ("
                        "event_id, scenario_id, sku_id, event_type, quantity, "
                        "response_json, created_at_ms"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?)"
                    ),
                    (
                        event_id,
                        request.scenario_id,
                        request.substitute_sku_id,
                        "ORDER_RESERVED",
                        request.quantity,
                        ingest_response.model_dump_json(),
                        ts,
                    ),
                )
                return (False, outcome.next_state, updated_metrics, next_seq)

            deduplicated, next_state, updated_metrics, next_seq = await self._run_db(_tx)
            if not deduplicated and next_state is not None and updated_metrics is not None:
                self._inventory[request.scenario_id][request.substitute_sku_id] = next_state
                self._metrics[request.scenario_id] = updated_metrics.model_copy(
                    update={
                        "engine_latency_ms": self._metrics[request.scenario_id].engine_latency_ms
                    }
                )
                self._seqs[request.scenario_id] = next_seq

            return AcceptSubstituteResponse(
                order_id=request.order_id,
                scenario_id=request.scenario_id,
                substitute_sku_id=request.substitute_sku_id,
                reserved_qty=request.quantity,
                saved_revenue_clp=saved_revenue,
                seq=next_seq,
            )

    async def review_alert(
        self,
        alert_id: str,
        request: AlertReviewRequest,
        now_ms: int | None = None,
    ) -> tuple[ReconciliationAlert, SkuInventoryState, int]:
        self._require_scenario(request.scenario_id)
        ts = self._resolve_now_ms(now_ms)

        async with self._locks[request.scenario_id]:
            def _tx(
                conn: sqlite3.Connection,
            ) -> tuple[ReconciliationAlert, SkuInventoryState, int]:
                row = conn.execute(
                    "SELECT * FROM alerts WHERE alert_id = ? AND scenario_id = ?",
                    (alert_id, request.scenario_id),
                ).fetchone()
                if row is None:
                    raise AlertNotFoundError(alert_id)

                alert = self._row_to_alert(row)
                product = self._require_product(alert.sku_id)
                current = self._load_sku_state(conn, request.scenario_id, alert.sku_id)
                next_state, resolved_alert = apply_human_alert_resolution(
                    current=current,
                    alert=alert,
                    action=request.action,
                    note=request.note,
                    product=product,
                    now_ms=ts,
                )

                self._upsert_inventory_state(conn, next_state)
                pending_reduced = current.pending_removals - next_state.pending_removals
                if pending_reduced > 0:
                    self._consume_pending_lots_fifo(
                        conn,
                        request.scenario_id,
                        alert.sku_id,
                        pending_reduced,
                    )

                conn.execute(
                    (
                        "UPDATE alerts SET status = ?, resolved_at_ms = ?, resolution_note = ? "
                        "WHERE alert_id = ? AND scenario_id = ?"
                    ),
                    (
                        resolved_alert.status,
                        resolved_alert.resolved_at_ms,
                        resolved_alert.resolution_note,
                        alert_id,
                        request.scenario_id,
                    ),
                )
                next_seq = self._increment_seq(conn, request.scenario_id)
                return (resolved_alert, next_state, next_seq)

            resolved_alert, next_state, next_seq = await self._run_db(_tx)
            self._inventory[request.scenario_id][resolved_alert.sku_id] = next_state
            self._alerts[request.scenario_id] = [
                resolved_alert if existing.alert_id == alert_id else existing
                for existing in self._alerts[request.scenario_id]
            ]
            self._seqs[request.scenario_id] = next_seq
            return (resolved_alert, next_state, next_seq)

    async def sweep_expired_removals(
        self,
        scenario_id: ScenarioId,
        now_ms: int | None = None,
    ) -> list[ReconciliationAlert]:
        self._require_scenario(scenario_id)
        ts = self._resolve_now_ms(now_ms)

        async with self._locks[scenario_id]:
            def _tx(conn: sqlite3.Connection) -> tuple[list[ReconciliationAlert], int | None]:
                rows = conn.execute(
                    (
                        "SELECT lot_id, sku_id, remaining_qty, confidence "
                        "FROM pending_removal_lots "
                        "WHERE scenario_id = ? AND expires_at_ms <= ? "
                        "AND remaining_qty > 0 AND alerted = 0 "
                        "ORDER BY created_at_ms ASC, lot_id ASC"
                    ),
                    (scenario_id, ts),
                ).fetchall()
                if not rows:
                    return ([], None)

                created_alerts: list[ReconciliationAlert] = []
                for row in rows:
                    lot_id = str(row["lot_id"])
                    sku_id = str(row["sku_id"])
                    product = self._require_product(sku_id)
                    conn.execute(
                        "UPDATE pending_removal_lots SET alerted = 1 WHERE lot_id = ?",
                        (lot_id,),
                    )
                    alert = build_expired_window_alert(
                        scenario_id=scenario_id,
                        product=product,
                        alert_id=f"alert:{uuid4().hex[:12]}",
                        quantity=int(row["remaining_qty"]),
                        confidence=float(row["confidence"]),
                        now_ms=ts,
                    )
                    self._insert_alert(conn, alert)
                    created_alerts.append(alert)

                next_seq = self._increment_seq(conn, scenario_id)
                return (created_alerts, next_seq)

            created_alerts, next_seq = await self._run_db(_tx)
            if not created_alerts:
                return []

            for alert in created_alerts:
                self._alerts[scenario_id].insert(0, alert)
            if next_seq is not None:
                self._seqs[scenario_id] = next_seq
            return created_alerts

    async def update_engine_projections(
        self,
        scenario_id: ScenarioId,
        estimated_carts: dict[str, float],
        stockout_probs: dict[str, float],
        engine_latency_ms: float,
    ) -> None:
        self._require_scenario(scenario_id)
        async with self._locks[scenario_id]:
            inv_map = self._inventory[scenario_id]
            for sku_id, state in list(inv_map.items()):
                next_cart = (
                    max(0.0, float(estimated_carts[sku_id]))
                    if sku_id in estimated_carts
                    else state.estimated_cart_stock
                )
                next_prob = (
                    min(1.0, max(0.0, float(stockout_probs[sku_id])))
                    if sku_id in stockout_probs
                    else state.stockout_probability
                )
                if (
                    next_cart != state.estimated_cart_stock
                    or next_prob != state.stockout_probability
                ):
                    inv_map[sku_id] = state.model_copy(
                        update={
                            "estimated_cart_stock": next_cart,
                            "stockout_probability": next_prob,
                        }
                    )
            self._metrics[scenario_id] = self._metrics[scenario_id].model_copy(
                update={"engine_latency_ms": max(0.0, float(engine_latency_ms))}
            )

    async def reset_scenario(
        self,
        scenario_id: ScenarioId,
        now_ms: int | None = None,
    ) -> ScenarioResetResponse:
        self._require_scenario(scenario_id)
        ts = self._resolve_now_ms(now_ms)

        async with self._locks[scenario_id]:
            def _tx(conn: sqlite3.Connection) -> tuple[dict[str, SkuInventoryState], int]:
                conn.execute(
                    "DELETE FROM inventory_state WHERE scenario_id = ?",
                    (scenario_id,),
                )
                conn.execute(
                    "DELETE FROM processed_events WHERE scenario_id = ?",
                    (scenario_id,),
                )
                conn.execute(
                    "DELETE FROM pending_removal_lots WHERE scenario_id = ?",
                    (scenario_id,),
                )
                conn.execute(
                    "DELETE FROM alerts WHERE scenario_id = ?",
                    (scenario_id,),
                )
                conn.execute(
                    "DELETE FROM ab_metrics WHERE scenario_id = ?",
                    (scenario_id,),
                )
                conn.execute(
                    "DELETE FROM restock_assignments WHERE scenario_id = ?",
                    (scenario_id,),
                )
                conn.execute(
                    "DELETE FROM misplaced_items WHERE scenario_id = ?",
                    (scenario_id,),
                )
                conn.execute(
                    "DELETE FROM metrics_history WHERE scenario_id = ?",
                    (scenario_id,),
                )
                conn.execute(
                    "INSERT INTO ab_metrics (scenario_id) VALUES (?)",
                    (scenario_id,),
                )

                seeded_states: dict[str, SkuInventoryState] = {}
                for product in self._products:
                    initial_state = build_initial_inventory_state(scenario_id, product, ts)
                    self._upsert_inventory_state(conn, initial_state)
                    seeded_states[product.sku_id] = initial_state

                next_seq = self._increment_seq(conn, scenario_id)
                return (seeded_states, next_seq)

            seeded_states, next_seq = await self._run_db(_tx)
            self._inventory[scenario_id] = seeded_states
            self._alerts[scenario_id] = []
            self._metrics[scenario_id] = self._default_metrics(scenario_id)
            self._metrics_history[scenario_id] = []
            self._assignments[scenario_id] = {}
            self._misplaced_items[scenario_id] = []
            self._seqs[scenario_id] = next_seq
            return ScenarioResetResponse(
                scenario_id=scenario_id,
                seq=next_seq,
                sku_count=len(seeded_states),
            )

    async def dispatch_restock(
        self,
        scenario_id: ScenarioId,
        sku_id: str,
        now_ms: int | None = None,
    ) -> RestockDispatchResponse:
        self._require_scenario(scenario_id)
        self._require_product(sku_id)
        ts = self._resolve_now_ms(now_ms)

        async with self._locks[scenario_id]:
            existing = self._assignments[scenario_id].get(sku_id)
            if existing is not None and existing[0] != "IDLE":
                return RestockDispatchResponse(
                    scenario_id=scenario_id,
                    sku_id=sku_id,
                    assignment_status=existing[0],
                    seq=self._seqs[scenario_id],
                )

            def _tx(conn: sqlite3.Connection) -> int:
                conn.execute(
                    (
                        "INSERT INTO restock_assignments "
                        "(scenario_id, sku_id, status, dispatched_at_ms) "
                        "VALUES (?, ?, 'DISPATCHED', ?) "
                        "ON CONFLICT(scenario_id, sku_id) DO UPDATE SET "
                        "status = 'DISPATCHED', dispatched_at_ms = excluded.dispatched_at_ms"
                    ),
                    (scenario_id, sku_id, ts),
                )
                return self._increment_seq(conn, scenario_id)

            next_seq = await self._run_db(_tx)
            self._assignments[scenario_id][sku_id] = ("DISPATCHED", ts)
            self._seqs[scenario_id] = next_seq
            return RestockDispatchResponse(
                scenario_id=scenario_id,
                sku_id=sku_id,
                assignment_status="DISPATCHED",
                seq=next_seq,
            )

    async def set_assignment_status(
        self,
        scenario_id: ScenarioId,
        sku_id: str,
        status: AssignmentStatus,
    ) -> int:
        self._require_scenario(scenario_id)
        async with self._locks[scenario_id]:
            existing = self._assignments[scenario_id].get(sku_id)
            if existing is None and status != "IDLE":
                return self._seqs[scenario_id]

            def _tx(conn: sqlite3.Connection) -> int:
                if status == "IDLE":
                    conn.execute(
                        "DELETE FROM restock_assignments WHERE scenario_id = ? AND sku_id = ?",
                        (scenario_id, sku_id),
                    )
                else:
                    conn.execute(
                        (
                            "UPDATE restock_assignments SET status = ? "
                            "WHERE scenario_id = ? AND sku_id = ?"
                        ),
                        (status, scenario_id, sku_id),
                    )
                return self._increment_seq(conn, scenario_id)

            next_seq = await self._run_db(_tx)
            if status == "IDLE":
                self._assignments[scenario_id].pop(sku_id, None)
            elif existing is not None:
                self._assignments[scenario_id][sku_id] = (status, existing[1])
            self._seqs[scenario_id] = next_seq
            return next_seq

    async def cancel_restock_dispatch(
        self,
        scenario_id: ScenarioId,
        sku_id: str,
    ) -> RestockDispatchResponse:
        self._require_scenario(scenario_id)
        self._require_product(sku_id)
        next_seq = await self.set_assignment_status(scenario_id, sku_id, "IDLE")
        return RestockDispatchResponse(
            scenario_id=scenario_id,
            sku_id=sku_id,
            assignment_status="IDLE",
            seq=next_seq,
        )

    def get_settings(self, scenario_id: ScenarioId) -> StoreSettings:
        self._require_scenario(scenario_id)
        return self._settings[scenario_id]

    async def update_settings(
        self,
        request: UpdateStoreSettingsRequest,
        now_ms: int | None = None,
    ) -> StoreSettings:
        self._require_scenario(request.scenario_id)
        ts = self._resolve_now_ms(now_ms)
        next_settings = StoreSettings(
            scenario_id=request.scenario_id,
            reconciliation_window_seconds=request.reconciliation_window_seconds,
            low_confidence_threshold=request.low_confidence_threshold,
            shopper_sim_enabled=request.shopper_sim_enabled,
            updated_at_ms=ts,
        )
        async with self._locks[request.scenario_id]:
            def _tx(conn: sqlite3.Connection) -> None:
                conn.execute(
                    (
                        "INSERT INTO store_settings ("
                        "scenario_id, reconciliation_window_seconds, "
                        "low_confidence_threshold, shopper_sim_enabled, updated_at_ms"
                        ") VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(scenario_id) DO UPDATE SET "
                        "reconciliation_window_seconds = excluded.reconciliation_window_seconds, "
                        "low_confidence_threshold = excluded.low_confidence_threshold, "
                        "shopper_sim_enabled = excluded.shopper_sim_enabled, "
                        "updated_at_ms = excluded.updated_at_ms"
                    ),
                    (
                        next_settings.scenario_id,
                        next_settings.reconciliation_window_seconds,
                        next_settings.low_confidence_threshold,
                        1 if next_settings.shopper_sim_enabled else 0,
                        next_settings.updated_at_ms,
                    ),
                )

            await self._run_db(_tx)
            self._settings[request.scenario_id] = next_settings
            return next_settings

    def get_metrics_history(self, scenario_id: ScenarioId) -> list[MetricsHistoryPoint]:
        self._require_scenario(scenario_id)
        return list(self._metrics_history[scenario_id])

    async def record_metrics_snapshot(
        self,
        scenario_id: ScenarioId,
        total_cbar_clp: int,
        now_ms: int | None = None,
    ) -> None:
        self._require_scenario(scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with self._locks[scenario_id]:
            current_seq = self._seqs[scenario_id]
            history = self._metrics_history[scenario_id]
            if history and history[-1].seq == current_seq:
                return
            metrics = self._metrics[scenario_id]
            point = MetricsHistoryPoint(
                scenario_id=scenario_id,
                seq=current_seq,
                ts_ms=ts,
                erp_blind_stockouts=metrics.erp_blind_stockouts,
                erp_lost_revenue_clp=metrics.erp_lost_revenue_clp,
                goodstock_rescued_revenue_clp=metrics.goodstock_rescued_revenue_clp,
                completed_restocks=metrics.completed_restocks,
                total_cbar_clp=max(0, total_cbar_clp),
            )

            def _tx(conn: sqlite3.Connection) -> None:
                conn.execute(
                    (
                        "INSERT INTO metrics_history ("
                        "scenario_id, seq, ts_ms, erp_blind_stockouts, "
                        "erp_lost_revenue_clp, goodstock_rescued_revenue_clp, "
                        "completed_restocks, total_cbar_clp"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                    ),
                    (
                        point.scenario_id,
                        point.seq,
                        point.ts_ms,
                        point.erp_blind_stockouts,
                        point.erp_lost_revenue_clp,
                        point.goodstock_rescued_revenue_clp,
                        point.completed_restocks,
                        point.total_cbar_clp,
                    ),
                )
                conn.execute(
                    (
                        "DELETE FROM metrics_history WHERE scenario_id = ? AND id NOT IN ("
                        "SELECT id FROM metrics_history WHERE scenario_id = ? "
                        "ORDER BY id DESC LIMIT 60)"
                    ),
                    (scenario_id, scenario_id),
                )

            await self._run_db(_tx)
            next_history = [*history, point][-60:]
            self._metrics_history[scenario_id] = next_history

    def get_session(self) -> OperatorSession:
        return self._session

    async def update_session(
        self,
        request: UpdateSessionRequest,
        now_ms: int | None = None,
    ) -> OperatorSession:
        ts = self._resolve_now_ms(now_ms)
        next_session = OperatorSession(
            session_id="default",
            operator_name=request.operator_name.strip() or "Operador Turno",
            role=request.role,
            store_name=request.store_name.strip() or self._catalog.store_name,
            active=request.active,
            updated_at_ms=ts,
        )
        async with self._session_lock:
            def _tx(conn: sqlite3.Connection) -> None:
                conn.execute(
                    (
                        "INSERT INTO operator_sessions ("
                        "session_id, operator_name, role, store_name, active, updated_at_ms"
                        ") VALUES (?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(session_id) DO UPDATE SET "
                        "operator_name = excluded.operator_name, "
                        "role = excluded.role, "
                        "store_name = excluded.store_name, "
                        "active = excluded.active, "
                        "updated_at_ms = excluded.updated_at_ms"
                    ),
                    (
                        next_session.session_id,
                        next_session.operator_name,
                        next_session.role,
                        next_session.store_name,
                        1 if next_session.active else 0,
                        next_session.updated_at_ms,
                    ),
                )

            await self._run_db(_tx)
            self._session = next_session
            return next_session
