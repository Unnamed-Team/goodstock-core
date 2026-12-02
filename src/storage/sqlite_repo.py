import asyncio
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from src.domain.exceptions import AlertNotFoundError, ScenarioNotFoundError, SkuNotFoundError
from src.domain.schemas import (
    AcceptSubstituteResponse,
    EventIngestResponse,
    ScenarioResetResponse,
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
    CatalogContract,
    ProductSpec,
    ReconciliationAlert,
    ScenarioId,
    SkuInventoryState,
    StoreEventPayload,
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

    def _require_scenario(self, scenario_id: ScenarioId) -> None:
        if scenario_id not in self._locks:
            raise ScenarioNotFoundError(scenario_id)

    def _require_product(self, sku_id: str) -> ProductSpec:
        product = self._products_by_sku.get(sku_id)
        if product is None:
            raise SkuNotFoundError(sku_id)
        return product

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
    def _upsert_inventory_state(conn: sqlite3.Connection, state: SkuInventoryState) -> None:
        conn.execute(
            (
                "INSERT INTO inventory_state ("
                "scenario_id, sku_id, erp_stock, accounting_stock, observed_shelf_stock, "
                "pending_removals, active_reservations, available_online, "
                "estimated_cart_stock, stockout_probability, updated_at_ms"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(scenario_id, sku_id) DO UPDATE SET "
                "erp_stock = excluded.erp_stock, "
                "accounting_stock = excluded.accounting_stock, "
                "observed_shelf_stock = excluded.observed_shelf_stock, "
                "pending_removals = excluded.pending_removals, "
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
    ) -> None:
        if quantity <= 0:
            return
        rows = conn.execute(
            (
                "SELECT lot_id, remaining_qty FROM pending_removal_lots "
                "WHERE scenario_id = ? AND sku_id = ? AND remaining_qty > 0 "
                "ORDER BY created_at_ms ASC, lot_id ASC"
            ),
            (scenario_id, sku_id),
        ).fetchall()
        to_consume = quantity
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

    async def initialize(self) -> None:
        if self._db_target != ":memory:" and not self._db_target.startswith("file:"):
            Path(self._db_target).parent.mkdir(parents=True, exist_ok=True)

        conn = sqlite3.connect(
            self._db_target,
            isolation_level=None,
            check_same_thread=False,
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
                "active_reservations INTEGER NOT NULL CHECK (active_reservations >= 0), "
                "available_online INTEGER NOT NULL CHECK (available_online >= 0), "
                "estimated_cart_stock REAL NOT NULL DEFAULT 0.0, "
                "stockout_probability REAL NOT NULL DEFAULT 0.0, "
                "updated_at_ms INTEGER NOT NULL, "
                "PRIMARY KEY (scenario_id, sku_id)"
                ")"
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
                "alerted INTEGER NOT NULL DEFAULT 0"
                ")"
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
                "CREATE INDEX IF NOT EXISTS idx_pending_lots_fifo "
                "ON pending_removal_lots (scenario_id, sku_id, created_at_ms)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_alerts_scenario_created "
                "ON alerts (scenario_id, created_at_ms DESC)"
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
                for product in self._products:
                    initial_state = build_initial_inventory_state(scenario_id, product, now_ms)
                    conn.execute(
                        (
                            "INSERT OR IGNORE INTO inventory_state ("
                            "scenario_id, sku_id, erp_stock, accounting_stock, "
                            "observed_shelf_stock, pending_removals, active_reservations, "
                            "available_online, estimated_cart_stock, stockout_probability, "
                            "updated_at_ms"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                        ),
                        (
                            initial_state.scenario_id,
                            initial_state.sku_id,
                            initial_state.erp_stock,
                            initial_state.accounting_stock,
                            initial_state.observed_shelf_stock,
                            initial_state.pending_removals,
                            initial_state.active_reservations,
                            initial_state.available_online,
                            initial_state.estimated_cart_stock,
                            initial_state.stockout_probability,
                            initial_state.updated_at_ms,
                        ),
                    )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        self._load_all_into_ram(conn)

    async def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def get_products(self) -> list[ProductSpec]:
        return list(self._products)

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

    async def apply_event(
        self,
        event: StoreEventPayload,
        now_ms: int | None = None,
    ) -> EventIngestResponse:
        self._require_scenario(event.scenario_id)
        conn = self._require_conn()
        ts = (
            now_ms
            if now_ms is not None
            else (event.timestamp_ms if event.timestamp_ms is not None else int(time.time() * 1000))
        )

        async with self._locks[event.scenario_id]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT response_json FROM processed_events WHERE event_id = ?",
                    (event.event_id,),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    stored = EventIngestResponse.model_validate_json(str(existing["response_json"]))
                    return stored.model_copy(update={"deduplicated": True})

                product = self._require_product(event.sku_id)
                current = self._load_sku_state(conn, event.scenario_id, event.sku_id)
                outcome = apply_store_event(
                    current=current,
                    event=event,
                    product=product,
                    low_confidence_threshold=self._catalog.low_confidence_threshold,
                    now_ms=ts,
                )

                self._upsert_inventory_state(conn, outcome.next_state)

                if outcome.matched_pending_removals > 0:
                    self._consume_pending_lots_fifo(
                        conn,
                        event.scenario_id,
                        event.sku_id,
                        outcome.matched_pending_removals,
                    )

                if outcome.new_pending_removal_qty > 0:
                    expires_at_ms = ts + self._catalog.reconciliation_window_seconds * 1000
                    conn.execute(
                        (
                            "INSERT INTO pending_removal_lots ("
                            "lot_id, scenario_id, sku_id, remaining_qty, confidence, "
                            "created_at_ms, expires_at_ms, alerted"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, 0)"
                        ),
                        (
                            f"lot:{event.event_id}",
                            event.scenario_id,
                            event.sku_id,
                            outcome.new_pending_removal_qty,
                            event.confidence,
                            ts,
                            expires_at_ms,
                        ),
                    )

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

                restock_delta = 1 if event.event_type == "RESTOCK_COMPLETED" else 0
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
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            self._inventory[event.scenario_id][event.sku_id] = outcome.next_state
            if generated_alert is not None:
                self._alerts[event.scenario_id].insert(0, generated_alert)
            if next_metrics is not None:
                self._metrics[event.scenario_id] = next_metrics.model_copy(
                    update={"engine_latency_ms": self._metrics[event.scenario_id].engine_latency_ms}
                )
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
        conn = self._require_conn()
        ts = self._resolve_now_ms(now_ms)
        event_id = f"checkout:{idempotency_key}:{sku_id}"

        async with self._locks[scenario_id]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT response_json FROM processed_events WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    return (
                        True,
                        self._inventory[scenario_id][sku_id],
                        self._seqs[scenario_id],
                        True,
                    )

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
                    conn.execute("COMMIT")

                    self._inventory[scenario_id][sku_id] = outcome.next_state
                    self._seqs[scenario_id] = next_seq
                    return (True, outcome.next_state, next_seq, False)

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

                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            if updated_metrics is not None:
                self._metrics[scenario_id] = updated_metrics.model_copy(
                    update={"engine_latency_ms": self._metrics[scenario_id].engine_latency_ms}
                )
            return (False, current, self._seqs[scenario_id], False)

    async def record_substitute_accepted(
        self,
        request: AcceptSubstituteRequest,
        now_ms: int | None = None,
    ) -> AcceptSubstituteResponse:
        self._require_scenario(request.scenario_id)
        product = self._require_product(request.substitute_sku_id)
        conn = self._require_conn()
        ts = self._resolve_now_ms(now_ms)
        event_id = f"sub:{request.order_id}:{request.substitute_sku_id}"
        saved_revenue = request.discounted_price_clp * request.quantity

        async with self._locks[request.scenario_id]:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT response_json FROM processed_events WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    return AcceptSubstituteResponse(
                        order_id=request.order_id,
                        scenario_id=request.scenario_id,
                        substitute_sku_id=request.substitute_sku_id,
                        reserved_qty=request.quantity,
                        saved_revenue_clp=saved_revenue,
                        seq=self._seqs[request.scenario_id],
                    )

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
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            self._inventory[request.scenario_id][request.substitute_sku_id] = outcome.next_state
            self._metrics[request.scenario_id] = updated_metrics.model_copy(
                update={"engine_latency_ms": self._metrics[request.scenario_id].engine_latency_ms}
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
        conn = self._require_conn()
        ts = self._resolve_now_ms(now_ms)

        async with self._locks[request.scenario_id]:
            conn.execute("BEGIN IMMEDIATE")
            try:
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
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            self._inventory[request.scenario_id][alert.sku_id] = next_state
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
        conn = self._require_conn()
        ts = self._resolve_now_ms(now_ms)

        async with self._locks[scenario_id]:
            conn.execute("BEGIN IMMEDIATE")
            try:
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
                    conn.execute("COMMIT")
                    return []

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
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            for alert in created_alerts:
                self._alerts[scenario_id].insert(0, alert)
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
        conn = self._require_conn()
        ts = self._resolve_now_ms(now_ms)

        async with self._locks[scenario_id]:
            conn.execute("BEGIN IMMEDIATE")
            try:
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
                    "INSERT INTO ab_metrics (scenario_id) VALUES (?)",
                    (scenario_id,),
                )

                seeded_states: dict[str, SkuInventoryState] = {}
                for product in self._products:
                    initial_state = build_initial_inventory_state(scenario_id, product, ts)
                    self._upsert_inventory_state(conn, initial_state)
                    seeded_states[product.sku_id] = initial_state

                next_seq = self._increment_seq(conn, scenario_id)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            self._inventory[scenario_id] = seeded_states
            self._alerts[scenario_id] = []
            self._metrics[scenario_id] = self._default_metrics(scenario_id)
            self._seqs[scenario_id] = next_seq
            return ScenarioResetResponse(
                scenario_id=scenario_id,
                seq=next_seq,
                sku_count=len(seeded_states),
            )
