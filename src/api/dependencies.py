import time
from typing import Annotated, cast

from fastapi import Depends, Query, Request, WebSocket
from fastapi import Path as ApiPath

from src.api.ws_hub import MessagePackWsHub
from src.config import AppSettings
from src.engine.causal_basket import CausalBasketEngine
from src.engine.dark_inventory import ParticleFilterEngine
from src.engine.rescue_agent import CheckoutRescueAgent
from src.engine.restock_optimizer import RestockOptimizer
from src.engine.shopper_sim import ShopperSimulator
from src.gen.contracts import (
    CatalogContract,
    ProductSpec,
    RestockTask,
    ScenarioId,
    StoreAnchorsContract,
    WsEnvelope,
    WsFrameType,
)
from src.storage.repository import SCENARIO_IDS, InventoryRepository


def now_ms() -> int:
    return int(time.time() * 1000)


class GoodStockRuntime:
    def __init__(
        self,
        settings: AppSettings,
        catalog: CatalogContract,
        anchors: StoreAnchorsContract,
        repo: InventoryRepository,
        particle_filter: ParticleFilterEngine,
        causal_engine: CausalBasketEngine,
        optimizer: RestockOptimizer,
        rescue_agent: CheckoutRescueAgent,
        ws_hub: MessagePackWsHub,
    ) -> None:
        self.settings: AppSettings = settings
        self.catalog: CatalogContract = catalog
        self.anchors: StoreAnchorsContract = anchors
        self.repo: InventoryRepository = repo
        self.particle_filter: ParticleFilterEngine = particle_filter
        self.causal_engine: CausalBasketEngine = causal_engine
        self.optimizer: RestockOptimizer = optimizer
        self.rescue_agent: CheckoutRescueAgent = rescue_agent
        self.ws_hub: MessagePackWsHub = ws_hub
        self.tasks_cache: dict[ScenarioId, list[RestockTask]] = {
            scenario_id: [] for scenario_id in SCENARIO_IDS
        }
        self.started_at_ms: int = now_ms()
        self.products_by_sku: dict[str, ProductSpec] = {
            product.sku_id: product for product in catalog.products
        }
        self.bay_to_camera: dict[str, str] = {
            bay.bay_id: bay.camera_id for bay in anchors.bays
        }
        self.allowed_origins: list[str] = settings.resolve_cors_origins()
        self.live_camera_ttl_ms: int = settings.live_camera_ttl_ms
        self.last_live_camera_signal_ms: int | None = None
        self.shopper_sim: ShopperSimulator = ShopperSimulator(
            catalog=catalog,
            repo=repo,
            bay_to_camera=self.bay_to_camera,
            recompute_and_broadcast=self.recompute_and_broadcast,
            enabled=settings.enable_shopper_sim,
        )

    def mark_live_camera_signal(self) -> None:
        self.last_live_camera_signal_ms = now_ms()

    def is_live_camera_connected(self) -> bool:
        if self.settings.force_live_camera:
            return True
        if self.last_live_camera_signal_ms is None:
            return False
        return (now_ms() - self.last_live_camera_signal_ms) <= self.live_camera_ttl_ms

    async def recompute_engine(self, scenario_id: ScenarioId) -> list[RestockTask]:
        started = time.perf_counter()
        states = await self.repo.get_inventory(scenario_id)
        assignments = await self.repo.get_assignments(scenario_id)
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
            assignments=assignments,
        )
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        await self.repo.update_engine_projections(
            scenario_id=scenario_id,
            estimated_carts=estimated_carts,
            stockout_probs=stockout_probs,
            engine_latency_ms=elapsed_ms,
        )
        total_cbar = sum(c.total_cbar_clp for c in cbar_map.values())
        await self.repo.record_metrics_snapshot(scenario_id, total_cbar)
        self.tasks_cache[scenario_id] = tasks
        return tasks

    async def build_envelope(
        self,
        scenario_id: ScenarioId,
        frame_type: WsFrameType,
        ack_event_id: str | None = None,
    ) -> WsEnvelope:
        seq, inventory, alerts, misplaced_items, metrics = await self.repo.get_snapshot_bundle(
            scenario_id
        )
        return WsEnvelope(
            frame_type=frame_type,
            scenario_id=scenario_id,
            seq=seq,
            sent_at_ms=now_ms(),
            inventory=inventory,
            tasks=list(self.tasks_cache.get(scenario_id, [])),
            alerts=alerts,
            active_carts=list(self.shopper_sim.active_carts.get(scenario_id, [])),
            misplaced_items=misplaced_items,
            metrics=metrics,
            ack_event_id=ack_event_id,
        )

    async def broadcast_frame(
        self,
        scenario_id: ScenarioId,
        frame_type: WsFrameType,
        ack_event_id: str | None = None,
    ) -> None:
        envelope = await self.build_envelope(scenario_id, frame_type, ack_event_id=ack_event_id)
        await self.ws_hub.broadcast(envelope)

    async def recompute_and_broadcast(
        self,
        scenario_id: ScenarioId,
        frame_type: WsFrameType,
        ack_event_id: str | None = None,
    ) -> None:
        await self.recompute_engine(scenario_id)
        await self.broadcast_frame(scenario_id, frame_type, ack_event_id=ack_event_id)


def get_runtime(request: Request) -> GoodStockRuntime:
    return cast("GoodStockRuntime", request.app.state.runtime)


def get_ws_runtime(websocket: WebSocket) -> GoodStockRuntime:
    return cast("GoodStockRuntime", websocket.app.state.runtime)


RuntimeDep = Annotated[GoodStockRuntime, Depends(get_runtime)]
WsRuntimeDep = Annotated[GoodStockRuntime, Depends(get_ws_runtime)]

ScenarioQuery = Annotated[
    ScenarioId,
    Query(description="enum:ScenarioId; target_store_scenario"),
]
ScenarioPath = Annotated[
    ScenarioId,
    ApiPath(description="enum:ScenarioId; target_store_scenario"),
]
SkuPath = Annotated[
    str,
    ApiPath(min_length=1, description="ref:ProductSpec.sku_id"),
]
AlertPath = Annotated[
    str,
    ApiPath(min_length=1, description="ref:ReconciliationAlert.alert_id"),
]
