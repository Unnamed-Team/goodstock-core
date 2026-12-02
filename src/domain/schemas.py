from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.gen.contracts import AlertKind, ReconciliationAlert, ScenarioId, SkuInventoryState


class ApiErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error_code: str
    message: str
    details: dict[str, str | int | float] = Field(default_factory=dict)


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"
    scenarios: list[ScenarioId]
    uptime_ms: int


class PendingAlertSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alert_kind: AlertKind
    quantity: int = Field(ge=1)
    confidence: float = Field(ge=0.0, le=1.0)
    message: str


class EventIngestResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    deduplicated: bool
    scenario_id: ScenarioId
    seq: int
    state: SkuInventoryState
    generated_alert: ReconciliationAlert | None = None


class ScenarioResetResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId
    seq: int
    sku_count: int


class RushSimulationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId
    events_applied: int
    seq: int
    top_task_sku_id: str | None = None


class AcceptSubstituteResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str
    scenario_id: ScenarioId
    substitute_sku_id: str
    reserved_qty: int
    saved_revenue_clp: int
    seq: int
