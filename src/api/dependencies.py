import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, cast

import httpx
from fastapi import Depends, Header, Query, Request, WebSocket
from fastapi import Path as ApiPath

from src.api.ws_hub import MessagePackWsHub
from src.config import (
    DEFAULT_WORKSPACE_ID,
    SHARED_LIVE_CAMERA_WORKSPACE_ID,
    WORKSPACE_HEADER_NAME,
    AppSettings,
)
from src.domain.exceptions import (
    InsufficientRolePermissionError,
    InvalidWorkspaceIdError,
)
from src.domain.permissions import OperatorCapability, has_capability_for_state
from src.domain.schemas import (
    CreateProductRequest,
    OperatorSession,
    ProductDeleteResponse,
    ProductMutationResponse,
    UpdateProductRequest,
    WorkspaceSessionResponse,
)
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
from src.storage.media_storage import MediaStorage
from src.storage.repository import SCENARIO_IDS, InventoryRepository

logger = logging.getLogger(__name__)
WORKSPACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(slots=True)
class WorkspaceEngines:
    products: list[ProductSpec]
    products_by_sku: dict[str, ProductSpec]
    particle_filter: ParticleFilterEngine
    causal_engine: CausalBasketEngine
    optimizer: RestockOptimizer
    rescue_agent: CheckoutRescueAgent


def now_ms() -> int:
    return int(time.time() * 1000)


def validate_workspace_id(raw_workspace_id: str | None) -> str:
    if raw_workspace_id is None:
        return DEFAULT_WORKSPACE_ID
    cleaned = raw_workspace_id.strip()
    if not cleaned:
        return DEFAULT_WORKSPACE_ID
    if not WORKSPACE_ID_PATTERN.fullmatch(cleaned):
        raise InvalidWorkspaceIdError(cleaned)
    return cleaned


