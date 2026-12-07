from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type ScenarioId = Literal["sim_lider", "live_camera"]

type EventType = Literal[
    "SHELF_REMOVAL",
    "SHELF_RETURN",
    "POS_SALE",
    "ORDER_RESERVED",
    "ORDER_DELIVERED",
    "ORDER_CANCELLED",
    "RESTOCK_COMPLETED",
    "SHELF_REPLENISH",
    "HUMAN_ADJUSTMENT",
    "PHANTOM_INJECTED",
    "ITEM_MISPLACED",
    "MISPLACED_RECOVERED",
]

type AlertStatus = Literal[
    "PENDING_REVIEW",
    "APPROVED_ADJUSTMENT",
    "RETURNED_TO_SHELF",
    "DISMISSED",
]

type AlertKind = Literal[
    "UNRECONCILED_REMOVAL_WINDOW",
    "LOW_CONFIDENCE_VISION",
    "PHANTOM_STOCK_DETECTED",
    "MISPLACED_STOCK_DETECTED",
]

type HumanResolutionAction = Literal["APPROVE_ADJUSTMENT", "MARK_RETURNED", "DISMISS"]

type UrgencyLevel = Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]

type WsFrameType = Literal[
    "STATE_SNAPSHOT",
    "INVENTORY_UPDATED",
    "ALERT_UPDATED",
    "CATALOG_UPDATED",
    "SCENARIO_RESET",
    "EVENT_ACK",
]

type RescueSource = Literal["gemini_flash", "groq_fast", "deterministic_ram"]

type AssignmentStatus = Literal["IDLE", "DISPATCHED", "RESTOCKING"]


class Vec3(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:Vec3"},
    )

    x: float = Field(description="axis:X; unit:meters")
    y: float = Field(description="axis:Y; unit:meters")
    z: float = Field(description="axis:Z; unit:meters")


class BackroomOrigin(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:BackroomOrigin"},
    )

    x: float = Field(description="axis:X; unit:meters")
    y: float = Field(description="axis:Y; unit:meters")
    z: float = Field(description="axis:Z; unit:meters")
    label: str = Field(description="token:display_label")


class CameraAnchor(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:CameraAnchor"},
    )

    camera_id: str = Field(description="id:camera_sensor_id")
    label: str = Field(description="token:display_label")
    position: Vec3 = Field(description="ref:Vec3; world_coordinates")
    look_at: Vec3 = Field(description="ref:Vec3; target_coordinates")
    reference_frame_url: str = Field(description="uri:camera_reference_frame")


class BayAnchor(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:BayAnchor"},
    )

    bay_id: str = Field(description="id:shelf_bay_identifier")
    aisle: str = Field(description="loc:aisle_zone_label")
    camera_id: str = Field(description="id:camera_sensor_id")
    sku_ids: list[str] = Field(description="list:ProductSpec.sku_id")
    bounds_min: Vec3 = Field(description="ref:Vec3; aabb_min")
    bounds_max: Vec3 = Field(description="ref:Vec3; aabb_max")
    camera_focus: Vec3 = Field(description="ref:Vec3; bay_focus_point")
    route_waypoints: list[Vec3] = Field(description="list:Vec3; backroom_to_bay_path")


class StoreAnchorsContract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:StoreAnchorsContract"},
    )

    scene_id: str = Field(description="id:3d_scene_identifier")
    spz_asset_url: str = Field(description="uri:scene_asset_endpoint")
    backroom_origin: BackroomOrigin = Field(description="ref:BackroomOrigin; 3d_spawn_anchor")
    cameras: list[CameraAnchor] = Field(description="list:CameraAnchor")
    bays: list[BayAnchor] = Field(description="list:BayAnchor")


class ProductSpec(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:ProductSpec"},
    )

    sku_id: str = Field(description="id:catalog_sku_identifier")
    name: str = Field(description="str:product_name")
    brand: str = Field(description="str:product_brand")
    category: str = Field(description="str:taxonomy_category")
    price_clp: int = Field(description="unit:CLP; unit_retail_price")
    unit_margin_clp: int = Field(description="unit:CLP; unit_gross_margin")
    shelf_capacity: int = Field(description="unit:units; max_visible_shelf_capacity")
    initial_stock: int = Field(description="unit:units; initial_seed_stock")
    bay_id: str = Field(description="id:shelf_bay_identifier")
    aisle: str = Field(description="loc:aisle_zone_label")
    aisle_distance_m: float = Field(description="unit:meters; distance_from_backroom")
    restock_seconds: int = Field(description="unit:seconds; nominal_service_time")
    hourly_velocity: float = Field(description="unit:units/hour; demand_rate")
    substitute_sku_ids: list[str] = Field(
        description="list:ProductSpec.sku_id; fallback_substitutes",
    )
    image_slug: str = Field(description="slug:asset_identifier")
    image_url: str = Field(default="", description="uri:product_image_url")


