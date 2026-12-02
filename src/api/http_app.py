import asyncio
import contextlib
import os
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import msgpack
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from src.api.ws_hub import MessagePackWsHub
from src.domain.exceptions import GoodStockDomainError, SkuNotFoundError
from src.domain.schemas import (
    AcceptSubstituteResponse,
    ApiErrorResponse,
    EventIngestResponse,
    HealthResponse,
    RushSimulationResponse,
    ScenarioResetResponse,
)
from src.engine.causal_basket import CausalBasketEngine
from src.engine.dark_inventory import ParticleFilterEngine
from src.engine.rescue_agent import CheckoutRescueAgent
from src.engine.restock_optimizer import RestockOptimizer
from src.gen.contracts import (
    ABMetrics,
    AcceptSubstituteRequest,
    AlertReviewRequest,
    CatalogContract,
    CheckoutLineResult,
    CheckoutRequest,
    CheckoutResponse,
    ProductSpec,
    ReconciliationAlert,
    RestockCompleteRequest,
    RestockTask,
    ScenarioId,
    SkuInventoryState,
    StoreAnchorsContract,
    StoreEventPayload,
    WsEnvelope,
    WsFrameType,
    WsInboundTelemetry,
)
from src.storage.sqlite_repo import SqliteInventoryRepository

SCENARIO_IDS: tuple[ScenarioId, ...] = ("sim_lider", "live_camera")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _resolve_contracts_dir(contracts_dir: Path | str | None) -> Path:
    if contracts_dir is not None:
        return Path(contracts_dir)
    env_dir = os.environ.get("GOODSTOCK_CONTRACTS_DIR")
    if env_dir:
        return Path(env_dir)
    repo_default = Path(__file__).resolve().parents[3] / "contracts"
    if repo_default.is_dir():
        return repo_default
    container_default = Path("/app/contracts")
    if container_default.is_dir():
        return container_default
    return repo_default


def _resolve_web_dist_dir(web_dist_dir: Path | str | None) -> Path:
    if web_dist_dir is not None:
        return Path(web_dist_dir)
    env_dir = os.environ.get("GOODSTOCK_WEB_DIST_DIR")
    if env_dir:
        return Path(env_dir)
    repo_default = Path(__file__).resolve().parents[3] / "web" / "dist"
    if repo_default.is_dir():
        return repo_default
    container_default = Path("/app/web/dist")
    if container_default.is_dir():
        return container_default
    return repo_default


def _resolve_db_path(db_path: Path | str | None) -> Path:
    if db_path is not None:
        return Path(db_path)
    env_path = os.environ.get("GOODSTOCK_DB_PATH")
    if env_path:
        return Path(env_path)
    return Path(__file__).resolve().parents[2] / "goodstock.db"


def _load_catalog(contracts_dir: Path) -> CatalogContract:
    primary = contracts_dir / "catalog_lider_demo.json"
    fallback = contracts_dir / "catalog.json"
    target = primary if primary.is_file() else fallback
    return CatalogContract.model_validate_json(target.read_bytes())


def _load_anchors(contracts_dir: Path) -> StoreAnchorsContract:
    primary = contracts_dir / "store_anchors_demo.json"
    fallback = contracts_dir / "store_anchors.json"
    target = primary if primary.is_file() else fallback
    return StoreAnchorsContract.model_validate_json(target.read_bytes())