class GoodStockRuntime:
    def __init__(
        self,
        settings: AppSettings,
        catalog: CatalogContract,
        anchors: StoreAnchorsContract,
        repo: InventoryRepository,
        media_storage: MediaStorage,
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
        self.media_storage: MediaStorage = media_storage
        self.particle_filter: ParticleFilterEngine = particle_filter
        self.causal_engine: CausalBasketEngine = causal_engine
        self.optimizer: RestockOptimizer = optimizer
        self.rescue_agent: CheckoutRescueAgent = rescue_agent
        self.ws_hub: MessagePackWsHub = ws_hub
        self.tasks_cache: dict[tuple[str, ScenarioId], list[RestockTask]] = {}
        self._workspace_engines: dict[str, WorkspaceEngines] = {}
        self._shared_rescue_http_client: httpx.AsyncClient | None = None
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

    def resolve_workspace(
        self,
        raw_workspace_id: str | None,
        scenario_id: ScenarioId | None = None,
    ) -> str:
        validated = validate_workspace_id(raw_workspace_id)
        if scenario_id == "live_camera":
            return SHARED_LIVE_CAMERA_WORKSPACE_ID
        return validated

    def _get_rescue_http_client(self) -> httpx.AsyncClient | None:
        if not (self.settings.gemini_api_key or self.settings.groq_api_key):
            return None
        if self._shared_rescue_http_client is None or self._shared_rescue_http_client.is_closed:
            self._shared_rescue_http_client = httpx.AsyncClient()
        return self._shared_rescue_http_client

    async def close_resources(self) -> None:
        if (
            self._shared_rescue_http_client is not None
            and not self._shared_rescue_http_client.is_closed
        ):
            await self._shared_rescue_http_client.aclose()
            self._shared_rescue_http_client = None

    async def get_workspace_engines(
        self,
        workspace_id: str,
        scenario_id: ScenarioId = "sim_lider",
    ) -> WorkspaceEngines:
        effective_ws = self.resolve_workspace(workspace_id, scenario_id)
        cached = self._workspace_engines.get(effective_ws)
        if cached is not None:
            return cached
        products = await self.repo.list_products(effective_ws, scenario_id)
        return self._build_workspace_engines(effective_ws, products, previous=None)

    def _build_workspace_engines(
        self,
        effective_ws: str,
        products: list[ProductSpec],
        previous: WorkspaceEngines | None,
    ) -> WorkspaceEngines:
        product_skus = {product.sku_id for product in products}
        filtered_links = [
            link
            for link in self.catalog.causal_links
            if link.trigger_sku_id in product_skus and link.dependent_sku_id in product_skus
        ]
        dynamic_catalog = self.catalog.model_copy(
            update={
                "products": products,
                "causal_links": filtered_links,
            }
        )
        particle_filter = ParticleFilterEngine(catalog=dynamic_catalog)
        if previous is not None:
            particle_filter.copy_workspace_state_from(previous.particle_filter, effective_ws)
        causal_engine = CausalBasketEngine(catalog=dynamic_catalog)
        optimizer = RestockOptimizer(catalog=dynamic_catalog, anchors=self.anchors)
        rescue_agent = CheckoutRescueAgent(
            catalog=dynamic_catalog,
            gemini_api_key=self.settings.gemini_api_key,
            groq_api_key=self.settings.groq_api_key,
            http_client=self._get_rescue_http_client(),
        )
        engines = WorkspaceEngines(
            products=products,
            products_by_sku={product.sku_id: product for product in products},
            particle_filter=particle_filter,
            causal_engine=causal_engine,
            optimizer=optimizer,
            rescue_agent=rescue_agent,
        )
        self._workspace_engines[effective_ws] = engines
        return engines

    async def refresh_workspace_engines(
        self,
        workspace_id: str,
        scenario_id: ScenarioId = "sim_lider",
    ) -> WorkspaceEngines:
        effective_ws = self.resolve_workspace(workspace_id, scenario_id)
        previous = self._workspace_engines.get(effective_ws)
        products = await self.repo.list_products(effective_ws, scenario_id)
        return self._build_workspace_engines(effective_ws, products, previous=previous)

    async def evict_workspaces_runtime(self, workspace_ids: list[str]) -> None:
        for workspace_id in workspace_ids:
            for scenario_id in SCENARIO_IDS:
                self.tasks_cache.pop((workspace_id, scenario_id), None)
            self._workspace_engines.pop(workspace_id, None)
            self.particle_filter.evict_workspace(workspace_id)
            self.media_storage.delete_workspace_media(workspace_id)
            await self.shopper_sim.evict_workspace(workspace_id)

    async def create_workspace(self) -> WorkspaceSessionResponse:
        protected = self.ws_hub.active_workspaces()
        session, evicted = await self.repo.create_workspace(protected_workspace_ids=protected)
        if evicted:
            await self.evict_workspaces_runtime(evicted)
        await self.recompute_engine(session.workspace_id, "sim_lider")
        return session

    async def ensure_workspace_ready(
        self,
        workspace_id: str,
        scenario_id: ScenarioId | None = None,
    ) -> str:
        effective_ws = self.resolve_workspace(workspace_id, scenario_id)
        protected = self.ws_hub.active_workspaces()
        evicted = await self.repo.ensure_workspace(
            effective_ws,
            scenario_id=scenario_id,
            protected_workspace_ids=protected,
        )
        if evicted:
            await self.evict_workspaces_runtime(evicted)
        return effective_ws

    async def require_capability(
        self,
        workspace_id: str,
        capability: OperatorCapability,
    ) -> OperatorSession:
        session_ws = await self.ensure_workspace_ready(workspace_id)
        operator_session = await self.repo.get_session(session_ws)
        if not has_capability_for_state(
            operator_session.role,
            operator_session.active,
            capability,
        ):
            raise InsufficientRolePermissionError(
                capability=capability,
                current_role=operator_session.role,
                access_state=operator_session.access_state,
            )
        return operator_session

    async def get_tasks(
        self,
        workspace_id: str,
        scenario_id: ScenarioId,
    ) -> list[RestockTask]:
        effective_ws = await self.ensure_workspace_ready(workspace_id, scenario_id)
        key = (effective_ws, scenario_id)
        cached = self.tasks_cache.get(key)
        if cached is None:
            return list(await self.recompute_engine(effective_ws, scenario_id))
        return list(cached)

    async def create_product(
        self,
        workspace_id: str,
        request: CreateProductRequest,
    ) -> ProductMutationResponse:
        effective_ws = await self.ensure_workspace_ready(workspace_id, request.scenario_id)
        response = await self.repo.create_product(request, workspace_id=effective_ws)
        await self.refresh_workspace_engines(effective_ws, request.scenario_id)
        await self.recompute_and_broadcast(
            effective_ws,
            request.scenario_id,
            "CATALOG_UPDATED",
        )
        return response

    async def update_product(
        self,
        workspace_id: str,
        sku_id: str,
        request: UpdateProductRequest,
    ) -> ProductMutationResponse:
        effective_ws = await self.ensure_workspace_ready(workspace_id, request.scenario_id)
        response, stale_image_url = await self.repo.update_product(
            sku_id,
            request,
            workspace_id=effective_ws,
        )
        if stale_image_url:
            self.media_storage.delete_product_image_by_url(effective_ws, stale_image_url)
        await self.refresh_workspace_engines(effective_ws, request.scenario_id)
        await self.recompute_and_broadcast(
            effective_ws,
            request.scenario_id,
            "CATALOG_UPDATED",
        )
        return response

    async def delete_product(
        self,
        workspace_id: str,
        sku_id: str,
        scenario_id: ScenarioId,
    ) -> ProductDeleteResponse:
        effective_ws = await self.ensure_workspace_ready(workspace_id, scenario_id)
        await self.shopper_sim.cancel_restock_worker(scenario_id, sku_id, effective_ws)
        response, deleted_product = await self.repo.delete_product(
            sku_id,
            scenario_id=scenario_id,
            workspace_id=effective_ws,
        )
        self.shopper_sim.remove_sku_from_carts(scenario_id, sku_id, effective_ws)
        if deleted_product.image_url:
            self.media_storage.delete_product_image_by_url(
                effective_ws,
                deleted_product.image_url,
            )
        await self.refresh_workspace_engines(effective_ws, scenario_id)
        await self.recompute_and_broadcast(effective_ws, scenario_id, "CATALOG_UPDATED")
        return response

    async def run_workspace_gc_loop(self) -> None:
        while True:
            await asyncio.sleep(60.0)
            try:
                protected = self.ws_hub.active_workspaces()
                purged = await self.repo.purge_expired_workspaces(
                    protected_workspace_ids=protected
                )
                if purged:
                    await self.evict_workspaces_runtime(purged)
                    logger.info("Purged %d expired workspaces", len(purged))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Workspace GC cycle failed: %s", exc)

    def mark_live_camera_signal(self) -> None:
        self.last_live_camera_signal_ms = now_ms()

    def is_live_camera_connected(self) -> bool:
        if self.settings.force_live_camera:
            return True
        if self.last_live_camera_signal_ms is None:
            return False
        return (now_ms() - self.last_live_camera_signal_ms) <= self.live_camera_ttl_ms

    async def recompute_engine(
        self,
        workspace_id: str,
        scenario_id: ScenarioId,
    ) -> list[RestockTask]:
        effective_ws = self.resolve_workspace(workspace_id, scenario_id)
        started = time.perf_counter()
        engines = await self.get_workspace_engines(effective_ws, scenario_id)
        states = await self.repo.get_inventory(scenario_id, effective_ws)
        assignments = await self.repo.get_assignments(scenario_id, effective_ws)
        estimates = engines.particle_filter.estimate_batch(
            scenario_id,
            states,
            workspace_id=effective_ws,
        )
        estimated_carts = {
            sku_id: estimate.estimated_cart_stock
            for sku_id, estimate in estimates.items()
        }
        stockout_probs = {
            sku_id: estimate.stockout_probability
            for sku_id, estimate in estimates.items()
        }
        cbar_map = engines.causal_engine.compute_cbar(stockout_probs)
        tasks = engines.optimizer.rank_tasks(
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
            workspace_id=effective_ws,
        )
        total_cbar = sum(c.total_cbar_clp for c in cbar_map.values())
        await self.repo.record_metrics_snapshot(
            scenario_id,
            total_cbar,
            workspace_id=effective_ws,
        )
        self.tasks_cache[(effective_ws, scenario_id)] = tasks
        return tasks

    async def build_envelope(
        self,
        workspace_id: str,
        scenario_id: ScenarioId,
        frame_type: WsFrameType,
        ack_event_id: str | None = None,
    ) -> WsEnvelope:
        effective_ws = self.resolve_workspace(workspace_id, scenario_id)
        key = (effective_ws, scenario_id)
        if key not in self.tasks_cache:
            await self.recompute_engine(effective_ws, scenario_id)
        seq, inventory, alerts, misplaced_items, metrics = await self.repo.get_snapshot_bundle(
            scenario_id,
            effective_ws,
        )
        return WsEnvelope(
            frame_type=frame_type,
            scenario_id=scenario_id,
            seq=seq,
            sent_at_ms=now_ms(),
            inventory=inventory,
            tasks=list(self.tasks_cache.get(key, [])),
            alerts=alerts,
            active_carts=self.shopper_sim.get_active_carts(scenario_id, effective_ws),
            misplaced_items=misplaced_items,
            metrics=metrics,
            ack_event_id=ack_event_id,
        )

    async def broadcast_frame(
        self,
        workspace_id: str,
        scenario_id: ScenarioId,
        frame_type: WsFrameType,
        ack_event_id: str | None = None,
    ) -> None:
        effective_ws = self.resolve_workspace(workspace_id, scenario_id)
        envelope = await self.build_envelope(
            effective_ws,
            scenario_id,
            frame_type,
            ack_event_id=ack_event_id,
        )
        await self.ws_hub.broadcast(envelope, effective_ws)

    async def recompute_and_broadcast(
        self,
        workspace_id: str,
        scenario_id: ScenarioId,
        frame_type: WsFrameType,
        ack_event_id: str | None = None,
    ) -> None:
        effective_ws = self.resolve_workspace(workspace_id, scenario_id)
        await self.recompute_engine(effective_ws, scenario_id)
        await self.broadcast_frame(
            effective_ws,
            scenario_id,
            frame_type,
            ack_event_id=ack_event_id,
        )


def get_runtime(request: Request) -> GoodStockRuntime:
    return cast("GoodStockRuntime", request.app.state.runtime)


def get_ws_runtime(websocket: WebSocket) -> GoodStockRuntime:
    return cast("GoodStockRuntime", websocket.app.state.runtime)


def get_workspace_id(
    workspace_header: Annotated[
        str | None,
        Header(
            alias=WORKSPACE_HEADER_NAME,
            description="id:optional_anonymous_workspace_session",
        ),
    ] = None,
) -> str:
    return validate_workspace_id(workspace_header)


RuntimeDep = Annotated[GoodStockRuntime, Depends(get_runtime)]
WsRuntimeDep = Annotated[GoodStockRuntime, Depends(get_ws_runtime)]
WorkspaceIdDep = Annotated[str, Depends(get_workspace_id)]


def require_capability_dep(
    capability: OperatorCapability,
) -> Callable[[RuntimeDep, WorkspaceIdDep], Awaitable[OperatorSession]]:
    async def _guard(
        runtime: RuntimeDep,
        workspace_id: WorkspaceIdDep,
    ) -> OperatorSession:
        return await runtime.require_capability(workspace_id, capability)

    return _guard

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
