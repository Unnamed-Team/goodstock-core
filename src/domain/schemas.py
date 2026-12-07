from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.domain.mcp_policy import (
    McpAccessLevel as McpAccessLevel,
)
from src.domain.mcp_policy import (
    McpModuleId as McpModuleId,
)
from src.domain.mcp_policy import (
    McpPermissions as McpPermissions,
)
from src.domain.mcp_policy import (
    McpReadOnlyLevel as McpReadOnlyLevel,
)
from src.domain.mcp_policy import (
    McpToolMode as McpToolMode,
)
from src.domain.mcp_policy import (
    McpToolSummary as McpToolSummary,
)
from src.domain.permissions import (
    OperatorAccessState as OperatorAccessState,
)
from src.domain.permissions import (
    OperatorCapability as OperatorCapability,
)
from src.domain.permissions import (
    OperatorRole as OperatorRole,
)
from src.gen.contracts import (
    AlertKind,
    ProductSpec,
    ReconciliationAlert,
    ScenarioId,
    SkuInventoryState,
)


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
    access_state: OperatorAccessState = Field(description="enum:OperatorAccessState")
    capabilities: list[OperatorCapability] = Field(description="list:OperatorCapability")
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


class CreateProductRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:create_catalog_product_payload"},
    )

    sku_id: str | None = Field(
        default=None,
        max_length=64,
        description="nullable; id:optional_custom_sku_identifier",
    )
    name: str = Field(min_length=1, max_length=120, description="str:product_name")
    brand: str = Field(min_length=1, max_length=64, description="str:product_brand")
    category: str = Field(min_length=1, max_length=64, description="str:taxonomy_category")
    price_clp: int = Field(ge=1, le=10_000_000, description="unit:CLP; unit_retail_price")
    unit_margin_clp: int | None = Field(
        default=None,
        ge=0,
        le=10_000_000,
        description="nullable; unit:CLP; unit_gross_margin",
    )
    shelf_capacity: int = Field(ge=1, le=500, description="unit:units; max_visible_shelf_capacity")
    initial_stock: int | None = Field(
        default=None,
        ge=0,
        le=500,
        description="nullable; unit:units; initial_shelf_stock",
    )
    backroom_stock: int | None = Field(
        default=None,
        ge=0,
        le=2000,
        description="nullable; unit:units; initial_backroom_stock",
    )
    bay_id: str = Field(min_length=1, max_length=32, description="id:shelf_bay_identifier")
    aisle: str | None = Field(
        default=None,
        max_length=64,
        description="nullable; loc:aisle_zone_label",
    )
    aisle_distance_m: float | None = Field(
        default=None,
        ge=0.0,
        le=500.0,
        description="nullable; unit:meters; distance_from_backroom",
    )
    restock_seconds: int = Field(
        default=40,
        ge=5,
        le=600,
        description="unit:seconds; nominal_service_time",
    )
    hourly_velocity: float = Field(
        default=8.0,
        ge=0.1,
        le=500.0,
        description="unit:units/hour; demand_rate",
    )
    substitute_sku_ids: list[str] = Field(
        default_factory=list,
        description="list:ProductSpec.sku_id; fallback_substitutes",
    )
    image_url: str = Field(default="", max_length=2048, description="uri:product_image_url")
    scenario_id: ScenarioId = Field(default="sim_lider", description="enum:ScenarioId")


class UpdateProductRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:update_catalog_product_payload"},
    )

    name: str = Field(min_length=1, max_length=120, description="str:product_name")
    brand: str = Field(min_length=1, max_length=64, description="str:product_brand")
    category: str = Field(min_length=1, max_length=64, description="str:taxonomy_category")
    price_clp: int = Field(ge=1, le=10_000_000, description="unit:CLP; unit_retail_price")
    unit_margin_clp: int | None = Field(
        default=None,
        ge=0,
        le=10_000_000,
        description="nullable; unit:CLP; unit_gross_margin",
    )
    shelf_capacity: int = Field(ge=1, le=500, description="unit:units; max_visible_shelf_capacity")
    bay_id: str = Field(min_length=1, max_length=32, description="id:shelf_bay_identifier")
    aisle: str | None = Field(
        default=None,
        max_length=64,
        description="nullable; loc:aisle_zone_label",
    )
    aisle_distance_m: float | None = Field(
        default=None,
        ge=0.0,
        le=500.0,
        description="nullable; unit:meters; distance_from_backroom",
    )
    restock_seconds: int = Field(
        default=40,
        ge=5,
        le=600,
        description="unit:seconds; nominal_service_time",
    )
    hourly_velocity: float = Field(
        default=8.0,
        ge=0.1,
        le=500.0,
        description="unit:units/hour; demand_rate",
    )
    substitute_sku_ids: list[str] = Field(
        default_factory=list,
        description="list:ProductSpec.sku_id; fallback_substitutes",
    )
    image_url: str = Field(default="", max_length=2048, description="uri:product_image_url")
    observed_shelf_stock: int | None = Field(
        default=None,
        ge=0,
        le=500,
        description="nullable; unit:units; target_observed_shelf_stock",
    )
    backroom_stock: int | None = Field(
        default=None,
        ge=0,
        le=2000,
        description="nullable; unit:units; target_backroom_stock",
    )
    scenario_id: ScenarioId = Field(default="sim_lider", description="enum:ScenarioId")


class ProductMutationResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:product_mutation_result"},
    )

    product: ProductSpec = Field(description="ref:ProductSpec")
    state: SkuInventoryState = Field(description="ref:SkuInventoryState")
    seq: int = Field(ge=0, description="monotonic:scenario_sequence")


class ProductDeleteResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:product_delete_result"},
    )

    sku_id: str = Field(description="id:catalog_sku_identifier")
    deleted: bool = Field(description="bool:true_if_removed")
    seq: int = Field(ge=0, description="monotonic:scenario_sequence")


class ProductImageUploadResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:product_image_upload_result"},
    )

    image_url: str = Field(description="uri:uploaded_product_image_url")
    content_type: str = Field(description="mime:verified_image_content_type")
    size_bytes: int = Field(ge=1, description="unit:bytes; uploaded_file_size")


class McpConfigResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:mcp_workspace_configuration"},
    )

    workspace_id: str = Field(description="id:workspace_identifier")
    enabled: bool = Field(description="bool:mcp_server_enabled_for_workspace")
    has_token: bool = Field(description="bool:true_when_active_token_exists")
    token_prefix: str | None = Field(
        default=None,
        description="nullable; str:redacted_token_prefix",
    )
    token_created_at_ms: int | None = Field(
        default=None,
        ge=0,
        description="nullable; epoch_ms; token_creation_timestamp",
    )
    last_used_at_ms: int | None = Field(
        default=None,
        ge=0,
        description="nullable; epoch_ms; last_authenticated_mcp_call",
    )
    total_calls: int = Field(ge=0, description="count:total_mcp_requests")
    permissions: McpPermissions = Field(description="ref:McpPermissions")
    active_tools: list[McpToolSummary] = Field(description="list:McpToolSummary")
    updated_at_ms: int = Field(ge=0, description="epoch_ms; last_mcp_config_update")


class McpTokenRotatedResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:mcp_token_rotation_result"},
    )

    token: str = Field(min_length=16, description="secret:one_time_plaintext_mcp_bearer_token")
    config: McpConfigResponse = Field(description="ref:McpConfigResponse")


class UpdateMcpConfigRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:update_mcp_config_payload"},
    )

    enabled: bool = Field(description="bool:mcp_server_enabled_for_workspace")
    permissions: McpPermissions = Field(description="ref:McpPermissions")
