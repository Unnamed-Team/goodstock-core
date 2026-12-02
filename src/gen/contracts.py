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
    "HUMAN_ADJUSTMENT",
    "PHANTOM_INJECTED",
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
]

type HumanResolutionAction = Literal["APPROVE_ADJUSTMENT", "MARK_RETURNED", "DISMISS"]

type UrgencyLevel = Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]

type WsFrameType = Literal[
    "STATE_SNAPSHOT",
    "INVENTORY_UPDATED",
    "ALERT_UPDATED",
    "SCENARIO_RESET",
    "EVENT_ACK",
]

type RescueSource = Literal["gemini_flash", "groq_fast", "deterministic_ram"]


class Vec3(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: float
    y: float
    z: float


class BackroomOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: float
    y: float
    z: float
    label: str


class CameraAnchor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    camera_id: str
    label: str
    position: Vec3
    look_at: Vec3
    reference_frame_url: str


class BayAnchor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bay_id: str
    aisle: str
    camera_id: str
    sku_ids: list[str]
    bounds_min: Vec3
    bounds_max: Vec3
    camera_focus: Vec3
    route_waypoints: list[Vec3]


class StoreAnchorsContract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scene_id: str
    spz_asset_url: str
    backroom_origin: BackroomOrigin
    cameras: list[CameraAnchor]
    bays: list[BayAnchor]


class ProductSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str
    name: str
    brand: str
    category: str
    price_clp: int
    unit_margin_clp: int
    shelf_capacity: int
    initial_stock: int
    bay_id: str
    aisle: str
    aisle_distance_m: float
    restock_seconds: int
    hourly_velocity: float
    substitute_sku_ids: list[str]
    image_slug: str


class CausalLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trigger_sku_id: str
    dependent_sku_id: str
    drop_probability: float
    rationale: str


class CatalogContract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    store_id: str
    store_name: str
    currency: str
    reconciliation_window_seconds: int
    low_confidence_threshold: float
    products: list[ProductSpec]
    causal_links: list[CausalLink]


class SkuInventoryState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId
    sku_id: str
    erp_stock: int = Field(ge=0)
    accounting_stock: int = Field(ge=0)
    observed_shelf_stock: int = Field(ge=0)
    pending_removals: int = Field(ge=0)
    active_reservations: int = Field(ge=0)
    available_online: int = Field(ge=0)
    estimated_cart_stock: float = Field(ge=0.0)
    stockout_probability: float = Field(ge=0.0, le=1.0)
    updated_at_ms: int


class RestockTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    scenario_id: ScenarioId
    sku_id: str
    product_name: str
    bay_id: str
    aisle: str
    camera_id: str
    priority_rank: int
    urgency: UrgencyLevel
    units_to_restock: int
    observed_shelf_stock: int
    estimated_cart_stock: float
    stockout_probability: float
    direct_loss_clp: int
    cascade_loss_clp: int
    total_cbar_clp: int
    affected_companion_skus: list[str]
    aisle_distance_m: float
    transport_weight: float


class ReconciliationAlert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alert_id: str
    scenario_id: ScenarioId
    sku_id: str
    product_name: str
    bay_id: str
    alert_kind: AlertKind
    status: AlertStatus
    quantity: int
    confidence: float
    message: str
    created_at_ms: int
    resolved_at_ms: int | None = None
    resolution_note: str | None = None


class ABMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId
    erp_blind_stockouts: int
    erp_lost_revenue_clp: int
    goodstock_rescued_sales: int
    goodstock_rescued_revenue_clp: int
    prevented_online_oversells: int
    completed_restocks: int
    engine_latency_ms: float


class RescueOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    original_sku_id: str
    substitute_sku_id: str
    substitute_name: str
    original_price_clp: int
    discounted_price_clp: int
    discount_pct: int
    reason: str
    source: RescueSource
    latency_ms: float


class StoreEventPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    scenario_id: ScenarioId
    sku_id: str
    event_type: EventType
    quantity: int = Field(ge=1)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    camera_id: str | None = None
    reservation_id: str | None = None
    timestamp_ms: int | None = None


class CartLineItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str
    quantity: int = Field(ge=1)


class CheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId
    items: list[CartLineItem]


class CheckoutLineResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str
    requested_qty: int
    reserved_qty: int
    status: Literal["RESERVED", "RESCUE_OFFERED", "OUT_OF_STOCK"]
    rescue_offer: RescueOffer | None = None


class CheckoutResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str
    scenario_id: ScenarioId
    approved: bool
    results: list[CheckoutLineResult]
    inventory_seq: int


class AcceptSubstituteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId
    order_id: str
    original_sku_id: str
    substitute_sku_id: str
    quantity: int = Field(ge=1)
    discounted_price_clp: int = Field(ge=0)


class AlertReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId
    action: HumanResolutionAction
    note: str = ""


class RestockCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId
    quantity: int | None = None


class WsInboundTelemetry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["INGEST_EVENT", "PING", "REQUEST_SNAPSHOT"]
    scenario_id: ScenarioId
    last_seq: int = 0
    event: StoreEventPayload | None = None


class WsEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    frame_type: WsFrameType
    scenario_id: ScenarioId
    seq: int
    sent_at_ms: int
    inventory: list[SkuInventoryState]
    tasks: list[RestockTask]
    alerts: list[ReconciliationAlert]
    metrics: ABMetrics
    ack_event_id: str | None = None
