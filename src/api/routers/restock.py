from fastapi import APIRouter, Depends

from src.api.dependencies import (
    RuntimeDep,
    ScenarioQuery,
    SkuPath,
    WorkspaceIdDep,
    require_capability_dep,
)
from src.domain.schemas import ApiErrorResponse
from src.gen.contracts import RestockDispatchRequest, RestockDispatchResponse, RestockTask

router = APIRouter()


@router.get(
    "/api/tasks",
    response_model=list[RestockTask],
    tags=["restock"],
    operation_id="list_restock_tasks",
    summary="list_ranked_restock_tasks",
    description="read_only; returns Sinkhorn/Bellman ranked tasks (full shelves ranked last)",
)
async def get_tasks(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    scenario_id: ScenarioQuery = "sim_lider",
) -> list[RestockTask]:
    return await runtime.get_tasks(workspace_id, scenario_id)


@router.post(
    "/api/tasks/{sku_id}/dispatch",
    response_model=RestockDispatchResponse,
    tags=["restock"],
    operation_id="dispatch_restock_task",
    summary="dispatch_restock_employee",
    description=(
        "mutates:restock_assignments(IDLE->DISPATCHED); "
        "side_effects=ws_broadcast(INVENTORY_UPDATED)+async_restock_worker(sim_lider)"
    ),
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:SCENARIO_NOT_FOUND|SKU_NOT_FOUND",
        },
    },
    dependencies=[Depends(require_capability_dep("restock:dispatch"))],
)
async def dispatch_restock(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    sku_id: SkuPath,
    payload: RestockDispatchRequest,
) -> RestockDispatchResponse:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, payload.scenario_id)
    response = await runtime.repo.dispatch_restock(
        payload.scenario_id,
        sku_id,
        workspace_id=effective_ws,
    )
    await runtime.recompute_and_broadcast(effective_ws, payload.scenario_id, "INVENTORY_UPDATED")
    runtime.shopper_sim.schedule_restock_worker(payload.scenario_id, sku_id, effective_ws)
    return response


@router.post(
    "/api/tasks/{sku_id}/cancel-dispatch",
    response_model=RestockDispatchResponse,
    tags=["restock"],
    operation_id="cancel_restock_dispatch",
    summary="cancel_restock_dispatch",
    description=(
        "mutates:restock_assignments(->IDLE)+cancels_active_worker; "
        "side_effects=recompute_engine+ws_broadcast(INVENTORY_UPDATED)"
    ),
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:SCENARIO_NOT_FOUND|SKU_NOT_FOUND",
        },
    },
    dependencies=[Depends(require_capability_dep("restock:dispatch"))],
)
async def cancel_restock_dispatch(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    sku_id: SkuPath,
    payload: RestockDispatchRequest,
) -> RestockDispatchResponse:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, payload.scenario_id)
    await runtime.shopper_sim.cancel_restock_worker(payload.scenario_id, sku_id, effective_ws)
    response = await runtime.repo.cancel_restock_dispatch(
        payload.scenario_id,
        sku_id,
        workspace_id=effective_ws,
    )
    await runtime.recompute_and_broadcast(effective_ws, payload.scenario_id, "INVENTORY_UPDATED")
    return response