class CausalLink(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:CausalLink"},
    )

    trigger_sku_id: str = Field(description="ref:ProductSpec.sku_id; causal_trigger")
    dependent_sku_id: str = Field(description="ref:ProductSpec.sku_id; causal_dependent")
    drop_probability: float = Field(description="prob:[0.0,1.0]; conditional_basket_drop")
    rationale: str = Field(description="str:causal_rule_rationale")


class CatalogContract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:CatalogContract"},
    )

    store_id: str = Field(description="id:store_identifier")
    store_name: str = Field(description="str:store_display_name")
    currency: str = Field(description="iso4217:CLP")
    reconciliation_window_seconds: int = Field(
        description="unit:seconds; removal_expiration_window",
    )
    low_confidence_threshold: float = Field(description="prob:[0.0,1.0]; vision_review_cutoff")
    products: list[ProductSpec] = Field(description="list:ProductSpec")
    causal_links: list[CausalLink] = Field(description="list:CausalLink")


class SkuInventoryState(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:SkuInventoryState"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    sku_id: str = Field(description="id:catalog_sku_identifier")
    erp_stock: int = Field(ge=0, description="unit:units; erp_ledger_stock")
    accounting_stock: int = Field(ge=0, description="unit:units; internal_accounting_stock")
    observed_shelf_stock: int = Field(ge=0, description="unit:units; vision_observed_shelf_stock")
    pending_removals: int = Field(ge=0, description="unit:units; unpurchased_cart_units")
    active_cart_qty: int = Field(
        default=0,
        ge=0,
        description="unit:units; active_shopper_cart_units",
    )
    misplaced_qty: int = Field(
        default=0,
        ge=0,
        description="unit:units; dispersed_wrong_location_units",
    )
    backroom_stock: int = Field(default=0, ge=0, description="unit:units; backroom_reserve_stock")
    active_reservations: int = Field(ge=0, description="unit:units; ecommerce_reserved_stock")
    available_online: int = Field(ge=0, description="unit:units; online_sellable_stock")
    estimated_cart_stock: float = Field(
        ge=0.0,
        description="unit:units; particle_filter_cart_estimate",
    )
    stockout_probability: float = Field(ge=0.0, le=1.0, description="prob:[0.0,1.0]; stockout_risk")
    updated_at_ms: int = Field(description="epoch_ms; last_state_update")


class RestockTask(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:RestockTask"},
    )

    task_id: str = Field(description="id:task_identifier")
    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    sku_id: str = Field(description="id:catalog_sku_identifier")
    product_name: str = Field(description="str:product_display_name")
    bay_id: str = Field(description="id:shelf_bay_identifier")
    aisle: str = Field(description="loc:aisle_zone_label")
    camera_id: str = Field(description="id:camera_sensor_id")
    priority_rank: int = Field(description="rank:1_based_urgency_order")
    urgency: UrgencyLevel = Field(description="enum:UrgencyLevel")
    units_to_restock: int = Field(description="unit:units; capped_missing_shelf_units")
    observed_shelf_stock: int = Field(description="unit:units; vision_observed_shelf_stock")
    shelf_capacity: int = Field(description="unit:units; max_visible_shelf_capacity")
    backroom_stock: int = Field(default=0, description="unit:units; backroom_reserve_stock")
    pending_removals: int = Field(default=0, description="unit:units; unpurchased_cart_units")
    active_cart_qty: int = Field(default=0, description="unit:units; active_shopper_cart_units")
    misplaced_qty: int = Field(default=0, description="unit:units; dispersed_wrong_location_units")
    store_total_stock: int = Field(
        default=0,
        description="unit:units; invariant:shelf+pending+backroom",
    )
    assignment_status: AssignmentStatus = Field(default="IDLE", description="enum:AssignmentStatus")
    dispatched_at_ms: int | None = Field(
        default=None,
        description="nullable; epoch_ms; worker_dispatch_timestamp",
    )
    estimated_cart_stock: float = Field(description="unit:units; particle_filter_cart_estimate")
    stockout_probability: float = Field(description="prob:[0.0,1.0]; stockout_risk")
    direct_loss_clp: int = Field(description="unit:CLP; direct_stockout_risk_loss")
    cascade_loss_clp: int = Field(description="unit:CLP; dependent_basket_cascade_loss")
    total_cbar_clp: int = Field(description="unit:CLP; direct+cascade_risk_loss")
    affected_companion_skus: list[str] = Field(description="list:ProductSpec.sku_id")
    aisle_distance_m: float = Field(description="unit:meters; distance_from_backroom")
    transport_weight: float = Field(description="weight:[0.0,1.0]; sinkhorn_allocation_share")


class ReconciliationAlert(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:ReconciliationAlert"},
    )

    alert_id: str = Field(description="id:reconciliation_alert_identifier")
    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    sku_id: str = Field(description="id:catalog_sku_identifier")
    product_name: str = Field(description="str:product_display_name")
    bay_id: str = Field(description="id:shelf_bay_identifier")
    alert_kind: AlertKind = Field(description="enum:AlertKind")
    status: AlertStatus = Field(description="enum:status_code")
    quantity: int = Field(description="unit:units; event_or_line_quantity")
    confidence: float = Field(description="prob:[0.0,1.0]; detection_confidence")
    message: str = Field(description="str:operational_message")
    created_at_ms: int = Field(description="epoch_ms; created_timestamp")
    resolved_at_ms: int | None = Field(
        default=None,
        description="nullable; epoch_ms; resolved_timestamp",
    )
    resolution_note: str | None = Field(default=None, description="nullable; str:reviewer_note")


class ABMetrics(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:ABMetrics"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    erp_blind_stockouts: int = Field(description="count:blind_stockout_incidents")
    erp_lost_revenue_clp: int = Field(description="unit:CLP; unprevented_erp_loss")
    goodstock_rescued_sales: int = Field(description="count:rescued_checkouts")
    goodstock_rescued_revenue_clp: int = Field(description="unit:CLP; preserved_revenue")
    prevented_online_oversells: int = Field(description="count:blocked_oversells")
    completed_restocks: int = Field(description="count:full_shelf_replenishments")
    engine_latency_ms: float = Field(description="unit:ms; optimizer_tick_latency")


class RescueOffer(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:RescueOffer"},
    )

    original_sku_id: str = Field(description="ref:ProductSpec.sku_id; out_of_stock_sku")
    substitute_sku_id: str = Field(description="ref:ProductSpec.sku_id; proposed_substitute")
    substitute_name: str = Field(description="str:substitute_display_name")
    original_price_clp: int = Field(description="unit:CLP; original_unit_price")
    discounted_price_clp: int = Field(description="unit:CLP; discounted_unit_price")
    discount_pct: int = Field(description="unit:percent; discount_rate")
    reason: str = Field(description="str:recommendation_reason")
    source: RescueSource = Field(description="enum:RescueSource")
    latency_ms: float = Field(description="unit:ms; rescue_agent_latency")


class StoreEventPayload(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:StoreEventPayload"},
    )

    event_id: str = Field(description="id:idempotent_event_key")
    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    sku_id: str = Field(description="id:catalog_sku_identifier")
    event_type: EventType = Field(description="enum:EventType")
    quantity: int = Field(ge=1, description="unit:units; event_or_line_quantity")
    confidence: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="prob:[0.0,1.0]; detection_confidence",
    )
    camera_id: str | None = Field(default=None, description="id:camera_sensor_id")
    reservation_id: str | None = Field(
        default=None,
        description="nullable; id:order_reservation_key",
    )
    cart_id: str | None = Field(default=None, description="nullable; id:shopper_cart_identifier")
    drop_id: str | None = Field(default=None, description="nullable; id:misplaced_drop_identifier")
    found_zone_id: str | None = Field(
        default=None,
        description="nullable; id:misplaced_zone_identifier",
    )
    found_label: str | None = Field(default=None, description="nullable; str:misplaced_zone_label")
    position: Vec3 | None = Field(default=None, description="ref:Vec3; world_coordinates")
    timestamp_ms: int | None = Field(
        default=None,
        description="nullable; epoch_ms; client_event_timestamp",
    )


class CartLineItem(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:CartLineItem"},
    )

    sku_id: str = Field(description="id:catalog_sku_identifier")
    quantity: int = Field(ge=1, description="unit:units; event_or_line_quantity")


class CheckoutRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:CheckoutRequest"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    items: list[CartLineItem] = Field(description="list:CartLineItem")


class CheckoutLineResult(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:CheckoutLineResult"},
    )

    sku_id: str = Field(description="id:catalog_sku_identifier")
    requested_qty: int = Field(description="unit:units; requested_line_qty")
    reserved_qty: int = Field(description="unit:units; reserved_line_qty")
    status: Literal["RESERVED", "RESCUE_OFFERED", "OUT_OF_STOCK"] = Field(
        description="enum:status_code",
    )
    rescue_offer: RescueOffer | None = Field(default=None, description="nullable; ref:RescueOffer")


class CheckoutResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:CheckoutResponse"},
    )

    order_id: str = Field(description="id:order_identifier")
    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    approved: bool = Field(description="bool:all_items_reserved")
    results: list[CheckoutLineResult] = Field(description="list:CheckoutLineResult")
    inventory_seq: int = Field(description="monotonic:scenario_sequence")


class AcceptSubstituteRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:AcceptSubstituteRequest"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    order_id: str = Field(description="id:order_identifier")
    original_sku_id: str = Field(description="ref:ProductSpec.sku_id; out_of_stock_sku")
    substitute_sku_id: str = Field(description="ref:ProductSpec.sku_id; proposed_substitute")
    quantity: int = Field(ge=1, description="unit:units; event_or_line_quantity")
    discounted_price_clp: int = Field(ge=0, description="unit:CLP; discounted_unit_price")


class AlertReviewRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:AlertReviewRequest"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    action: HumanResolutionAction = Field(description="enum:HumanResolutionAction")
    note: str = Field(default="", description="str:resolution_note")


class RestockDispatchRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:RestockDispatchRequest"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")


class RestockDispatchResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:RestockDispatchResponse"},
    )

    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    sku_id: str = Field(description="id:catalog_sku_identifier")
    assignment_status: AssignmentStatus = Field(description="enum:AssignmentStatus")
    seq: int = Field(description="monotonic:scenario_sequence")


class WsInboundTelemetry(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:WsInboundTelemetry"},
    )

    kind: Literal["INGEST_EVENT", "PING", "REQUEST_SNAPSHOT"] = Field(
        description="enum:ws_inbound_command",
    )
    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    last_seq: int = Field(default=0, description="monotonic:client_last_seen_seq")
    event: StoreEventPayload | None = Field(
        default=None,
        description="nullable; ref:StoreEventPayload",
    )


