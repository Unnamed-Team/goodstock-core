import asyncio
import contextlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from src.api.dependencies import GoodStockRuntime
from src.api.openapi import attach_contract_schemas
from src.api.routers import (
    alerts,
    catalog,
    health,
    inventory,
    mcp_admin,
    media,
    metrics,
    restock,
    scenarios,
    storefront,
    workspaces,
    ws,
)
from src.api.routers import settings as settings_router
from src.api.ws_hub import MessagePackWsHub
from src.config import (
    DEFAULT_WORKSPACE_ID,
    SHARED_LIVE_CAMERA_WORKSPACE_ID,
    WORKSPACE_HEADER_NAME,
    AppSettings,
)
from src.domain.exceptions import GoodStockDomainError
from src.domain.schemas import ApiErrorResponse
from src.engine.causal_basket import CausalBasketEngine
from src.engine.dark_inventory import ParticleFilterEngine
from src.engine.rescue_agent import CheckoutRescueAgent
from src.engine.restock_optimizer import RestockOptimizer
from src.gen.contracts import CatalogContract, StoreAnchorsContract
from src.logging_config import configure_logging
from src.mcp.server import GoodStockMcpHub
from src.storage.media_storage import LocalVolumeMediaStorage
from src.storage.repository import InventoryRepository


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


def create_app(
    db_path: Path | str | None = None,
    contracts_dir: Path | str | None = None,
    web_dist_dir: Path | str | None = None,
    settings: AppSettings | None = None,
) -> FastAPI:
    _ = web_dist_dir
    resolved_settings = settings if settings is not None else AppSettings()
    configure_logging(resolved_settings.log_level)

    resolved_contracts = resolved_settings.resolve_contracts_dir(contracts_dir)
    resolved_db = resolved_settings.resolve_db_path(db_path)
    resolved_uploads = resolved_settings.resolve_uploads_dir(db_override=resolved_db)

    store_catalog = _load_catalog(resolved_contracts)
    anchors = _load_anchors(resolved_contracts)
    repo = InventoryRepository(
        db_path=resolved_db,
        catalog=store_catalog,
        workspace_ttl_seconds=resolved_settings.workspace_ttl_seconds,
        max_workspaces=resolved_settings.max_workspaces,
        anchors=anchors,
    )
    media_storage = LocalVolumeMediaStorage(
        root_dir=resolved_uploads,
        max_bytes=resolved_settings.max_image_upload_bytes,
    )
    particle_filter = ParticleFilterEngine(catalog=store_catalog)
    causal_engine = CausalBasketEngine(catalog=store_catalog)
    optimizer = RestockOptimizer(catalog=store_catalog, anchors=anchors)
    rescue_agent = CheckoutRescueAgent(
        catalog=store_catalog,
        gemini_api_key=resolved_settings.gemini_api_key,
        groq_api_key=resolved_settings.groq_api_key,
    )
    ws_hub = MessagePackWsHub()

    runtime = GoodStockRuntime(
        settings=resolved_settings,
        catalog=store_catalog,
        anchors=anchors,
        repo=repo,
        media_storage=media_storage,
        particle_filter=particle_filter,
        causal_engine=causal_engine,
        optimizer=optimizer,
        rescue_agent=rescue_agent,
        ws_hub=ws_hub,
    )
    mcp_hub = GoodStockMcpHub(runtime=runtime)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        await runtime.repo.initialize()
        await runtime.recompute_engine(DEFAULT_WORKSPACE_ID, "sim_lider")
        await runtime.recompute_engine(SHARED_LIVE_CAMERA_WORKSPACE_ID, "live_camera")
        sweeper_task = asyncio.create_task(
            runtime.shopper_sim.run_reconciliation_sweeper(runtime.ws_hub.active_workspaces)
        )
        shopper_task = (
            asyncio.create_task(
                runtime.shopper_sim.run_shopper_loop(
                    runtime.broadcast_frame,
                    runtime.ws_hub.active_workspaces,
                )
            )
            if runtime.shopper_sim.enabled
            else None
        )
        gc_task = asyncio.create_task(runtime.run_workspace_gc_loop())
        try:
            async with mcp_hub.session_manager.run():
                yield
        finally:
            for bg_task in (gc_task, sweeper_task, shopper_task):
                if bg_task is not None:
                    bg_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await bg_task
            await runtime.shopper_sim.stop_all_workers()
            await runtime.close_resources()
            await runtime.repo.close()

    openapi_tags: list[dict[str, str]] = [
        {"name": "system", "description": "health_and_scene_geometry"},
        {"name": "inventory", "description": "catalog_stock_and_metrics_queries"},
        {"name": "orders", "description": "checkout_reservation_and_substitute_rescue"},
        {"name": "restock", "description": "task_priority_queue_and_worker_dispatch"},
        {"name": "alerts", "description": "reconciliation_alerts_and_resolution"},
        {"name": "scenarios", "description": "scenario_reset_and_synthetic_rush"},
        {"name": "settings", "description": "scenario_thresholds_and_sim_controls"},
        {"name": "session", "description": "operator_session_and_anonymous_workspaces"},
        {"name": "mcp", "description": "mcp_server_tokens_and_module_permissions"},
    ]

    app = FastAPI(
        title="GoodStock API",
        version="1.0.0",
        summary="operational_inventory_and_causal_restock_api",
        description=(
            "protocol=REST/JSON; session_header=X-GoodStock-Session; "
            "ws_endpoint=/ws/{scenario_id}?session_id={workspace_id}; "
            "ws_encoding=msgpack; extra_fields=forbid"
        ),
        servers=[{"url": "/", "description": "active_origin"}],
        openapi_tags=openapi_tags,
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.state.mcp_hub = mcp_hub

    app.add_middleware(
        CORSMiddleware,
        allow_origins=runtime.allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "Idempotency-Key",
            "Authorization",
            "Mcp-Session-Id",
            "MCP-Protocol-Version",
            WORKSPACE_HEADER_NAME,
        ],
        expose_headers=["Mcp-Session-Id", "MCP-Protocol-Version"],
    )

    @app.middleware("http")
    async def apply_security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=()",
        )
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-site")
        if request.url.path.startswith("/api/") or request.url.path.startswith("/mcp"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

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

    app.include_router(health.router)
    app.include_router(catalog.router)
    app.include_router(media.router)
    app.include_router(inventory.router)
    app.include_router(restock.router)
    app.include_router(alerts.router)
    app.include_router(storefront.router)
    app.include_router(scenarios.router)
    app.include_router(metrics.router)
    app.include_router(settings_router.router)
    app.include_router(mcp_admin.router)
    app.include_router(workspaces.router)
    app.include_router(ws.router)
    app.router.routes.append(
        Route(
            "/mcp",
            mcp_hub,
            methods=["GET", "POST", "DELETE"],
            include_in_schema=False,
        )
    )
    app.router.routes.append(
        Route(
            "/mcp/",
            mcp_hub,
            methods=["GET", "POST", "DELETE"],
            include_in_schema=False,
        )
    )

    attach_contract_schemas(app)
    return app