class GoodStockRuntime:
    def __init__(
        self,
        catalog: CatalogContract,
        anchors: StoreAnchorsContract,
        repo: SqliteInventoryRepository,
        particle_filter: ParticleFilterEngine,
        causal_engine: CausalBasketEngine,
        optimizer: RestockOptimizer,
        rescue_agent: CheckoutRescueAgent,
        ws_hub: MessagePackWsHub,
    ) -> None:
        self.catalog: CatalogContract = catalog
        self.anchors: StoreAnchorsContract = anchors
        self.repo: SqliteInventoryRepository = repo
        self.particle_filter: ParticleFilterEngine = particle_filter
        self.causal_engine: CausalBasketEngine = causal_engine
        self.optimizer: RestockOptimizer = optimizer
        self.rescue_agent: CheckoutRescueAgent = rescue_agent
        self.ws_hub: MessagePackWsHub = ws_hub
        self.tasks_cache: dict[ScenarioId, list[RestockTask]] = {
            scenario_id: [] for scenario_id in SCENARIO_IDS
        }
        self.started_at_ms: int = _now_ms()
        self.products_by_sku: dict[str, ProductSpec] = {
            product.sku_id: product for product in catalog.products
        }

    async def recompute_engine(self, scenario_id: ScenarioId) -> list[RestockTask]:
        started = time.perf_counter()
        states = self.repo.get_inventory(scenario_id)
        estimates = self.particle_filter.estimate_batch(scenario_id, states)
        estimated_carts = {
            sku_id: estimate.estimated_cart_stock
            for sku_id, estimate in estimates.items()
        }
        stockout_probs = {
            sku_id: estimate.stockout_probability
            for sku_id, estimate in estimates.items()
        }
        cbar_map = self.causal_engine.compute_cbar(stockout_probs)
        tasks = self.optimizer.rank_tasks(
            scenario_id=scenario_id,
            states=states,
            estimated_carts=estimated_carts,
            stockout_probs=stockout_probs,
            cbar_map=cbar_map,
        )
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        await self.repo.update_engine_projections(
            scenario_id=scenario_id,
            estimated_carts=estimated_carts,
            stockout_probs=stockout_probs,
            engine_latency_ms=elapsed_ms,
        )
        self.tasks_cache[scenario_id] = tasks
        return tasks

    def build_envelope(
        self,
        scenario_id: ScenarioId,
        frame_type: WsFrameType,
        ack_event_id: str | None = None,
    ) -> WsEnvelope:
        return WsEnvelope(
            frame_type=frame_type,
            scenario_id=scenario_id,
            seq=self.repo.get_seq(scenario_id),
            sent_at_ms=_now_ms(),
            inventory=self.repo.get_inventory(scenario_id),
            tasks=list(self.tasks_cache.get(scenario_id, [])),
            alerts=self.repo.get_alerts(scenario_id),
            metrics=self.repo.get_metrics(scenario_id),
            ack_event_id=ack_event_id,
        )


def _split_quantity(total: int, max_chunk: int) -> list[int]:
    if total <= 0:
        return []
    chunks: list[int] = []
    remaining = total
    while remaining > 0:
        step = min(max_chunk, remaining)
        chunks.append(step)
        remaining -= step
    return chunks


