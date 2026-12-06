from fastapi import APIRouter

from src.api.dependencies import RuntimeDep, ScenarioQuery, SkuPath
from src.domain.schemas import ApiErrorResponse, UpdateProductImageRequest
from src.gen.contracts import CatalogContract, ProductSpec, StoreAnchorsContract

router = APIRouter()


@router.get(
    "/api/products",
    response_model=list[ProductSpec],
    tags=["inventory"],
    operation_id="list_products",
    summary="list_catalog_products",
    description="read_only; returns persisted ProductSpec catalog entries",
)
async def get_products(
    runtime: RuntimeDep,
    scenario_id: ScenarioQuery = "sim_lider",
) -> list[ProductSpec]:
    _ = scenario_id
    return await runtime.repo.list_products()


@router.get(
    "/api/catalog",
    response_model=CatalogContract,
    tags=["inventory"],
    operation_id="get_store_catalog",
    summary="get_store_catalog",
    description="read_only; returns store metadata, causal_links, and persisted products",
)
async def get_catalog(runtime: RuntimeDep) -> CatalogContract:
    products = await runtime.repo.list_products()
    return runtime.catalog.model_copy(update={"products": products})


@router.put(
    "/api/products/{sku_id}/image",
    response_model=ProductSpec,
    tags=["inventory"],
    operation_id="update_product_image",
    summary="update_product_image",
    description="mutates:sqlite+ram; updates persisted ProductSpec.image_url for sku_id",
    responses={
        404: {"model": ApiErrorResponse, "description": "error_code:SKU_NOT_FOUND"},
        422: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_STATE_TRANSITION|VALIDATION_ERROR",
        },
    },
)
async def put_product_image(
    runtime: RuntimeDep,
    sku_id: SkuPath,
    payload: UpdateProductImageRequest,
) -> ProductSpec:
    updated = await runtime.repo.update_product_image(sku_id, payload.image_url)
    runtime.products_by_sku[sku_id] = updated
    runtime.shopper_sim.products_by_sku[sku_id] = updated
    return updated


@router.get(
    "/api/scene/anchors",
    response_model=StoreAnchorsContract,
    tags=["system"],
    operation_id="get_scene_anchors",
    summary="get_3d_scene_anchors",
    description="read_only; returns backroom_origin, camera anchors, bays, and waypoints",
)
async def get_scene_anchors(runtime: RuntimeDep) -> StoreAnchorsContract:
    return runtime.anchors
