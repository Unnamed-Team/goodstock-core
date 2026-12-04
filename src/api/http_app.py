import asyncio
import contextlib
import html
import json
import os
import random
import re
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

import msgpack
from fastapi import FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi import Path as ApiPath
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from pydantic.json_schema import models_json_schema

from src.api.ws_hub import MessagePackWsHub
from src.domain.exceptions import GoodStockDomainError
from src.domain.schemas import (
    AcceptSubstituteResponse,
    ApiErrorResponse,
    EventIngestResponse,
    HealthResponse,
    MetricsHistoryPoint,
    OperatorSession,
    RushSimulationResponse,
    ScenarioResetResponse,
    StoreSettings,
    UpdateProductImageRequest,
    UpdateSessionRequest,
    UpdateStoreSettingsRequest,
)
from src.engine.causal_basket import CausalBasketEngine
from src.engine.dark_inventory import ParticleFilterEngine
from src.engine.rescue_agent import CheckoutRescueAgent
from src.engine.restock_optimizer import RestockOptimizer
from src.gen.contracts import (
    ABMetrics,
    AcceptSubstituteRequest,
    ActiveShopperCart,
    AlertReviewRequest,
    CartLineItem,
    CatalogContract,
    CheckoutLineResult,
    CheckoutRequest,
    CheckoutResponse,
    MisplacedItem,
    ProductSpec,
    ReconciliationAlert,
    RestockDispatchRequest,
    RestockDispatchResponse,
    RestockTask,
    ScenarioId,
    SkuInventoryState,
    StoreAnchorsContract,
    StoreEventPayload,
    Vec3,
    WsEnvelope,
    WsFrameType,
    WsInboundTelemetry,
)
from src.storage.sqlite_repo import SqliteInventoryRepository

SCENARIO_IDS: tuple[ScenarioId, ...] = ("sim_lider", "live_camera")
PUBLIC_ORIGIN_DEFAULT = "https://goodstock.up.railway.app"
_PANEL_SUBTITLE_BY_SLUG: dict[str, str] = {
    "reposiciones": "Reposiciones",
    "alertas": "Alertas de Conciliación",
    "inventario": "Inventario en Vivo",
    "estadisticas": "Estadísticas",
    "configuracion": "Configuración",
    "sesion": "Sesión Operativa",
}
_STRIP_HEAD_TAGS_RE = re.compile(
    r"<title>.*?</title>|"
    r'<meta[^>]+name=["\'](?:description|robots|theme-color|twitter:[^"\']+)["\'][^>]*>|'
    r'<meta[^>]+property=["\']og:[^"\']+["\'][^>]*>|'
    r'<link[^>]+rel=["\']canonical["\'][^>]*>|'
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>.*?</script>',
    re.IGNORECASE | re.DOTALL,
)


def _resolve_public_origin(request: Request) -> str:
    env_origin = os.environ.get("GOODSTOCK_PUBLIC_URL")
    if env_origin:
        return env_origin.rstrip("/")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if host:
        return f"{proto}://{host}".rstrip("/")
    return PUBLIC_ORIGIN_DEFAULT


def _render_seo_html(template_html: str, route_path: str, request: Request) -> str:
    origin = _resolve_public_origin(request)
    normalized = route_path if route_path.startswith("/") else f"/{route_path}"
    if normalized == "/tienda/carrito":
        title = "Cuadra · Carrito de Compras"
        description = "Resumen y pago seguro de tu pedido de comestibles en Cuadra."
        image_url = f"{origin}/og/og-cuadra.webp"
        theme_color = "#FF4D00"
        robots = "noindex, nofollow"
        canonical_url = f"{origin}/tienda/carrito"
        site_name = "Cuadra"
        schema_ld: dict[str, object] | None = None
    elif normalized == "/tienda" or normalized.startswith("/tienda/"):
        title = "Cuadra · Supermercado Online con Stock en Tiempo Real"
        description = (
            "Comestibles frescos con disponibilidad omnicanal verificada al instante "
            "y despacho hoy en Cuadra."
        )
        image_url = f"{origin}/og/og-cuadra.webp"
        theme_color = "#FF4D00"
        robots = "index, follow"
        canonical_url = f"{origin}/tienda"
        site_name = "Cuadra"
        schema_ld = {
            "@context": "https://schema.org",
            "@type": "GroceryStore",
            "name": "Cuadra",
            "url": f"{origin}/tienda",
            "image": image_url,
            "priceRange": "CLP",
            "description": description,
        }
    elif normalized.startswith("/panel") or normalized == "/operaciones":
        slug = normalized.removeprefix("/panel/").split("/", 1)[0]
        section_label = _PANEL_SUBTITLE_BY_SLUG.get(slug, "Panel Operativo")
        title = f"GoodStock · {section_label}"
        description = (
            "Plataforma operativa de inventario en tiempo real: priorización de reposiciones, "
            "conciliación visión-POS y detección de stock cautivo."
        )
        image_url = f"{origin}/og/og-goodstock.webp"
        theme_color = "#22C55E"
        robots = "noindex, nofollow"
        canonical_url = f"{origin}{normalized}"
        site_name = "GoodStock"
        schema_ld = None
    else:
        title = "GoodStock · Inteligencia de Inventario y Reposición en Tiempo Real"
        description = (
            "Plataforma operativa de inventario en tiempo real: priorización de reposiciones, "
            "conciliación visión-POS, detección de stock cautivo y gemelo digital 3D."
        )
        image_url = f"{origin}/og/og-goodstock.webp"
        theme_color = "#22C55E"
        robots = "index, follow"
        canonical_url = f"{origin}/"
        site_name = "GoodStock"
        schema_ld = {
            "@context": "https://schema.org",
            "@type": "SoftwareApplication",
            "name": "GoodStock",
            "applicationCategory": "BusinessApplication",
            "operatingSystem": "Web",
            "url": f"{origin}/",
            "image": image_url,
            "description": description,
        }

    esc_title = html.escape(title, quote=True)
    esc_desc = html.escape(description, quote=True)
    esc_image = html.escape(image_url, quote=True)
    esc_canonical = html.escape(canonical_url, quote=True)
    esc_site = html.escape(site_name, quote=True)
    ld_block = (
        f'<script type="application/ld+json">{json.dumps(schema_ld, ensure_ascii=False)}</script>'
        if schema_ld is not None
        else ""
    )
    meta_block = (
        f"<title>{esc_title}</title>"
        f'<meta name="description" content="{esc_desc}" />'
        f'<meta name="robots" content="{robots}" />'
        f'<meta name="theme-color" content="{theme_color}" />'
        f'<link rel="canonical" href="{esc_canonical}" />'
        f'<meta property="og:type" content="website" />'
        f'<meta property="og:site_name" content="{esc_site}" />'
        f'<meta property="og:locale" content="es_CL" />'
        f'<meta property="og:title" content="{esc_title}" />'
        f'<meta property="og:description" content="{esc_desc}" />'
        f'<meta property="og:url" content="{esc_canonical}" />'
        f'<meta property="og:image" content="{esc_image}" />'
        f'<meta property="og:image:width" content="1200" />'
        f'<meta property="og:image:height" content="630" />'
        f'<meta property="og:image:alt" content="{esc_title}" />'
        f'<meta name="twitter:card" content="summary_large_image" />'
        f'<meta name="twitter:title" content="{esc_title}" />'
        f'<meta name="twitter:description" content="{esc_desc}" />'
        f'<meta name="twitter:image" content="{esc_image}" />'
        f"{ld_block}"
    )
    cleaned = _STRIP_HEAD_TAGS_RE.sub("", template_html)
    if "</head>" in cleaned:
        return cleaned.replace("</head>", f"{meta_block}</head>", 1)
    return f"{meta_block}{cleaned}"
