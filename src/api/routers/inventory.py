from fastapi import APIRouter

from src.api.dependencies import RuntimeDep, ScenarioQuery
from src.domain.schemas import ApiErrorResponse, EventIngestResponse
from src.gen.contracts import (
    ActiveShopperCart,
    MisplacedItem,
    SkuInventoryState,
    StoreEventPayload,
)

router = APIRouter()


@router.get(
    "/api/inventory",
    response_model=list[SkuInventoryState],
    tags=["inventory"],
    operation_id="list_inventory",
    summary="list_sku_inventory_states",
    description="read_only; returns SkuInventoryState list for scenario_id",
    responses={
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    },
)
async def get_inventory(
    runtime: RuntimeDep,
    scenario_id: ScenarioQuery = "sim_lider",
) -> list[SkuInventoryState]:
    return await runtime.repo.get_inventory(scenario_id)


@router.get(
    "/api/misplaced",
    response_model=list[MisplacedItem],
    tags=["inventory"],
    operation_id="list_misplaced_items",
    summary="list_misplaced_stock_items",
    description="read_only; returns active misplaced stock dispersed in wrong locations",
    responses={
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    },
)
async def get_misplaced_items(
    runtime: RuntimeDep,
    scenario_id: ScenarioQuery = "sim_lider",
) -> list[MisplacedItem]:
    return await runtime.repo.get_misplaced_items(scenario_id)


@router.get(
    "/api/carts",
    response_model=list[ActiveShopperCart],
    tags=["inventory"],
    operation_id="list_active_carts",
    summary="list_active_shopper_carts",
    description="read_only; returns active in-store shopper carts with captive stock",
    responses={
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    },
)
async def get_active_carts(
    runtime: RuntimeDep,
    scenario_id: ScenarioQuery = "sim_lider",
) -> list[ActiveShopperCart]:
    return list(runtime.shopper_sim.active_carts.get(scenario_id, []))


@router.post(
    "/api/events",
    response_model=EventIngestResponse,
    tags=["inventory"],
    operation_id="ingest_store_event",
    summary="ingest_store_inventory_event",
    description=(
        "mutates:sqlite+ram; idempotent_on=event_id; "
        "side_effects=recompute_engine+ws_broadcast(INVENTORY_UPDATED)"
    ),
    responses={
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:SCENARIO_NOT_FOUND|SKU_NOT_FOUND",
        },
        422: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_STATE_TRANSITION|VALIDATION_ERROR",
        },
    },
)
async def ingest_event(
    runtime: RuntimeDep,
    payload: StoreEventPayload,
) -> EventIngestResponse:
    if payload.scenario_id == "live_camera":
        runtime.mark_live_camera_signal()
    response = await runtime.repo.apply_event(payload)
    if not response.deduplicated:
        await runtime.recompute_and_broadcast(
            payload.scenario_id,
            "INVENTORY_UPDATED",
            ack_event_id=payload.event_id,
        )
    return response
