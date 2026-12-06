import asyncio
import time
from pathlib import Path
from uuid import uuid4

from src.domain.exceptions import ScenarioNotFoundError
from src.domain.schemas import (
    AcceptSubstituteResponse,
    EventIngestResponse,
    MetricsHistoryPoint,
    OperatorSession,
    ScenarioResetResponse,
    StoreSettings,
    UpdateSessionRequest,
    UpdateStoreSettingsRequest,
)
from src.domain.state_machine import apply_human_alert_resolution, apply_store_event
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
from src.storage.database import DatabaseManager
from src.storage.repositories.alerts_repo import AlertsRepository
from src.storage.repositories.catalog_repo import CatalogRepository
from src.storage.repositories.inventory_repo import InventoryStateRepository
from src.storage.repositories.metrics_repo import MetricsRepository
from src.storage.repositories.settings_repo import SettingsRepository

SCENARIO_IDS: tuple[ScenarioId, ...] = ("sim_lider", "live_camera")


class InventoryRepository:
    def __init__(self, db_path: Path | str, catalog: CatalogContract) -> None:
        self._db: DatabaseManager = DatabaseManager(db_path)
        self._catalog: CatalogContract = catalog
        catalog_order = tuple(product.sku_id for product in catalog.products)
        self._catalog_repo: CatalogRepository = CatalogRepository(catalog)
        self._inventory_repo: InventoryStateRepository = InventoryStateRepository(catalog_order)
        self._alerts_repo: AlertsRepository = AlertsRepository()
        self._metrics_repo: MetricsRepository = MetricsRepository()
        self._settings_repo: SettingsRepository = SettingsRepository(catalog)
        self._locks: dict[ScenarioId, asyncio.Lock] = {
            "sim_lider": asyncio.Lock(),
            "live_camera": asyncio.Lock(),
        }
        self._write_lock: asyncio.Lock = asyncio.Lock()

    @staticmethod
    def _resolve_now_ms(now_ms: int | None) -> int:
        return now_ms if now_ms is not None else int(time.time() * 1000)

    def _require_scenario(self, scenario_id: ScenarioId) -> None:
        if scenario_id not in self._locks:
            raise ScenarioNotFoundError(scenario_id)

    async def initialize(self) -> None:
        await self._db.initialize()
        now_ms = int(time.time() * 1000)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            await self._catalog_repo.seed_products(session, now_ms)
            products = await self._catalog_repo.list_products(session)
            await self._settings_repo.seed_session(session, now_ms)
            for scenario_id in SCENARIO_IDS:
                await self._metrics_repo.seed_scenario(session, scenario_id)
                await self._settings_repo.seed_settings(session, scenario_id, now_ms)
                await self._inventory_repo.seed_scenario(session, scenario_id, products, now_ms)

    async def close(self) -> None:
        await self._db.close()

    async def list_products(self) -> list[ProductSpec]:
        async with self._db.new_session() as session:
            return await self._catalog_repo.list_products(session)

    async def update_product_image(
        self,
        sku_id: str,
        image_url: str,
        now_ms: int | None = None,
    ) -> ProductSpec:
        ts = self._resolve_now_ms(now_ms)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            return await self._catalog_repo.update_image(session, sku_id, image_url, ts)

    async def get_inventory(self, scenario_id: ScenarioId) -> list[SkuInventoryState]:
        self._require_scenario(scenario_id)
        async with self._db.new_session() as session:
            return await self._inventory_repo.get_inventory(session, scenario_id)

    async def get_inventory_map(self, scenario_id: ScenarioId) -> dict[str, SkuInventoryState]:
        self._require_scenario(scenario_id)
        async with self._db.new_session() as session:
            return await self._inventory_repo.get_inventory_map(session, scenario_id)

    async def get_alerts(self, scenario_id: ScenarioId) -> list[ReconciliationAlert]:
        self._require_scenario(scenario_id)
        async with self._db.new_session() as session:
            return await self._alerts_repo.list_alerts(session, scenario_id)

    async def get_metrics(self, scenario_id: ScenarioId) -> ABMetrics:
        self._require_scenario(scenario_id)
        async with self._db.new_session() as session:
            return await self._metrics_repo.load_metrics(session, scenario_id)

    async def get_seq(self, scenario_id: ScenarioId) -> int:
        self._require_scenario(scenario_id)
        async with self._db.new_session() as session:
            return await self._inventory_repo.get_seq(session, scenario_id)

    async def get_assignments(
        self,
        scenario_id: ScenarioId,
    ) -> dict[str, tuple[AssignmentStatus, int | None]]:
        self._require_scenario(scenario_id)
        async with self._db.new_session() as session:
            return await self._inventory_repo.get_assignments(session, scenario_id)

    async def get_misplaced_items(self, scenario_id: ScenarioId) -> list[MisplacedItem]:
        self._require_scenario(scenario_id)
        async with self._db.new_session() as session:
            return await self._inventory_repo.get_misplaced_items(session, scenario_id)

    async def get_snapshot_bundle(
        self,
        scenario_id: ScenarioId,
    ) -> tuple[
        int,
        list[SkuInventoryState],
        list[ReconciliationAlert],
        list[MisplacedItem],
        ABMetrics,
    ]:
        self._require_scenario(scenario_id)
        async with self._db.new_session() as session:
            seq = await self._inventory_repo.get_seq(session, scenario_id)
            inventory = await self._inventory_repo.get_inventory(session, scenario_id)
            alerts = await self._alerts_repo.list_alerts(session, scenario_id)
            misplaced = await self._inventory_repo.get_misplaced_items(session, scenario_id)
            metrics = await self._metrics_repo.load_metrics(session, scenario_id)
            return (seq, inventory, alerts, misplaced, metrics)

    async def mark_misplaced_dispatched(
        self,
        scenario_id: ScenarioId,
        drop_id: str,
    ) -> MisplacedItem | None:
        self._require_scenario(scenario_id)
        async with (
            self._locks[scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            return await self._inventory_repo.mark_misplaced_dispatched(
                session, scenario_id, drop_id
            )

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
        async with (
            self._locks[event.scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            existing = await self._inventory_repo.get_processed_event(session, event.event_id)
            if existing is not None:
                return existing.model_copy(update={"deduplicated": True})

            product = await self._catalog_repo.require_product(session, event.sku_id)
            current = await self._inventory_repo.load_sku_state(
                session, event.scenario_id, event.sku_id
            )
            scenario_settings = await self._settings_repo.get_settings(session, event.scenario_id)
            outcome = apply_store_event(
                current=current,
                event=event,
                product=product,
                low_confidence_threshold=scenario_settings.low_confidence_threshold,
                now_ms=ts,
            )
            await self._inventory_repo.upsert_inventory_state(session, outcome.next_state)

            if outcome.matched_pending_removals > 0:
                consume_state = (
                    "MISPLACED" if event.event_type == "MISPLACED_RECOVERED" else "IN_CART"
                )
                await self._inventory_repo.consume_pending_lots_fifo(
                    session,
                    event.scenario_id,
                    event.sku_id,
                    outcome.matched_pending_removals,
                    cart_id=event.cart_id,
                    lot_state=consume_state,
                )

            if outcome.new_pending_removal_qty > 0:
                expires_at_ms = ts + scenario_settings.reconciliation_window_seconds * 1000
                await self._inventory_repo.insert_pending_lot(
                    session=session,
                    lot_id=f"lot:{event.event_id}",
                    scenario_id=event.scenario_id,
                    sku_id=event.sku_id,
                    remaining_qty=outcome.new_pending_removal_qty,
                    confidence=event.confidence,
                    created_at_ms=ts,
                    expires_at_ms=expires_at_ms,
                    cart_id=event.cart_id,
                    lot_state="IN_CART",
                )

            if event.event_type == "ITEM_MISPLACED":
                drop_id = event.drop_id or f"drop:{uuid4().hex[:10]}"
                expires_at_ms = ts + scenario_settings.reconciliation_window_seconds * 1000
                await self._inventory_repo.mark_pending_lots_misplaced(
                    session=session,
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
                await self._inventory_repo.record_misplaced_drop(
                    session=session,
                    drop_id=drop_id,
                    scenario_id=event.scenario_id,
                    product=product,
                    zone_id=zone_id,
                    zone_label=zone_label,
                    position=pos,
                    quantity=event.quantity,
                    now_ms=ts,
                )
            elif event.event_type == "MISPLACED_RECOVERED":
                await self._inventory_repo.recover_misplaced_drop(
                    session=session,
                    scenario_id=event.scenario_id,
                    sku_id=event.sku_id,
                    drop_id=event.drop_id,
                    now_ms=ts,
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
                await self._alerts_repo.insert_alert(session, generated_alert)

            completed_via_replenish = (
                event.event_type == "SHELF_REPLENISH"
                and outcome.next_state.observed_shelf_stock >= product.shelf_capacity
            )
            if event.event_type in ("RESTOCK_COMPLETED", "SHELF_REPLENISH"):
                existing_assign = await self._inventory_repo.get_assignment(
                    session, event.scenario_id, event.sku_id
                )
                if outcome.next_state.observed_shelf_stock >= product.shelf_capacity:
                    await self._inventory_repo.delete_assignment(
                        session, event.scenario_id, event.sku_id
                    )
                elif (
                    event.event_type == "SHELF_REPLENISH"
                    and existing_assign is not None
                    and existing_assign[0] == "DISPATCHED"
                ):
                    await self._inventory_repo.update_assignment_status(
                        session, event.scenario_id, event.sku_id, "RESTOCKING"
                    )

            restock_delta = (
                1 if (event.event_type == "RESTOCK_COMPLETED" or completed_via_replenish) else 0
            )
            blind_delta = outcome.erp_blind_stockout_delta
            if restock_delta > 0 or blind_delta > 0:
                await self._metrics_repo.increment(
                    session,
                    event.scenario_id,
                    completed_restocks=restock_delta,
                    erp_blind_stockouts=blind_delta,
                )

            next_seq = await self._inventory_repo.increment_seq(session, event.scenario_id)
            response = EventIngestResponse(
                event_id=event.event_id,
                deduplicated=False,
                scenario_id=event.scenario_id,
                seq=next_seq,
                state=outcome.next_state,
                generated_alert=generated_alert,
            )
            await self._inventory_repo.record_processed_event(
                session=session,
                event_id=event.event_id,
                scenario_id=event.scenario_id,
                sku_id=event.sku_id,
                event_type=event.event_type,
                quantity=event.quantity,
                response=response,
                now_ms=ts,
            )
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
        ts = self._resolve_now_ms(now_ms)
        event_id = f"checkout:{idempotency_key}:{sku_id}"

        async with (
            self._locks[scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            product = await self._catalog_repo.require_product(session, sku_id)
            existing = await self._inventory_repo.get_processed_event(session, event_id)
            if existing is not None:
                current_state = await self._inventory_repo.load_sku_state(
                    session, scenario_id, sku_id
                )
                current_seq = await self._inventory_repo.get_seq(session, scenario_id)
                return (True, current_state, current_seq, True)

            current = await self._inventory_repo.load_sku_state(session, scenario_id, sku_id)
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
                await self._inventory_repo.upsert_inventory_state(session, outcome.next_state)
                next_seq = await self._inventory_repo.increment_seq(session, scenario_id)
                ingest_response = EventIngestResponse(
                    event_id=event_id,
                    deduplicated=False,
                    scenario_id=scenario_id,
                    seq=next_seq,
                    state=outcome.next_state,
                    generated_alert=None,
                )
                await self._inventory_repo.record_processed_event(
                    session=session,
                    event_id=event_id,
                    scenario_id=scenario_id,
                    sku_id=sku_id,
                    event_type="ORDER_RESERVED",
                    quantity=quantity,
                    response=ingest_response,
                    now_ms=ts,
                )
                return (True, outcome.next_state, next_seq, False)

            if current.erp_stock >= quantity:
                lost_revenue = product.price_clp * quantity
                await self._metrics_repo.increment(
                    session,
                    scenario_id,
                    prevented_online_oversells=1,
                    erp_blind_stockouts=1,
                    erp_lost_revenue_clp=lost_revenue,
                )
            current_seq = await self._inventory_repo.get_seq(session, scenario_id)
            return (False, current, current_seq, False)

    async def record_substitute_accepted(
        self,
        request: AcceptSubstituteRequest,
        now_ms: int | None = None,
    ) -> AcceptSubstituteResponse:
        self._require_scenario(request.scenario_id)
        ts = self._resolve_now_ms(now_ms)
        event_id = f"sub:{request.order_id}:{request.substitute_sku_id}"
        saved_revenue = request.discounted_price_clp * request.quantity

        async with (
            self._locks[request.scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            product = await self._catalog_repo.require_product(session, request.substitute_sku_id)
            existing = await self._inventory_repo.get_processed_event(session, event_id)
            if existing is not None:
                return AcceptSubstituteResponse(
                    order_id=request.order_id,
                    scenario_id=request.scenario_id,
                    substitute_sku_id=request.substitute_sku_id,
                    reserved_qty=request.quantity,
                    saved_revenue_clp=saved_revenue,
                    seq=existing.seq,
                )

            current = await self._inventory_repo.load_sku_state(
                session,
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
            await self._inventory_repo.upsert_inventory_state(session, outcome.next_state)
            await self._metrics_repo.increment(
                session,
                request.scenario_id,
                goodstock_rescued_sales=1,
                goodstock_rescued_revenue_clp=saved_revenue,
            )
            next_seq = await self._inventory_repo.increment_seq(session, request.scenario_id)
            ingest_response = EventIngestResponse(
                event_id=event_id,
                deduplicated=False,
                scenario_id=request.scenario_id,
                seq=next_seq,
                state=outcome.next_state,
                generated_alert=None,
            )
            await self._inventory_repo.record_processed_event(
                session=session,
                event_id=event_id,
                scenario_id=request.scenario_id,
                sku_id=request.substitute_sku_id,
                event_type="ORDER_RESERVED",
                quantity=request.quantity,
                response=ingest_response,
                now_ms=ts,
            )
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
        async with (
            self._locks[request.scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            alert_row = await self._alerts_repo.require_alert(
                session, request.scenario_id, alert_id
            )
            alert = alert_row.to_contract()
            product = await self._catalog_repo.require_product(session, alert.sku_id)
            current = await self._inventory_repo.load_sku_state(
                session, request.scenario_id, alert.sku_id
            )
            next_state, resolved_alert = apply_human_alert_resolution(
                current=current,
                alert=alert,
                action=request.action,
                note=request.note,
                product=product,
                now_ms=ts,
            )
            await self._inventory_repo.upsert_inventory_state(session, next_state)
            pending_reduced = current.pending_removals - next_state.pending_removals
            if pending_reduced > 0:
                await self._inventory_repo.consume_pending_lots_fifo(
                    session,
                    request.scenario_id,
                    alert.sku_id,
                    pending_reduced,
                )
            alert_row.status = resolved_alert.status
            alert_row.resolved_at_ms = resolved_alert.resolved_at_ms
            alert_row.resolution_note = resolved_alert.resolution_note
            next_seq = await self._inventory_repo.increment_seq(session, request.scenario_id)
            return (resolved_alert, next_state, next_seq)

    async def sweep_expired_removals(
        self,
        scenario_id: ScenarioId,
        now_ms: int | None = None,
    ) -> list[ReconciliationAlert]:
        self._require_scenario(scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with (
            self._locks[scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            products = await self._catalog_repo.list_products(session)
            products_by_sku = {p.sku_id: p for p in products}
            created_alerts = await self._alerts_repo.sweep_expired_lots(
                session=session,
                scenario_id=scenario_id,
                products_by_sku=products_by_sku,
                now_ms=ts,
            )
            if not created_alerts:
                return []
            await self._inventory_repo.increment_seq(session, scenario_id)
            return created_alerts

    async def update_engine_projections(
        self,
        scenario_id: ScenarioId,
        estimated_carts: dict[str, float],
        stockout_probs: dict[str, float],
        engine_latency_ms: float,
    ) -> None:
        self._require_scenario(scenario_id)
        async with (
            self._locks[scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            await self._inventory_repo.update_projections(
                session=session,
                scenario_id=scenario_id,
                estimated_carts=estimated_carts,
                stockout_probs=stockout_probs,
            )
            await self._metrics_repo.update_engine_latency(
                session=session,
                scenario_id=scenario_id,
                engine_latency_ms=engine_latency_ms,
            )

    async def reset_scenario(
        self,
        scenario_id: ScenarioId,
        now_ms: int | None = None,
    ) -> ScenarioResetResponse:
        self._require_scenario(scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with (
            self._locks[scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            products = await self._catalog_repo.list_products(session)
            seeded_states = await self._inventory_repo.reset_scenario_tables(
                session=session,
                scenario_id=scenario_id,
                products=products,
                now_ms=ts,
            )
            next_seq = await self._inventory_repo.increment_seq(session, scenario_id)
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
        ts = self._resolve_now_ms(now_ms)
        async with (
            self._locks[scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            await self._catalog_repo.require_product(session, sku_id)
            existing = await self._inventory_repo.get_assignment(session, scenario_id, sku_id)
            if existing is not None and existing[0] != "IDLE":
                current_seq = await self._inventory_repo.get_seq(session, scenario_id)
                return RestockDispatchResponse(
                    scenario_id=scenario_id,
                    sku_id=sku_id,
                    assignment_status=existing[0],
                    seq=current_seq,
                )
            await self._inventory_repo.upsert_assignment(
                session=session,
                scenario_id=scenario_id,
                sku_id=sku_id,
                status="DISPATCHED",
                dispatched_at_ms=ts,
            )
            next_seq = await self._inventory_repo.increment_seq(session, scenario_id)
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
        async with (
            self._locks[scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            existing = await self._inventory_repo.get_assignment(session, scenario_id, sku_id)
            if existing is None and status != "IDLE":
                return await self._inventory_repo.get_seq(session, scenario_id)
            await self._inventory_repo.update_assignment_status(
                session, scenario_id, sku_id, status
            )
            return await self._inventory_repo.increment_seq(session, scenario_id)

    async def cancel_restock_dispatch(
        self,
        scenario_id: ScenarioId,
        sku_id: str,
    ) -> RestockDispatchResponse:
        self._require_scenario(scenario_id)
        async with (
            self._locks[scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            await self._catalog_repo.require_product(session, sku_id)
            await self._inventory_repo.delete_assignment(session, scenario_id, sku_id)
            next_seq = await self._inventory_repo.increment_seq(session, scenario_id)
            return RestockDispatchResponse(
                scenario_id=scenario_id,
                sku_id=sku_id,
                assignment_status="IDLE",
                seq=next_seq,
            )

    async def get_settings(self, scenario_id: ScenarioId) -> StoreSettings:
        self._require_scenario(scenario_id)
        async with self._db.new_session() as session:
            return await self._settings_repo.get_settings(session, scenario_id)

    async def update_settings(
        self,
        request: UpdateStoreSettingsRequest,
        now_ms: int | None = None,
    ) -> StoreSettings:
        self._require_scenario(request.scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with (
            self._locks[request.scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            return await self._settings_repo.update_settings(session, request, ts)

    async def get_metrics_history(self, scenario_id: ScenarioId) -> list[MetricsHistoryPoint]:
        self._require_scenario(scenario_id)
        async with self._db.new_session() as session:
            return await self._metrics_repo.list_history(session, scenario_id)

    async def record_metrics_snapshot(
        self,
        scenario_id: ScenarioId,
        total_cbar_clp: int,
        now_ms: int | None = None,
    ) -> None:
        self._require_scenario(scenario_id)
        ts = self._resolve_now_ms(now_ms)
        async with (
            self._locks[scenario_id],
            self._write_lock,
            self._db.new_session() as session,
            session.begin(),
        ):
            current_seq = await self._inventory_repo.get_seq(session, scenario_id)
            await self._metrics_repo.record_snapshot(
                session=session,
                scenario_id=scenario_id,
                seq=current_seq,
                total_cbar_clp=total_cbar_clp,
                now_ms=ts,
            )

    async def get_session(self) -> OperatorSession:
        async with self._db.new_session() as session:
            return await self._settings_repo.get_session(session)

    async def update_session(
        self,
        request: UpdateSessionRequest,
        now_ms: int | None = None,
    ) -> OperatorSession:
        ts = self._resolve_now_ms(now_ms)
        async with self._write_lock, self._db.new_session() as session, session.begin():
            return await self._settings_repo.update_session(session, request, ts)