SIM_SHOPPER_COUNT = 3
MAX_CART_UNITS = 6
CHECKOUT_TARGET = Vec3(x=7.4, y=0.0, z=1.8)
MISPLACED_DROP_SPOTS: tuple[tuple[str, str, Vec3], ...] = (
    ("DECOR-IZQ-N", "Góndola lateral izquierda", Vec3(x=-4.4, y=0.0, z=2.9)),
    ("DECOR-IZQ-S", "Góndola lateral izquierda", Vec3(x=-4.4, y=0.0, z=4.5)),
    ("DECOR-CEN-N", "Góndola lateral central", Vec3(x=-0.4, y=0.0, z=2.9)),
    ("DECOR-CEN-S", "Góndola lateral central", Vec3(x=-0.4, y=0.0, z=4.5)),
    ("FRIDGE-ZONE", "Zona refrigerados", Vec3(x=6.8, y=0.0, z=-5.5)),
)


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
        self.bay_to_camera: dict[str, str] = {
            bay.bay_id: bay.camera_id for bay in anchors.bays
        }
        self.restock_workers: dict[tuple[ScenarioId, str], asyncio.Task[None]] = {}
        self.misplaced_workers: dict[tuple[ScenarioId, str], asyncio.Task[None]] = {}
        self.active_carts: dict[ScenarioId, list[ActiveShopperCart]] = {
            "sim_lider": self._initial_sim_carts(),
            "live_camera": [],
        }
        self.shopper_sim_enabled: bool = (
            os.environ.get("GOODSTOCK_ENABLE_SHOPPER_SIM", "1") != "0"
            and "PYTEST_CURRENT_TEST" not in os.environ
        )

    @staticmethod
    def _initial_sim_carts() -> list[ActiveShopperCart]:
        return [
            ActiveShopperCart(
                cart_id=f"cart-sim-{slot + 1}",
                shopper_slot=slot,
                phase="BROWSING",
                max_capacity=MAX_CART_UNITS,
                total_units=0,
                items=[],
                target_sku_id=None,
                target_position=None,
            )
            for slot in range(SIM_SHOPPER_COUNT)
        ]

    def reset_carts(self, scenario_id: ScenarioId) -> None:
        self.active_carts[scenario_id] = (
            self._initial_sim_carts() if scenario_id == "sim_lider" else []
        )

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
            assignments=self.repo.get_assignments(scenario_id),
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
            active_carts=list(self.active_carts.get(scenario_id, [])),
            misplaced_items=self.repo.get_misplaced_items(scenario_id),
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


