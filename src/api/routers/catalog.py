from fastapi import APIRouter, Depends

from src.api.dependencies import (
    RuntimeDep,
    ScenarioQuery,
    SkuPath,
    WorkspaceIdDep,
    require_capability_dep,
)
from src.domain.schemas import (
    ApiErrorResponse,
    CreateProductRequest,
    ProductDeleteResponse,
    ProductMutationResponse,
    UpdateProductImageRequest,
    UpdateProductRequest,
)
from src.gen.contracts import CatalogContract, ProductSpec, StoreAnchorsContract

router = APIRouter()


@router.get(
    "/api/products",
    response_model=list[ProductSpec],
    tags=["inventory"],
    operation_id="list_products",
    summary="list_catalog_products",
    description="read_only; returns persisted ProductSpec catalog entries for workspace",
)
async def get_products(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    scenario_id: ScenarioQuery = "sim_lider",
) -> list[ProductSpec]:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, scenario_id)
    return await runtime.repo.list_products(effective_ws, scenario_id)


@router.get(
    "/api/catalog",
    response_model=CatalogContract,
    tags=["inventory"],
    operation_id="get_store_catalog",
    summary="get_store_catalog",
    description="read_only; returns store metadata, causal_links, and workspace products",
)
async def get_catalog(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
) -> CatalogContract:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, "sim_lider")
    products = await runtime.repo.list_products(effective_ws, "sim_lider")
    product_skus = {product.sku_id for product in products}
    filtered_links = [
        link
        for link in runtime.catalog.causal_links
        if link.trigger_sku_id in product_skus and link.dependent_sku_id in product_skus
    ]
    return runtime.catalog.model_copy(
        update={"products": products, "causal_links": filtered_links}
    )


@router.post(
    "/api/products",
    response_model=ProductMutationResponse,
    status_code=201,
    tags=["inventory"],
    operation_id="create_product",
    summary="create_catalog_product",
    description=(
        "mutates:sqlite+ram; inserts workspace ProductSpec and initial inventory state; "
        "side_effects=rebuild_engines+ws_broadcast(CATALOG_UPDATED)"
    ),
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
        409: {
            "model": ApiErrorResponse,
            "description": "error_code:DUPLICATE_SKU",
        },
        422: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_STATE_TRANSITION|VALIDATION_ERROR",
        },
    },
    dependencies=[Depends(require_capability_dep("catalog:create"))],
)
async def create_product(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    payload: CreateProductRequest,
) -> ProductMutationResponse:
    return await runtime.create_product(workspace_id, payload)


@router.put(
    "/api/products/{sku_id}",
    response_model=ProductMutationResponse,
    tags=["inventory"],
    operation_id="update_product",
    summary="update_catalog_product",
    description=(
        "mutates:sqlite+ram; updates workspace ProductSpec and adjusts inventory; "
        "side_effects=rebuild_engines+ws_broadcast(CATALOG_UPDATED)"
    ),
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:SKU_NOT_FOUND|SCENARIO_NOT_FOUND",
        },
        422: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_STATE_TRANSITION|VALIDATION_ERROR",
        },
    },
    dependencies=[Depends(require_capability_dep("catalog:update"))],
)
async def update_product(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    sku_id: SkuPath,
    payload: UpdateProductRequest,
) -> ProductMutationResponse:
    return await runtime.update_product(workspace_id, sku_id, payload)


@router.delete(
    "/api/products/{sku_id}",
    response_model=ProductDeleteResponse,
    tags=["inventory"],
    operation_id="delete_product",
    summary="delete_catalog_product",
    description=(
        "mutates:sqlite+ram; removes workspace ProductSpec and dependent rows; "
        "side_effects=cancels_worker+rebuild_engines+ws_broadcast(CATALOG_UPDATED)"
    ),
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:SKU_NOT_FOUND|SCENARIO_NOT_FOUND",
        },
    },
    dependencies=[Depends(require_capability_dep("catalog:delete"))],
)
async def delete_product(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    sku_id: SkuPath,
    scenario_id: ScenarioQuery = "sim_lider",
) -> ProductDeleteResponse:
    return await runtime.delete_product(workspace_id, sku_id, scenario_id)


@router.put(
    "/api/products/{sku_id}/image",
    response_model=ProductSpec,
    tags=["inventory"],
    operation_id="update_product_image",
    summary="update_product_image",
    description="mutates:sqlite+ram; updates persisted ProductSpec.image_url for sku_id",
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
        404: {"model": ApiErrorResponse, "description": "error_code:SKU_NOT_FOUND"},
        422: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_STATE_TRANSITION|VALIDATION_ERROR",
        },
    },
    dependencies=[Depends(require_capability_dep("catalog:upload_media"))],
)
async def put_product_image(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    sku_id: SkuPath,
    payload: UpdateProductImageRequest,
    scenario_id: ScenarioQuery = "sim_lider",
) -> ProductSpec:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, scenario_id)
    updated = await runtime.repo.update_product_image(
        sku_id,
        payload.image_url,
        workspace_id=effective_ws,
        scenario_id=scenario_id,
    )
    await runtime.refresh_workspace_engines(effective_ws, scenario_id)
    await runtime.recompute_and_broadcast(effective_ws, scenario_id, "CATALOG_UPDATED")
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
