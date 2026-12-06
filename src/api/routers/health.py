from fastapi import APIRouter

from src.api.dependencies import RuntimeDep, now_ms
from src.domain.schemas import HealthResponse
from src.storage.repository import SCENARIO_IDS

router = APIRouter()


@router.get(
    "/api/health",
    response_model=HealthResponse,
    tags=["system"],
    operation_id="get_health",
    summary="get_service_health",
    description="read_only; returns active scenarios and server uptime_ms",
)
async def get_health(runtime: RuntimeDep) -> HealthResponse:
    return HealthResponse(
        status="ok",
        scenarios=list(SCENARIO_IDS),
        uptime_ms=max(0, now_ms() - runtime.started_at_ms),
        live_camera_connected=runtime.is_live_camera_connected(),
    )