class _GoodStockFastAPI(FastAPI):
    def openapi(self) -> dict[str, Any]:
        if self.openapi_schema is not None:
            return self.openapi_schema
        schema = get_openapi(
            title=self.title,
            version=self.version,
            summary=self.summary,
            description=self.description,
            routes=self.routes,
            tags=self.openapi_tags,
            servers=self.servers,
        )
        _, extra_top = models_json_schema(
            [
                (WsEnvelope, "validation"),
                (WsInboundTelemetry, "validation"),
                (CatalogContract, "validation"),
            ],
            ref_template="#/components/schemas/{model}",
        )
        extra_defs = extra_top.get("$defs", {})
        comp_schemas = schema.setdefault("components", {}).setdefault("schemas", {})
        if isinstance(extra_defs, dict):
            for name, def_schema in extra_defs.items():
                comp_schemas.setdefault(name, def_schema)
        schema["components"]["schemas"] = dict(sorted(comp_schemas.items()))
        self.openapi_schema = schema
        return self.openapi_schema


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

    async def _run_restock_worker(scenario_id: ScenarioId, sku_id: str) -> None:
        key = (scenario_id, sku_id)
        product = runtime.products_by_sku.get(sku_id)
        if product is None:
            return
        walk_seconds = max(1.6, min(3.0, product.aisle_distance_m * 0.11))
        camera_id = runtime.bay_to_camera.get(product.bay_id, "CAM-PASILLO-01")
        try:
            await asyncio.sleep(walk_seconds)
            assign_entry = runtime.repo.get_assignments(scenario_id).get(sku_id)
            if assign_entry is None or assign_entry[0] == "IDLE":
                return
            await runtime.repo.set_assignment_status(scenario_id, sku_id, "RESTOCKING")
            await runtime.recompute_engine(scenario_id)
            await runtime.ws_hub.broadcast(
                runtime.build_envelope(scenario_id, "INVENTORY_UPDATED")
            )

            while True:
                await asyncio.sleep(0.55)
                current_assign = runtime.repo.get_assignments(scenario_id).get(sku_id)
                if current_assign is None or current_assign[0] == "IDLE":
                    break
                current_state = runtime.repo.get_inventory_map(scenario_id).get(sku_id)
                if (
                    current_state is None
                    or current_state.observed_shelf_stock >= product.shelf_capacity
                ):
                    await runtime.repo.set_assignment_status(scenario_id, sku_id, "IDLE")
                    await runtime.recompute_engine(scenario_id)
                    await runtime.ws_hub.broadcast(
                        runtime.build_envelope(scenario_id, "INVENTORY_UPDATED")
                    )
                    break

                missing = product.shelf_capacity - current_state.observed_shelf_stock
                step_qty = min(2, missing)
                event = StoreEventPayload(
                    event_id=f"cam-replenish-{uuid4()}",
                    scenario_id=scenario_id,
                    sku_id=sku_id,
                    event_type="SHELF_REPLENISH",
                    quantity=step_qty,
                    confidence=0.97,
                    camera_id=camera_id,
                    timestamp_ms=_now_ms(),
                )
                await runtime.repo.apply_event(event)
                await runtime.recompute_engine(scenario_id)
                await runtime.ws_hub.broadcast(
                    runtime.build_envelope(
                        scenario_id,
                        "INVENTORY_UPDATED",
                        ack_event_id=event.event_id,
                    )
                )
        except asyncio.CancelledError:
            raise
        finally:
            if runtime.restock_workers.get(key) is asyncio.current_task():
                runtime.restock_workers.pop(key, None)

    async def _run_misplaced_recovery_worker(
        scenario_id: ScenarioId,
        drop_id: str,
        sku_id: str,
        quantity: int,
    ) -> None:
        key = (scenario_id, drop_id)
        try:
            await asyncio.sleep(3.2)
            dispatched = await runtime.repo.mark_misplaced_dispatched(scenario_id, drop_id)
            if dispatched is None:
                return
            await runtime.ws_hub.broadcast(
                runtime.build_envelope(scenario_id, "INVENTORY_UPDATED")
            )
            await asyncio.sleep(5.5)
            event = StoreEventPayload(
                event_id=f"sim-recover-{drop_id}-{uuid4().hex[:8]}",
                scenario_id=scenario_id,
                sku_id=sku_id,
                event_type="MISPLACED_RECOVERED",
                quantity=quantity,
                confidence=1.0,
                drop_id=drop_id,
                timestamp_ms=_now_ms(),
            )
            with contextlib.suppress(GoodStockDomainError):
                await runtime.repo.apply_event(event)
                await runtime.recompute_engine(scenario_id)
                await runtime.ws_hub.broadcast(
                    runtime.build_envelope(
                        scenario_id,
                        "INVENTORY_UPDATED",
                        ack_event_id=event.event_id,
                    )
                )
        finally:
            if runtime.misplaced_workers.get(key) is asyncio.current_task():
                runtime.misplaced_workers.pop(key, None)

    def _schedule_misplaced_recovery(scenario_id: ScenarioId, item: MisplacedItem) -> None:
        key = (scenario_id, item.drop_id)
        existing = runtime.misplaced_workers.get(key)
        if existing is not None and not existing.done():
            return
        runtime.misplaced_workers[key] = asyncio.create_task(
            _run_misplaced_recovery_worker(
                scenario_id=scenario_id,
                drop_id=item.drop_id,
                sku_id=item.sku_id,
                quantity=item.quantity,
            )
        )

    async def _shopper_simulation_loop() -> None:
        rng = random.Random(2026)
        shopper_targets: dict[str, int] = {
            f"cart-sim-{slot + 1}": rng.randint(3, MAX_CART_UNITS)
            for slot in range(SIM_SHOPPER_COUNT)
        }
        slot_cursor = 0
        while True:
            await asyncio.sleep(2.2)
            if (
                not runtime.shopper_sim_enabled
                or not runtime.repo.get_settings("sim_lider").shopper_sim_enabled
            ):
                continue
            scenario_id: ScenarioId = "sim_lider"
            carts = runtime.active_carts.get(scenario_id)
            if not carts:
                runtime.reset_carts(scenario_id)
                carts = runtime.active_carts[scenario_id]

            for pending_drop in runtime.repo.get_misplaced_items(scenario_id):
                if pending_drop.status == "MISPLACED":
                    _schedule_misplaced_recovery(scenario_id, pending_drop)

            slot = slot_cursor % len(carts)
            slot_cursor += 1
            cart = carts[slot]
            cart_id = cart.cart_id
            items_map: dict[str, int] = {line.sku_id: line.quantity for line in cart.items}
            total_units = sum(items_map.values())
            target_units = shopper_targets.get(cart_id, MAX_CART_UNITS)
            inventory_map = runtime.repo.get_inventory_map(scenario_id)
            assignments = runtime.repo.get_assignments(scenario_id)

            if cart.phase == "CHECKOUT" and total_units > 0:
                last_ack: str | None = None
                for sku_id, line_qty in list(items_map.items()):
                    st = inventory_map.get(sku_id)
                    if st is None:
                        continue
                    sell_qty = min(line_qty, st.active_cart_qty, st.accounting_stock)
                    if sell_qty <= 0:
                        continue
                    pos_event = StoreEventPayload(
                        event_id=f"sim-pos-{cart_id}-{uuid4().hex[:10]}",
                        scenario_id=scenario_id,
                        sku_id=sku_id,
                        event_type="POS_SALE",
                        quantity=sell_qty,
                        confidence=1.0,
                        cart_id=cart_id,
                        timestamp_ms=_now_ms(),
                    )
                    with contextlib.suppress(GoodStockDomainError):
                        await runtime.repo.apply_event(pos_event)
                        last_ack = pos_event.event_id
                carts[slot] = ActiveShopperCart(
                    cart_id=cart_id,
                    shopper_slot=slot,
                    phase="BROWSING",
                    max_capacity=MAX_CART_UNITS,
                    total_units=0,
                    items=[],
                    target_sku_id=None,
                    target_position=None,
                )
                shopper_targets[cart_id] = rng.randint(3, MAX_CART_UNITS)
                await runtime.recompute_engine(scenario_id)
                await runtime.ws_hub.broadcast(
                    runtime.build_envelope(scenario_id, "INVENTORY_UPDATED", ack_event_id=last_ack)
                )
                continue

            if total_units >= target_units or total_units >= MAX_CART_UNITS:
                carts[slot] = ActiveShopperCart(
                    cart_id=cart_id,
                    shopper_slot=slot,
                    phase="CHECKOUT",
                    max_capacity=MAX_CART_UNITS,
                    total_units=total_units,
                    items=[CartLineItem(sku_id=k, quantity=v) for k, v in items_map.items()],
                    target_sku_id=None,
                    target_position=CHECKOUT_TARGET,
                )
                await runtime.ws_hub.broadcast(
                    runtime.build_envelope(scenario_id, "INVENTORY_UPDATED")
                )
                continue

            if total_units >= 2 and rng.random() < 0.18:
                drop_sku = rng.choice(list(items_map.keys()))
                zone_id, zone_label, drop_pos = rng.choice(MISPLACED_DROP_SPOTS)
                drop_id = f"drop-{uuid4().hex[:10]}"
                misplaced_event = StoreEventPayload(
                    event_id=f"sim-misplaced-{drop_id}",
                    scenario_id=scenario_id,
                    sku_id=drop_sku,
                    event_type="ITEM_MISPLACED",
                    quantity=1,
                    confidence=0.94,
                    cart_id=cart_id,
                    drop_id=drop_id,
                    found_zone_id=zone_id,
                    found_label=zone_label,
                    position=drop_pos,
                    timestamp_ms=_now_ms(),
                )
                with contextlib.suppress(GoodStockDomainError):
                    await runtime.repo.apply_event(misplaced_event)
                    items_map[drop_sku] -= 1
                    if items_map[drop_sku] <= 0:
                        items_map.pop(drop_sku, None)
                    next_total = sum(items_map.values())
                    carts[slot] = ActiveShopperCart(
                        cart_id=cart_id,
                        shopper_slot=slot,
                        phase="DROPPING_MISPLACED",
                        max_capacity=MAX_CART_UNITS,
                        total_units=next_total,
                        items=[CartLineItem(sku_id=k, quantity=v) for k, v in items_map.items()],
                        target_sku_id=drop_sku,
                        target_position=drop_pos,
                    )
                    for item in runtime.repo.get_misplaced_items(scenario_id):
                        if item.drop_id == drop_id:
                            _schedule_misplaced_recovery(scenario_id, item)
                            break
                    await runtime.recompute_engine(scenario_id)
                    await runtime.ws_hub.broadcast(
                        runtime.build_envelope(
                            scenario_id,
                            "INVENTORY_UPDATED",
                            ack_event_id=misplaced_event.event_id,
                        )
                    )
                continue

            candidates: list[tuple[ProductSpec, SkuInventoryState]] = []
            for product in runtime.catalog.products:
                state = inventory_map.get(product.sku_id)
                if state is not None and state.observed_shelf_stock > 0:
                    candidates.append((product, state))
            if not candidates:
                continue
            weights = [
                max(0.5, prod.hourly_velocity)
                * (0.35 if prod.sku_id in assignments else 1.0)
                for prod, _ in candidates
            ]
            chosen_prod, chosen_state = rng.choices(candidates, weights=weights, k=1)[0]
            remaining_space = max(0, MAX_CART_UNITS - total_units)
            if remaining_space <= 0:
                continue
            qty = min(
                chosen_state.observed_shelf_stock,
                remaining_space,
                2 if rng.random() < 0.25 else 1,
            )
            camera_id = runtime.bay_to_camera.get(chosen_prod.bay_id, "CAM-PASILLO-01")
            pick_event = StoreEventPayload(
                event_id=f"sim-shopper-{uuid4()}",
                scenario_id=scenario_id,
                sku_id=chosen_prod.sku_id,
                event_type="SHELF_REMOVAL",
                quantity=qty,
                confidence=0.95,
                camera_id=camera_id,
                cart_id=cart_id,
                timestamp_ms=_now_ms(),
            )
            with contextlib.suppress(GoodStockDomainError):
                await runtime.repo.apply_event(pick_event)
                items_map[chosen_prod.sku_id] = items_map.get(chosen_prod.sku_id, 0) + qty
                next_total = sum(items_map.values())
                carts[slot] = ActiveShopperCart(
                    cart_id=cart_id,
                    shopper_slot=slot,
                    phase="PICKING",
                    max_capacity=MAX_CART_UNITS,
                    total_units=next_total,
                    items=[CartLineItem(sku_id=k, quantity=v) for k, v in items_map.items()],
                    target_sku_id=chosen_prod.sku_id,
                    target_position=None,
                )
                await runtime.recompute_engine(scenario_id)
                await runtime.ws_hub.broadcast(
                    runtime.build_envelope(
                        scenario_id,
                        "INVENTORY_UPDATED",
                        ack_event_id=pick_event.event_id,
                    )
                )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        await runtime.repo.initialize()
        for scenario_id in SCENARIO_IDS:
            await runtime.recompute_engine(scenario_id)
        sweeper_task = asyncio.create_task(_reconciliation_sweeper())
        shopper_task = (
            asyncio.create_task(_shopper_simulation_loop())
            if runtime.shopper_sim_enabled
            else None
        )
        try:
            yield
        finally:
            sweeper_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweeper_task
            if shopper_task is not None:
                shopper_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await shopper_task
            for worker in list(runtime.restock_workers.values()):
                worker.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await worker
            for worker in list(runtime.misplaced_workers.values()):
                worker.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await worker
            await runtime.repo.close()

    openapi_tags: list[dict[str, str]] = [
        {"name": "system", "description": "health_and_scene_geometry"},
        {"name": "inventory", "description": "catalog_stock_and_metrics_queries"},
        {"name": "orders", "description": "checkout_reservation_and_substitute_rescue"},
        {"name": "restock", "description": "task_priority_queue_and_worker_dispatch"},
        {"name": "alerts", "description": "reconciliation_alerts_and_resolution"},
        {"name": "scenarios", "description": "scenario_reset_and_synthetic_rush"},
        {"name": "settings", "description": "scenario_thresholds_and_sim_controls"},
        {"name": "session", "description": "operator_session_and_role_context"},
    ]

    app = _GoodStockFastAPI(
        title="GoodStock API",
        version="1.0.0",
        summary="operational_inventory_and_causal_restock_api",
        description=(
            "protocol=REST/JSON; ws_endpoint=/ws/{scenario_id}; "
            "ws_encoding=msgpack; extra_fields=forbid"
        ),
        servers=[{"url": "/", "description": "active_origin"}],
        openapi_tags=openapi_tags,
        lifespan=lifespan,
    )
    app.state.runtime = runtime

    scenario_404_resp: dict[int | str, dict[str, Any]] = {
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    }
    sku_or_scenario_404_resp: dict[int | str, dict[str, Any]] = {
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:SCENARIO_NOT_FOUND|SKU_NOT_FOUND",
        },
    }
    event_ingest_err_resps: dict[int | str, dict[str, Any]] = {
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:SCENARIO_NOT_FOUND|SKU_NOT_FOUND",
        },
        422: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_STATE_TRANSITION|VALIDATION_ERROR",
        },
    }
    alert_review_err_resps: dict[int | str, dict[str, Any]] = {
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:ALERT_NOT_FOUND|SCENARIO_NOT_FOUND|SKU_NOT_FOUND",
        },
        409: {
            "model": ApiErrorResponse,
            "description": "error_code:ALERT_ALREADY_RESOLVED",
        },
        422: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_STATE_TRANSITION|VALIDATION_ERROR",
        },
    }
    product_image_err_resps: dict[int | str, dict[str, Any]] = {
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:SKU_NOT_FOUND",
        },
        422: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_STATE_TRANSITION|VALIDATION_ERROR",
        },
    }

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

    @app.get(
        "/api/health",
        response_model=HealthResponse,
        tags=["system"],
        operation_id="get_health",
        summary="get_service_health",
        description="read_only; returns active scenarios and server uptime_ms",
    )
    async def get_health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            scenarios=list(SCENARIO_IDS),
            uptime_ms=max(0, _now_ms() - runtime.started_at_ms),
        )

    @app.get(
        "/api/products",
        response_model=list[ProductSpec],
        tags=["inventory"],
        operation_id="list_products",
        summary="list_catalog_products",
        description="read_only; returns persisted ProductSpec catalog entries",
    )
    async def get_products(scenario_id: ScenarioQuery = "sim_lider") -> list[ProductSpec]:
        _ = scenario_id
        return await runtime.repo.list_products()

    @app.get(
        "/api/catalog",
        response_model=CatalogContract,
        tags=["inventory"],
        operation_id="get_store_catalog",
        summary="get_store_catalog",
        description="read_only; returns store metadata, causal_links, and persisted products",
    )
    async def get_catalog() -> CatalogContract:
        products = await runtime.repo.list_products()
        return runtime.catalog.model_copy(update={"products": products})

    @app.put(
        "/api/products/{sku_id}/image",
        response_model=ProductSpec,
        tags=["inventory"],
        operation_id="update_product_image",
        summary="update_product_image",
        description="mutates:sqlite+ram; updates persisted ProductSpec.image_url for sku_id",
        responses=product_image_err_resps,
    )
    async def put_product_image(
        sku_id: SkuPath,
        payload: UpdateProductImageRequest,
    ) -> ProductSpec:
        updated = await runtime.repo.update_product_image(sku_id, payload.image_url)
        runtime.products_by_sku[sku_id] = updated
        return updated

    @app.get(
        "/api/inventory",
        response_model=list[SkuInventoryState],
        tags=["inventory"],
        operation_id="list_inventory",
        summary="list_sku_inventory_states",
        description="read_only; returns SkuInventoryState list for scenario_id",
        responses=scenario_404_resp,
    )
    async def get_inventory(
        scenario_id: ScenarioQuery = "sim_lider",
    ) -> list[SkuInventoryState]:
        return runtime.repo.get_inventory(scenario_id)

    @app.get(
        "/api/tasks",
        response_model=list[RestockTask],
        tags=["restock"],
        operation_id="list_restock_tasks",
        summary="list_ranked_restock_tasks",
        description="read_only; returns Sinkhorn/Bellman ranked tasks (full shelves ranked last)",
    )
    async def get_tasks(scenario_id: ScenarioQuery = "sim_lider") -> list[RestockTask]:
        return list(runtime.tasks_cache.get(scenario_id, []))

    @app.get(
        "/api/alerts",
        response_model=list[ReconciliationAlert],
        tags=["alerts"],
        operation_id="list_reconciliation_alerts",
        summary="list_reconciliation_alerts",
        description="read_only; returns reconciliation alerts ordered newest first",
        responses=scenario_404_resp,
    )
    async def get_alerts(
        scenario_id: ScenarioQuery = "sim_lider",
    ) -> list[ReconciliationAlert]:
        return runtime.repo.get_alerts(scenario_id)

    @app.get(
        "/api/metrics",
        response_model=ABMetrics,
        tags=["inventory"],
        operation_id="get_ab_metrics",
        summary="get_scenario_ab_metrics",
        description="read_only; returns ERP vs GoodStock aggregate KPI counters",
        responses=scenario_404_resp,
    )
    async def get_metrics(scenario_id: ScenarioQuery = "sim_lider") -> ABMetrics:
        return runtime.repo.get_metrics(scenario_id)

    @app.get(
        "/api/scene/anchors",
        response_model=StoreAnchorsContract,
        tags=["system"],
        operation_id="get_scene_anchors",
        summary="get_3d_scene_anchors",
        description="read_only; returns backroom_origin, camera anchors, bays, and waypoints",
    )
    async def get_scene_anchors() -> StoreAnchorsContract:
        return runtime.anchors

    @app.get(
        "/api/misplaced",
        response_model=list[MisplacedItem],
        tags=["inventory"],
        operation_id="list_misplaced_items",
        summary="list_misplaced_stock_items",
        description="read_only; returns active misplaced stock dispersed in wrong locations",
        responses=scenario_404_resp,
    )
    async def get_misplaced_items(
        scenario_id: ScenarioQuery = "sim_lider",
    ) -> list[MisplacedItem]:
        return runtime.repo.get_misplaced_items(scenario_id)

    @app.get(
        "/api/carts",
        response_model=list[ActiveShopperCart],
        tags=["inventory"],
        operation_id="list_active_carts",
        summary="list_active_shopper_carts",
        description="read_only; returns active in-store shopper carts with captive stock",
        responses=scenario_404_resp,
    )
    async def get_active_carts(
        scenario_id: ScenarioQuery = "sim_lider",
    ) -> list[ActiveShopperCart]:
        return list(runtime.active_carts.get(scenario_id, []))

    @app.post(
        "/api/events",
        response_model=EventIngestResponse,
        tags=["inventory"],
        operation_id="ingest_store_event",
        summary="ingest_store_inventory_event",
        description=(
            "mutates:sqlite+ram; idempotent_on=event_id; "
            "side_effects=recompute_engine+ws_broadcast(INVENTORY_UPDATED)"
        ),
        responses=event_ingest_err_resps,
    )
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

    @app.post(
        "/api/orders/checkout",
        response_model=CheckoutResponse,
        tags=["orders"],
        operation_id="checkout_order",
        summary="reserve_cart_or_offer_substitute",
        description=(
            "mutates:reservations+metrics; idempotency_header=Idempotency-Key; "
            "side_effects=recompute_engine+ws_broadcast(INVENTORY_UPDATED)"
        ),
        responses=event_ingest_err_resps,
    )
    async def checkout_order(
        payload: CheckoutRequest,
        idempotency_key: Annotated[
            str | None,
            Header(alias="Idempotency-Key", description="idempotency:optional_client_order_key"),
        ] = None,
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

    @app.post(
        "/api/orders/substitute",
        response_model=AcceptSubstituteResponse,
        tags=["orders"],
        operation_id="accept_order_substitute",
        summary="accept_checkout_rescue_substitute",
        description=(
            "mutates:reservations+rescued_metrics; idempotent_on=order_id+substitute_sku_id; "
            "side_effects=recompute_engine+ws_broadcast(INVENTORY_UPDATED)"
        ),
        responses=event_ingest_err_resps,
    )
    async def accept_substitute(
        payload: AcceptSubstituteRequest,
    ) -> AcceptSubstituteResponse:
        response = await runtime.repo.record_substitute_accepted(payload)
        await runtime.recompute_engine(payload.scenario_id)
        await runtime.ws_hub.broadcast(
            runtime.build_envelope(payload.scenario_id, "INVENTORY_UPDATED")
        )
        return response

    @app.post(
        "/api/alerts/{alert_id}/review",
        response_model=ReconciliationAlert,
        tags=["alerts"],
        operation_id="review_reconciliation_alert",
        summary="resolve_reconciliation_alert",
        description=(
            "mutates:alert_status+inventory_state; "
            "side_effects=recompute_engine+ws_broadcast(ALERT_UPDATED)"
        ),
        responses=alert_review_err_resps,
    )
    async def review_alert(
        alert_id: AlertPath,
        payload: AlertReviewRequest,
    ) -> ReconciliationAlert:
        alert, _state, _seq = await runtime.repo.review_alert(alert_id, payload)
        await runtime.recompute_engine(payload.scenario_id)
        await runtime.ws_hub.broadcast(
            runtime.build_envelope(payload.scenario_id, "ALERT_UPDATED")
        )
        return alert

    @app.post(
        "/api/tasks/{sku_id}/dispatch",
        response_model=RestockDispatchResponse,
        tags=["restock"],
        operation_id="dispatch_restock_task",
        summary="dispatch_restock_employee",
        description=(
            "mutates:restock_assignments(IDLE->DISPATCHED); "
            "side_effects=ws_broadcast(INVENTORY_UPDATED)+async_restock_worker(sim_lider)"
        ),
        responses=sku_or_scenario_404_resp,
    )
    async def dispatch_restock(
        sku_id: SkuPath,
        payload: RestockDispatchRequest,
    ) -> RestockDispatchResponse:
        response = await runtime.repo.dispatch_restock(payload.scenario_id, sku_id)
        await runtime.recompute_engine(payload.scenario_id)
        await runtime.ws_hub.broadcast(
            runtime.build_envelope(payload.scenario_id, "INVENTORY_UPDATED")
        )
        if payload.scenario_id == "sim_lider" and runtime.shopper_sim_enabled:
            key = (payload.scenario_id, sku_id)
            existing_worker = runtime.restock_workers.get(key)
            if existing_worker is None or existing_worker.done():
                runtime.restock_workers[key] = asyncio.create_task(
                    _run_restock_worker(payload.scenario_id, sku_id)
                )
        return response

    @app.post(
        "/api/tasks/{sku_id}/cancel-dispatch",
        response_model=RestockDispatchResponse,
        tags=["restock"],
        operation_id="cancel_restock_dispatch",
        summary="cancel_restock_dispatch",
        description=(
            "mutates:restock_assignments(->IDLE)+cancels_active_worker; "
            "side_effects=recompute_engine+ws_broadcast(INVENTORY_UPDATED)"
        ),
        responses=sku_or_scenario_404_resp,
    )
    async def cancel_restock_dispatch(
        sku_id: SkuPath,
        payload: RestockDispatchRequest,
    ) -> RestockDispatchResponse:
        key = (payload.scenario_id, sku_id)
        existing_worker = runtime.restock_workers.pop(key, None)
        if existing_worker is not None and not existing_worker.done():
            existing_worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await existing_worker
        response = await runtime.repo.cancel_restock_dispatch(payload.scenario_id, sku_id)
        await runtime.recompute_engine(payload.scenario_id)
        await runtime.ws_hub.broadcast(
            runtime.build_envelope(payload.scenario_id, "INVENTORY_UPDATED")
        )
        return response

    @app.post(
        "/api/scenarios/{scenario_id}/reset",
        response_model=ScenarioResetResponse,
        tags=["scenarios"],
        operation_id="reset_scenario",
        summary="reset_scenario_state",
        description=(
            "mutates:truncates_scenario_tables+reseeds_catalog; "
            "side_effects=cancels_workers+recompute_engine+ws_broadcast(SCENARIO_RESET)"
        ),
        responses=scenario_404_resp,
    )
    async def reset_scenario(scenario_id: ScenarioPath) -> ScenarioResetResponse:
        for key in list(runtime.restock_workers.keys()):
            if key[0] == scenario_id:
                worker = runtime.restock_workers.pop(key, None)
                if worker is not None and not worker.done():
                    worker.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await worker
        for key in list(runtime.misplaced_workers.keys()):
            if key[0] == scenario_id:
                worker = runtime.misplaced_workers.pop(key, None)
                if worker is not None and not worker.done():
                    worker.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await worker
        response = await runtime.repo.reset_scenario(scenario_id)
        runtime.reset_carts(scenario_id)
        runtime.particle_filter.reset(scenario_id)
        await runtime.recompute_engine(scenario_id)
        await runtime.ws_hub.broadcast(
            runtime.build_envelope(scenario_id, "SCENARIO_RESET")
        )
        return response

    @app.post(
        "/api/scenarios/{scenario_id}/simulate-rush",
        response_model=RushSimulationResponse,
        tags=["scenarios"],
        operation_id="simulate_rush_scenario",
        summary="simulate_rush_hour_burst",
        description=(
            "mutates:ingests_synthetic_shelf_removals; "
            "side_effects=recompute_engine+ws_broadcast(INVENTORY_UPDATED)"
        ),
        responses=scenario_404_resp,
    )
    async def simulate_rush(scenario_id: ScenarioPath) -> RushSimulationResponse:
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

    @app.get(
        "/api/metrics/history",
        response_model=list[MetricsHistoryPoint],
        tags=["inventory"],
        operation_id="list_metrics_history",
        summary="list_metrics_timeseries",
        description="read_only; returns up to 60 recent KPI and CBaR snapshots",
        responses=scenario_404_resp,
    )
    async def get_metrics_history(
        scenario_id: ScenarioQuery = "sim_lider",
    ) -> list[MetricsHistoryPoint]:
        return runtime.repo.get_metrics_history(scenario_id)

    @app.get(
        "/api/settings",
        response_model=StoreSettings,
        tags=["settings"],
        operation_id="get_store_settings",
        summary="get_scenario_settings",
        description="read_only; returns active reconciliation thresholds and sim flag",
        responses=scenario_404_resp,
    )
    async def get_store_settings(scenario_id: ScenarioQuery = "sim_lider") -> StoreSettings:
        return runtime.repo.get_settings(scenario_id)

    @app.put(
        "/api/settings",
        response_model=StoreSettings,
        tags=["settings"],
        operation_id="update_store_settings",
        summary="update_scenario_settings",
        description="mutates:sqlite+ram; persists reconciliation thresholds and sim flag",
        responses=scenario_404_resp,
    )
    async def put_store_settings(payload: UpdateStoreSettingsRequest) -> StoreSettings:
        return await runtime.repo.update_settings(payload)

    @app.get(
        "/api/session",
        response_model=OperatorSession,
        tags=["session"],
        operation_id="get_operator_session",
        summary="get_operator_session",
        description="read_only; returns persisted active operator name, role, and branch",
    )
    async def get_operator_session() -> OperatorSession:
        return runtime.repo.get_session()

    @app.put(
        "/api/session",
        response_model=OperatorSession,
        tags=["session"],
        operation_id="update_operator_session",
        summary="update_operator_session",
        description="mutates:sqlite+ram; updates operator name, role, branch, and active flag",
    )
    async def put_operator_session(payload: UpdateSessionRequest) -> OperatorSession:
        return await runtime.repo.update_session(payload)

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
        template_html = index_file.read_text(encoding="utf-8")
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
        async def serve_spa_root(request: Request) -> Response:
            return HTMLResponse(_render_seo_html(template_html, "/", request))

        @app.get("/operaciones", include_in_schema=False)
        async def serve_spa_operaciones(request: Request) -> Response:
            return HTMLResponse(_render_seo_html(template_html, "/operaciones", request))

        @app.get("/panel", include_in_schema=False)
        async def serve_spa_panel_root(request: Request) -> Response:
            return HTMLResponse(_render_seo_html(template_html, "/panel", request))

        @app.get("/panel/{subpath:path}", include_in_schema=False)
        async def serve_spa_panel_subpath(subpath: str, request: Request) -> Response:
            return HTMLResponse(_render_seo_html(template_html, f"/panel/{subpath}", request))

        @app.get("/tienda", include_in_schema=False)
        async def serve_spa_tienda(request: Request) -> Response:
            return HTMLResponse(_render_seo_html(template_html, "/tienda", request))

        @app.get("/tienda/{subpath:path}", include_in_schema=False)
        async def serve_spa_tienda_subpath(subpath: str, request: Request) -> Response:
            return HTMLResponse(_render_seo_html(template_html, f"/tienda/{subpath}", request))

        @app.get("/robots.txt", include_in_schema=False)
        async def serve_robots_txt(request: Request) -> Response:
            robots_file = dist_root / "robots.txt"
            if robots_file.is_file():
                return FileResponse(robots_file, media_type="text/plain; charset=utf-8")
            origin = _resolve_public_origin(request)
            body = (
                "User-agent: *\n"
                "Allow: /\n"
                "Allow: /tienda\n"
                "Disallow: /panel/\n"
                "Disallow: /tienda/carrito\n"
                "Disallow: /api/\n"
                "Disallow: /ws/\n"
                f"Sitemap: {origin}/sitemap.xml\n"
            )
            return PlainTextResponse(body)

        @app.get("/sitemap.xml", include_in_schema=False)
        async def serve_sitemap_xml(request: Request) -> Response:
            sitemap_file = dist_root / "sitemap.xml"
            if sitemap_file.is_file():
                return FileResponse(sitemap_file, media_type="application/xml; charset=utf-8")
            origin = _resolve_public_origin(request)
            body = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                f"  <url><loc>{origin}/</loc><changefreq>daily</changefreq>"
                "<priority>1.0</priority></url>\n"
                f"  <url><loc>{origin}/tienda</loc><changefreq>hourly</changefreq>"
                "<priority>0.9</priority></url>\n"
                "</urlset>\n"
            )
            return Response(content=body, media_type="application/xml; charset=utf-8")

        @app.get("/llms.txt", include_in_schema=False)
        async def serve_llms_txt() -> Response:
            llms_file = dist_root / "llms.txt"
            if llms_file.is_file():
                return FileResponse(llms_file, media_type="text/plain; charset=utf-8")
            raise HTTPException(status_code=404, detail="Not Found")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa_fallback(full_path: str, request: Request) -> Response:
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
            return HTMLResponse(_render_seo_html(template_html, f"/{full_path}", request))

    return app
