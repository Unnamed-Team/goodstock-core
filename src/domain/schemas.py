from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.gen.contracts import AlertKind, ReconciliationAlert, ScenarioId, SkuInventoryState


class ApiErrorResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:domain_error_envelope"},
    )

    error_code: str = Field(description="machine_code:GoodStockDomainError")
    message: str = Field(description="detail:error_message")
    details: dict[str, str | int | float] = Field(
        default_factory=dict,
        description="kv:structured_error_context",
    )


class HealthResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:service_health_status"},
    )

    status: Literal["ok"] = Field(default="ok", description="const:ok")
    scenarios: list[ScenarioId] = Field(description="enum_list:active_scenario_ids")
    uptime_ms: int = Field(ge=0, description="unit:ms; monotonic_since_startup")
    live_camera_connected: bool = Field(
        default=False,
        description="bool:true_when_live_camera_telemetry_is_active",
    )


class PendingAlertSpec(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:internal_pending_alert_spec"},
    )

    alert_kind: AlertKind = Field(description="enum:AlertKind")
    quantity: int = Field(ge=1, description="unit:units; ge=1")
    confidence: float = Field(ge=0.0, le=1.0, description="range:[0.0,1.0]; vision_confidence")
    message: str = Field(description="text:alert_summary")


class EventIngestResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:event_ingest_result"},
    )

    event_id: str = Field(description="id:idempotent_event_key")
    deduplicated: bool = Field(description="bool:true_if_event_id_replayed")
    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    seq: int = Field(ge=0, description="monotonic:scenario_sequence")
    state: SkuInventoryState = Field(description="ref:SkuInventoryState")
    generated_alert: ReconciliationAlert | None = Field(
        default=None,
        description="nullable; ref:ReconciliationAlert",
    )


class ScenarioResetResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:scenario_reset_result"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    seq: int = Field(ge=0, description="monotonic:post_reset_sequence")
    sku_count: int = Field(ge=0, description="count:reseeded_skus")


class RushSimulationResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:rush_simulation_result"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    events_applied: int = Field(ge=0, description="count:ingested_rush_events")
    seq: int = Field(ge=0, description="monotonic:post_simulation_sequence")
    top_task_sku_id: str | None = Field(
        default=None,
        description="nullable; ref:RestockTask.sku_id(rank=1)",
    )


class AcceptSubstituteResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:substitute_reservation_result"},
    )

    order_id: str = Field(description="id:order_identifier")
    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    substitute_sku_id: str = Field(description="ref:ProductSpec.sku_id")
    reserved_qty: int = Field(ge=1, description="unit:units; reserved_substitute_qty")
    saved_revenue_clp: int = Field(ge=0, description="unit:CLP; discounted_price*qty")
    seq: int = Field(ge=0, description="monotonic:scenario_sequence")


type OperatorRole = Literal["SUPERVISOR", "RESTOCKER"]


class StoreSettings(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:scenario_operational_settings"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    reconciliation_window_seconds: int = Field(
        ge=5,
        le=3600,
        description="unit:seconds; removal_expiration_window",
    )
    low_confidence_threshold: float = Field(
        ge=0.05,
        le=0.99,
        description="prob:[0.05,0.99]; vision_alert_cutoff",
    )
    shopper_sim_enabled: bool = Field(description="bool:background_shopper_simulation")
    updated_at_ms: int = Field(ge=0, description="epoch_ms; last_settings_update")


class UpdateStoreSettingsRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:update_store_settings_payload"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    reconciliation_window_seconds: int = Field(
        ge=5,
        le=3600,
        description="unit:seconds; removal_expiration_window",
    )
    low_confidence_threshold: float = Field(
        ge=0.05,
        le=0.99,
        description="prob:[0.05,0.99]; vision_alert_cutoff",
    )
    shopper_sim_enabled: bool = Field(description="bool:background_shopper_simulation")


class MetricsHistoryPoint(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:metrics_timeseries_point"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    seq: int = Field(ge=0, description="monotonic:scenario_sequence")
    ts_ms: int = Field(ge=0, description="epoch_ms; snapshot_timestamp")
    erp_blind_stockouts: int = Field(ge=0, description="count:blind_stockout_incidents")
    erp_lost_revenue_clp: int = Field(ge=0, description="unit:CLP; erp_lost_revenue")
    goodstock_rescued_revenue_clp: int = Field(ge=0, description="unit:CLP; rescued_revenue")
    completed_restocks: int = Field(ge=0, description="count:completed_restocks")
    total_cbar_clp: int = Field(ge=0, description="unit:CLP; aggregate_cbar_at_risk")


class OperatorSession(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:operator_session_context"},
    )

    session_id: str = Field(description="id:operator_session_key")
    operator_name: str = Field(min_length=1, max_length=64, description="str:operator_name")
    role: OperatorRole = Field(description="enum:OperatorRole")
    store_name: str = Field(min_length=1, max_length=64, description="str:store_branch_label")
    active: bool = Field(description="bool:session_active")
    updated_at_ms: int = Field(ge=0, description="epoch_ms; last_session_update")


class UpdateSessionRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:update_operator_session_payload"},
    )

    operator_name: str = Field(min_length=1, max_length=64, description="str:operator_name")
    role: OperatorRole = Field(description="enum:OperatorRole")
    store_name: str = Field(min_length=1, max_length=64, description="str:store_branch_label")
    active: bool = Field(default=True, description="bool:session_active")


class UpdateProductImageRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:update_product_image_payload"},
    )

    image_url: str = Field(min_length=1, max_length=2048, description="uri:product_image_url")


class WorkspaceSessionResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:anonymous_workspace_session"},
    )

    workspace_id: str = Field(min_length=1, max_length=64, description="id:anonymous_workspace_id")
    created_at_ms: int = Field(ge=0, description="epoch_ms; workspace_created_timestamp")
    expires_at_ms: int = Field(ge=0, description="epoch_ms; workspace_expiration_timestamp")