class ActiveShopperCart(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:ActiveShopperCart"},
    )

    cart_id: str = Field(description="nullable; id:shopper_cart_identifier")
    shopper_slot: int = Field(ge=0, description="index:shopper_agent_slot")
    phase: Literal["BROWSING", "PICKING", "DROPPING_MISPLACED", "CHECKOUT"] = Field(
        description="enum:shopper_lifecycle_phase",
    )
    max_capacity: int = Field(ge=1, description="unit:units; cart_unit_limit")
    total_units: int = Field(ge=0, description="unit:units; current_cart_unit_count")
    items: list[CartLineItem] = Field(description="list:CartLineItem")
    target_sku_id: str | None = Field(default=None, description="nullable; ref:ProductSpec.sku_id")
    target_position: Vec3 | None = Field(
        default=None,
        description="nullable; ref:Vec3; navigation_target",
    )


class MisplacedItem(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:MisplacedItem"},
    )

    drop_id: str = Field(description="nullable; id:misplaced_drop_identifier")
    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    sku_id: str = Field(description="id:catalog_sku_identifier")
    product_name: str = Field(description="str:product_display_name")
    home_bay_id: str = Field(description="id:shelf_bay_identifier")
    found_zone_id: str = Field(description="nullable; id:misplaced_zone_identifier")
    found_label: str = Field(description="nullable; str:misplaced_zone_label")
    position: Vec3 = Field(description="ref:Vec3; world_coordinates")
    quantity: int = Field(ge=1, description="unit:units; event_or_line_quantity")
    status: Literal["MISPLACED", "RETRIEVAL_DISPATCHED", "RECOVERED"] = Field(
        description="enum:status_code",
    )
    created_at_ms: int = Field(description="epoch_ms; created_timestamp")


class WsEnvelope(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "contract:WsEnvelope"},
    )

    frame_type: WsFrameType = Field(description="enum:WsFrameType")
    scenario_id: ScenarioId = Field(description="enum:ScenarioId")
    seq: int = Field(description="monotonic:scenario_sequence")
    sent_at_ms: int = Field(description="epoch_ms; server_emit_timestamp")
    inventory: list[SkuInventoryState] = Field(description="list:SkuInventoryState")
    tasks: list[RestockTask] = Field(description="list:RestockTask")
    alerts: list[ReconciliationAlert] = Field(description="list:ReconciliationAlert")
    active_carts: list[ActiveShopperCart] = Field(description="list:ActiveShopperCart")
    misplaced_items: list[MisplacedItem] = Field(description="list:MisplacedItem")
    metrics: ABMetrics = Field(description="ref:ABMetrics")
    ack_event_id: str | None = Field(default=None, description="nullable; id:acknowledged_event_id")
