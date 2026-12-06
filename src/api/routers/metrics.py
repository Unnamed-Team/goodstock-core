from fastapi import APIRouter

from src.api.dependencies import RuntimeDep, ScenarioQuery, WorkspaceIdDep
from src.domain.schemas import ApiErrorResponse, MetricsHistoryPoint
from src.gen.contracts import ABMetrics

router = APIRouter()


@router.get(
    "/api/metrics",
    response_model=ABMetrics,
    tags=["inventory"],
    operation_id="get_ab_metrics",
    summary="get_scenario_ab_metrics",
    description="read_only; returns ERP vs GoodStock aggregate KPI counters",
    responses={
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    },
)
async def get_metrics(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    scenario_id: ScenarioQuery = "sim_lider",
) -> ABMetrics:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, scenario_id)
    return await runtime.repo.get_metrics(scenario_id, effective_ws)


@router.get(
    "/api/metrics/history",
    response_model=list[MetricsHistoryPoint],
    tags=["inventory"],
    operation_id="list_metrics_history",
    summary="list_metrics_timeseries",
    description="read_only; returns up to 60 recent KPI and CBaR snapshots",
    responses={
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    },
)
async def get_metrics_history(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    scenario_id: ScenarioQuery = "sim_lider",
) -> list[MetricsHistoryPoint]:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, scenario_id)
    return await runtime.repo.get_metrics_history(scenario_id, effective_ws)
