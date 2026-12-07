from fastapi import APIRouter

from src.api.dependencies import AlertPath, RuntimeDep, ScenarioQuery, WorkspaceIdDep
from src.domain.permissions import capability_for_alert_action
from src.domain.schemas import ApiErrorResponse
from src.gen.contracts import AlertReviewRequest, ReconciliationAlert

router = APIRouter()


@router.get(
    "/api/alerts",
    response_model=list[ReconciliationAlert],
    tags=["alerts"],
    operation_id="list_reconciliation_alerts",
    summary="list_reconciliation_alerts",
    description="read_only; returns reconciliation alerts ordered newest first",
    responses={
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    },
)
async def get_alerts(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    scenario_id: ScenarioQuery = "sim_lider",
) -> list[ReconciliationAlert]:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, scenario_id)
    return await runtime.repo.get_alerts(scenario_id, effective_ws)


@router.post(
    "/api/alerts/{alert_id}/review",
    response_model=ReconciliationAlert,
    tags=["alerts"],
    operation_id="review_reconciliation_alert",
    summary="resolve_reconciliation_alert",
    description=(
        "mutates:alert_status+inventory_state; "
        "side_effects=recompute_engine+ws_broadcast(ALERT_UPDATED)"
    ),
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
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
    },
)
async def review_alert(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    alert_id: AlertPath,
    payload: AlertReviewRequest,
) -> ReconciliationAlert:
    await runtime.require_capability(
        workspace_id,
        capability_for_alert_action(payload.action),
    )
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, payload.scenario_id)
    alert, _state, _seq = await runtime.repo.review_alert(
        alert_id,
        payload,
        workspace_id=effective_ws,
    )
    await runtime.recompute_and_broadcast(effective_ws, payload.scenario_id, "ALERT_UPDATED")
    return alert
