from fastapi import APIRouter

from src.api.dependencies import RuntimeDep, ScenarioQuery
from src.domain.schemas import (
    ApiErrorResponse,
    OperatorSession,
    StoreSettings,
    UpdateSessionRequest,
    UpdateStoreSettingsRequest,
)

router = APIRouter()


@router.get(
    "/api/settings",
    response_model=StoreSettings,
    tags=["settings"],
    operation_id="get_store_settings",
    summary="get_scenario_settings",
    description="read_only; returns active reconciliation thresholds and sim flag",
    responses={
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    },
)
async def get_store_settings(
    runtime: RuntimeDep,
    scenario_id: ScenarioQuery = "sim_lider",
) -> StoreSettings:
    return await runtime.repo.get_settings(scenario_id)


@router.put(
    "/api/settings",
    response_model=StoreSettings,
    tags=["settings"],
    operation_id="update_store_settings",
    summary="update_scenario_settings",
    description="mutates:sqlite+ram; persists reconciliation thresholds and sim flag",
    responses={
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    },
)
async def put_store_settings(
    runtime: RuntimeDep,
    payload: UpdateStoreSettingsRequest,
) -> StoreSettings:
    return await runtime.repo.update_settings(payload)


@router.get(
    "/api/session",
    response_model=OperatorSession,
    tags=["session"],
    operation_id="get_operator_session",
    summary="get_operator_session",
    description="read_only; returns persisted active operator name, role, and branch",
)
async def get_operator_session(runtime: RuntimeDep) -> OperatorSession:
    return await runtime.repo.get_session()


@router.put(
    "/api/session",
    response_model=OperatorSession,
    tags=["session"],
    operation_id="update_operator_session",
    summary="update_operator_session",
    description="mutates:sqlite+ram; updates operator name, role, branch, and active flag",
)
async def put_operator_session(
    runtime: RuntimeDep,
    payload: UpdateSessionRequest,
) -> OperatorSession:
    return await runtime.repo.update_session(payload)