def create_app(
    db_path: Path | str | None = None,
    contracts_dir: Path | str | None = None,
    web_dist_dir: Path | str | None = None,
) -> FastAPI:
    resolved_contracts = _resolve_contracts_dir(contracts_dir)
    resolved_web_dist = _resolve_web_dist_dir(web_dist_dir)
    resolved_db = _resolve_db_path(db_path)

    catalog = _load_catalog(resolved_contracts)
    anchors = _load_anchors(resolved_contracts)
    repo = SqliteInventoryRepository(db_path=resolved_db, catalog=catalog)
    particle_filter = ParticleFilterEngine(catalog=catalog)
    causal_engine = CausalBasketEngine(catalog=catalog)
    optimizer = RestockOptimizer(catalog=catalog, anchors=anchors)
    rescue_agent = CheckoutRescueAgent(catalog=catalog)
    ws_hub = MessagePackWsHub()

    runtime = GoodStockRuntime(
        catalog=catalog,
        anchors=anchors,
        repo=repo,
        particle_filter=particle_filter,
        causal_engine=causal_engine,
        optimizer=optimizer,
        rescue_agent=rescue_agent,
        ws_hub=ws_hub,
    )

    async def _reconciliation_sweeper() -> None:
        while True:
            await asyncio.sleep(30.0)
            for scenario_id in SCENARIO_IDS:
                generated = await runtime.repo.sweep_expired_removals(scenario_id)
                if generated:
                    await runtime.recompute_engine(scenario_id)
                    await runtime.ws_hub.broadcast(
                        runtime.build_envelope(scenario_id, "ALERT_UPDATED")
                    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        await runtime.repo.initialize()
        for scenario_id in SCENARIO_IDS:
            await runtime.recompute_engine(scenario_id)
        sweeper_task = asyncio.create_task(_reconciliation_sweeper())
        try:
            yield
        finally:
            sweeper_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweeper_task
            await runtime.repo.close()

    app = FastAPI(
        title="GoodStock API",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.runtime = runtime

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(GoodStockDomainError)
    async def handle_domain_error(
        _request: Request,
        exc: GoodStockDomainError,
    ) -> JSONResponse:
        error_body = ApiErrorResponse(
            error_code=exc.error_code,
            message=exc.message,
            details=exc.details,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body.model_dump(mode="python"),
        )

    @app.get("/api/health", response_model=HealthResponse)
    async def get_health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            scenarios=list(SCENARIO_IDS),
            uptime_ms=max(0, _now_ms() - runtime.started_at_ms),
        )

    @app.get("/api/products", response_model=list[ProductSpec])
    async def get_products(scenario_id: ScenarioId = "sim_lider") -> list[ProductSpec]:
        _ = scenario_id
        return runtime.repo.get_products()

    @app.get("/api/inventory", response_model=list[SkuInventoryState])
    async def get_inventory(
        scenario_id: ScenarioId = "sim_lider",
    ) -> list[SkuInventoryState]:
        return runtime.repo.get_inventory(scenario_id)

    @app.get("/api/tasks", response_model=list[RestockTask])
    async def get_tasks(scenario_id: ScenarioId = "sim_lider") -> list[RestockTask]:
        return list(runtime.tasks_cache.get(scenario_id, []))

    @app.get("/api/alerts", response_model=list[ReconciliationAlert])
    async def get_alerts(
        scenario_id: ScenarioId = "sim_lider",
    ) -> list[ReconciliationAlert]:
        return runtime.repo.get_alerts(scenario_id)

    @app.get("/api/metrics", response_model=ABMetrics)
    async def get_metrics(scenario_id: ScenarioId = "sim_lider") -> ABMetrics:
        return runtime.repo.get_metrics(scenario_id)

    @app.get("/api/scene/anchors", response_model=StoreAnchorsContract)
    async def get_scene_anchors() -> StoreAnchorsContract:
        return runtime.anchors

    @app.post("/api/events", response_model=EventIngestResponse)
    async def ingest_event(payload: StoreEventPayload) -> EventIngestResponse:
        response = await runtime.repo.apply_event(payload)
        if not response.deduplicated:
            await runtime.recompute_engine(payload.scenario_id)
            await runtime.ws_hub.broadcast(
                runtime.build_envelope(
                    payload.scenario_id,
                    "INVENTORY_UPDATED",
                    ack_event_id=payload.event_id,
                )
            )
        return response

    @app.post("/api/orders/checkout", response_model=CheckoutResponse)
    async def checkout_order(
        payload: CheckoutRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> CheckoutResponse:
        cleaned_key = idempotency_key.strip() if idempotency_key else ""
        order_id = cleaned_key if cleaned_key else str(uuid4())
        cart_sku_ids = [item.sku_id for item in payload.items]
        results: list[CheckoutLineResult] = []
        all_reserved = True

        for idx, item in enumerate(payload.items):
            line_key = f"{order_id}:{idx}:{item.sku_id}"
            reserved, _state, _seq, _dedup = await runtime.repo.reserve_checkout_item(
                scenario_id=payload.scenario_id,
                idempotency_key=line_key,
                sku_id=item.sku_id,
                quantity=item.quantity,
            )
            if reserved:
                results.append(
                    CheckoutLineResult(
                        sku_id=item.sku_id,
                        requested_qty=item.quantity,
                        reserved_qty=item.quantity,
                        status="RESERVED",
                        rescue_offer=None,
                    )
                )
            else:
                all_reserved = False
                offer = await runtime.rescue_agent.recommend(
                    item.sku_id,
                    cart_sku_ids,
                    runtime.repo.get_inventory_map(payload.scenario_id),
                )
                if offer is not None:
                    results.append(
                        CheckoutLineResult(
                            sku_id=item.sku_id,
                            requested_qty=item.quantity,
                            reserved_qty=0,
                            status="RESCUE_OFFERED",
                            rescue_offer=offer,
                        )
                    )
                else:
                    results.append(
                        CheckoutLineResult(
                            sku_id=item.sku_id,
                            requested_qty=item.quantity,
                            reserved_qty=0,
                            status="OUT_OF_STOCK",
                            rescue_offer=None,
                        )
                    )

        await runtime.recompute_engine(payload.scenario_id)
        await runtime.ws_hub.broadcast(
            runtime.build_envelope(payload.scenario_id, "INVENTORY_UPDATED")
        )
        return CheckoutResponse(
            order_id=order_id,
            scenario_id=payload.scenario_id,
            approved=all_reserved and len(results) > 0,
            results=results,
            inventory_seq=runtime.repo.get_seq(payload.scenario_id),
        )

    @app.post("/api/orders/substitute", response_model=AcceptSubstituteResponse)
    async def accept_substitute(
        payload: AcceptSubstituteRequest,
    ) -> AcceptSubstituteResponse:
        response = await runtime.repo.record_substitute_accepted(payload)
        await runtime.recompute_engine(payload.scenario_id)
        await runtime.ws_hub.broadcast(
            runtime.build_envelope(payload.scenario_id, "INVENTORY_UPDATED")
        )
        return response

    @app.post("/api/alerts/{alert_id}/review", response_model=ReconciliationAlert)
    async def review_alert(
        alert_id: str,
        payload: AlertReviewRequest,
    ) -> ReconciliationAlert:
        alert, _state, _seq = await runtime.repo.review_alert(alert_id, payload)
        await runtime.recompute_engine(payload.scenario_id)
        await runtime.ws_hub.broadcast(
            runtime.build_envelope(payload.scenario_id, "ALERT_UPDATED")
        )
        return alert

    @app.post("/api/tasks/{sku_id}/restock", response_model=EventIngestResponse)
    async def complete_restock(
        sku_id: str,
        payload: RestockCompleteRequest,
    ) -> EventIngestResponse:
        product = runtime.products_by_sku.get(sku_id)
        if product is None:
            raise SkuNotFoundError(sku_id)
        inventory_map = runtime.repo.get_inventory_map(payload.scenario_id)
        current = inventory_map.get(sku_id)
        if current is None:
            raise SkuNotFoundError(sku_id)
        if payload.quantity is not None and payload.quantity >= 1:
            replenish_qty = payload.quantity
        else:
            replenish_qty = max(1, product.shelf_capacity - current.observed_shelf_stock)

        event = StoreEventPayload(
            event_id=f"restock-{uuid4()}",
            scenario_id=payload.scenario_id,
            sku_id=sku_id,
            event_type="RESTOCK_COMPLETED",
            quantity=replenish_qty,
            confidence=1.0,
            timestamp_ms=_now_ms(),
        )
        response = await runtime.repo.apply_event(event)
        await runtime.recompute_engine(payload.scenario_id)
        await runtime.ws_hub.broadcast(
            runtime.build_envelope(
                payload.scenario_id,
                "INVENTORY_UPDATED",
                ack_event_id=event.event_id,
            )
        )
        return response

    @app.post("/api/scenarios/{scenario_id}/reset", response_model=ScenarioResetResponse)
    async def reset_scenario(scenario_id: ScenarioId) -> ScenarioResetResponse:
        response = await runtime.repo.reset_scenario(scenario_id)
        runtime.particle_filter.reset(scenario_id)
        await runtime.recompute_engine(scenario_id)
        await runtime.ws_hub.broadcast(
            runtime.build_envelope(scenario_id, "SCENARIO_RESET")
        )
        return response

    @app.post(
        "/api/scenarios/{scenario_id}/simulate-rush",
        response_model=RushSimulationResponse,
    )
    async def simulate_rush(scenario_id: ScenarioId) -> RushSimulationResponse:
        now_ms = _now_ms()
        rush_token = uuid4().hex[:10]
        inventory_map = runtime.repo.get_inventory_map(scenario_id)
        planned_events: list[StoreEventPayload] = []
        event_idx = 0

        pan_state = inventory_map.get("SKU-PAN-COMPLETO")
        if pan_state is not None and pan_state.observed_shelf_stock > 1:
            pan_drop = pan_state.observed_shelf_stock - 1
            for chunk in _split_quantity(pan_drop, 5):
                event_idx += 1
                planned_events.append(
                    StoreEventPayload(
                        event_id=f"rush-{rush_token}-{event_idx}",
                        scenario_id=scenario_id,
                        sku_id="SKU-PAN-COMPLETO",
                        event_type="SHELF_REMOVAL",
                        quantity=chunk,
                        confidence=0.94,
                        camera_id="CAM-PASILLO-01",
                        timestamp_ms=now_ms + event_idx * 50,
                    )
                )

        companion_plan: tuple[tuple[str, int, int, str], ...] = (
            ("SKU-VIENESA-5UN", 6, 7, "CAM-PASILLO-01"),
            ("SKU-PALTA-HASS", 4, 5, "CAM-PASILLO-02"),
            ("SKU-TOMATE-GRANEL", 4, 7, "CAM-PASILLO-02"),
        )
        for sku_id, desired_drop, floor_stock, camera_id in companion_plan:
            state = inventory_map.get(sku_id)
            if state is not None and state.observed_shelf_stock > floor_stock:
                actual_drop = min(desired_drop, state.observed_shelf_stock - floor_stock)
                if actual_drop > 0:
                    event_idx += 1
                    planned_events.append(
                        StoreEventPayload(
                            event_id=f"rush-{rush_token}-{event_idx}",
                            scenario_id=scenario_id,
                            sku_id=sku_id,
                            event_type="SHELF_REMOVAL",
                            quantity=actual_drop,
                            confidence=0.91,
                            camera_id=camera_id,
                            timestamp_ms=now_ms + event_idx * 50,
                        )
                    )

        low_conf_target = "SKU-MAYO-KRAFT"
        mayo_state = inventory_map.get(low_conf_target)
        if mayo_state is not None and mayo_state.observed_shelf_stock > 0:
            low_conf_qty = min(2, mayo_state.observed_shelf_stock)
            event_idx += 1
            planned_events.append(
                StoreEventPayload(
                    event_id=f"rush-{rush_token}-{event_idx}",
                    scenario_id=scenario_id,
                    sku_id=low_conf_target,
                    event_type="SHELF_REMOVAL",
                    quantity=low_conf_qty,
                    confidence=0.48,
                    camera_id="CAM-PASILLO-02",
                    timestamp_ms=now_ms + event_idx * 50,
                )
            )

        events_applied = 0
        for event in planned_events:
            ingest_result = await runtime.repo.apply_event(event)
            if not ingest_result.deduplicated:
                events_applied += 1

        tasks = await runtime.recompute_engine(scenario_id)
        await runtime.ws_hub.broadcast(
            runtime.build_envelope(scenario_id, "INVENTORY_UPDATED")
        )
        top_task_sku_id = tasks[0].sku_id if tasks else None
        return RushSimulationResponse(
            scenario_id=scenario_id,
            events_applied=events_applied,
            seq=runtime.repo.get_seq(scenario_id),
            top_task_sku_id=top_task_sku_id,
        )

    @app.websocket("/ws/{scenario_id}")
    async def websocket_endpoint(websocket: WebSocket, scenario_id: ScenarioId) -> None:
        await runtime.ws_hub.connect(scenario_id, websocket)
        try:
            await runtime.ws_hub.send_envelope(
                websocket,
                runtime.build_envelope(scenario_id, "STATE_SNAPSHOT"),
            )
            while True:
                raw_bytes = await websocket.receive_bytes()
                try:
                    unpacked: object = msgpack.unpackb(raw_bytes, raw=False)
                    inbound = WsInboundTelemetry.model_validate(unpacked)
                except (
                    ValidationError,
                    ValueError,
                    TypeError,
                    msgpack.ExtraData,
                    msgpack.UnpackException,
                ):
                    continue

                if inbound.kind == "REQUEST_SNAPSHOT":
                    await runtime.ws_hub.send_envelope(
                        websocket,
                        runtime.build_envelope(scenario_id, "STATE_SNAPSHOT"),
                    )
                elif inbound.kind == "PING":
                    await runtime.ws_hub.send_envelope(
                        websocket,
                        runtime.build_envelope(scenario_id, "EVENT_ACK"),
                    )
                elif inbound.kind == "INGEST_EVENT" and inbound.event is not None:
                    event = inbound.event
                    if event.scenario_id != scenario_id:
                        event = event.model_copy(update={"scenario_id": scenario_id})
                    try:
                        ingest_resp = await runtime.repo.apply_event(event)
                    except GoodStockDomainError:
                        continue
                    if not ingest_resp.deduplicated:
                        await runtime.recompute_engine(scenario_id)
                        await runtime.ws_hub.broadcast(
                            runtime.build_envelope(
                                scenario_id,
                                "INVENTORY_UPDATED",
                                ack_event_id=event.event_id,
                            )
                        )
                    await runtime.ws_hub.send_envelope(
                        websocket,
                        runtime.build_envelope(
                            scenario_id,
                            "EVENT_ACK",
                            ack_event_id=event.event_id,
                        ),
                    )
        except WebSocketDisconnect:
            runtime.ws_hub.disconnect(scenario_id, websocket)
        except Exception:
            runtime.ws_hub.disconnect(scenario_id, websocket)

    index_file = resolved_web_dist / "index.html"
    if resolved_web_dist.is_dir() and index_file.is_file():
        dist_root = resolved_web_dist.resolve()
        assets_dir = resolved_web_dist / "assets"
        if assets_dir.is_dir():
            app.mount(
                "/assets",
                StaticFiles(directory=str(assets_dir)),
                name="web-assets",
            )
        scene_dir = resolved_web_dist / "scene"
        if scene_dir.is_dir():
            app.mount(
                "/scene",
                StaticFiles(directory=str(scene_dir)),
                name="web-scene",
            )

        @app.get("/", include_in_schema=False)
        async def serve_spa_root() -> Response:
            return FileResponse(index_file)

        @app.get("/operaciones", include_in_schema=False)
        async def serve_spa_operaciones() -> Response:
            return FileResponse(index_file)

        @app.get("/tienda", include_in_schema=False)
        async def serve_spa_tienda() -> Response:
            return FileResponse(index_file)

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa_fallback(full_path: str) -> Response:
            if (
                full_path.startswith("api/")
                or full_path == "api"
                or full_path.startswith("ws/")
                or full_path == "ws"
            ):
                raise HTTPException(status_code=404, detail="Not Found")
            candidate = (dist_root / full_path).resolve()
            if candidate.is_relative_to(dist_root) and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(index_file)

    return app
