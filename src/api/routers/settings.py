from fastapi import APIRouter, Depends

from src.api.dependencies import (
    RuntimeDep,
    ScenarioQuery,
    WorkspaceIdDep,
    require_capability_dep,
)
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
    workspace_id: WorkspaceIdDep,
    scenario_id: ScenarioQuery = "sim_lider",
) -> StoreSettings:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, scenario_id)
    return await runtime.repo.get_settings(scenario_id, effective_ws)


@router.put(
    "/api/settings",
    response_model=StoreSettings,
    tags=["settings"],
    operation_id="update_store_settings",
    summary="update_scenario_settings",
    description="mutates:sqlite+ram; persists reconciliation thresholds and sim flag",
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    },
    dependencies=[Depends(require_capability_dep("settings:update"))],
)
async def put_store_settings(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    payload: UpdateStoreSettingsRequest,
) -> StoreSettings:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, payload.scenario_id)
    return await runtime.repo.update_settings(payload, workspace_id=effective_ws)


@router.get(
    "/api/session",
    response_model=OperatorSession,
    tags=["session"],
    operation_id="get_operator_session",
    summary="get_operator_session",
    description="read_only; returns persisted active operator name, role, and branch",
)
async def get_operator_session(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
) -> OperatorSession:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id)
    return await runtime.repo.get_session(effective_ws)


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
    workspace_id: WorkspaceIdDep,
    payload: UpdateSessionRequest,
) -> OperatorSession:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id)
    return await runtime.repo.update_session(payload, workspace_id=effective_ws)
