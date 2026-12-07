import json
from typing import Literal, cast

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    Index,
    Integer,
    Text,
    desc,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from src.domain.mcp_policy import (
    McpPermissions,
    default_mcp_permissions,
    summarize_active_mcp_tools,
)
from src.domain.permissions import (
    OperatorRole,
    resolve_access_state,
    resolve_capabilities,
)
from src.domain.schemas import (
    McpConfigResponse,
    MetricsHistoryPoint,
    OperatorSession,
    StoreSettings,
)
from src.gen.contracts import (
    ABMetrics,
    AlertKind,
    AlertStatus,
    AssignmentStatus,
    MisplacedItem,
    ProductSpec,
    ReconciliationAlert,
    ScenarioId,
    SkuInventoryState,
    Vec3,
)


class Base(DeclarativeBase):
    pass


class WorkspaceRow(Base):
    __tablename__ = "workspaces"
    __table_args__ = (
        Index("idx_workspaces_expires", "expires_at_ms"),
    )

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    created_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    last_seen_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)


class ProductRow(Base):
    __tablename__ = "products"
    __table_args__ = (
        Index("idx_products_workspace_updated", "workspace_id", "updated_at_ms"),
    )

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    sku_id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    brand: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(Text, nullable=False)
    price_clp: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_margin_clp: Mapped[int] = mapped_column(Integer, nullable=False)
    shelf_capacity: Mapped[int] = mapped_column(Integer, nullable=False)
    initial_stock: Mapped[int] = mapped_column(Integer, nullable=False)
    bay_id: Mapped[str] = mapped_column(Text, nullable=False)
    aisle: Mapped[str] = mapped_column(Text, nullable=False)
    aisle_distance_m: Mapped[float] = mapped_column(Float, nullable=False)
    restock_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    hourly_velocity: Mapped[float] = mapped_column(Float, nullable=False)
    substitute_sku_ids_json: Mapped[str] = mapped_column(Text, nullable=False)
    image_slug: Mapped[str] = mapped_column(Text, nullable=False)
    image_url: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    def to_contract(self) -> ProductSpec:
        raw_subs: object = json.loads(self.substitute_sku_ids_json)
        subs = [str(item) for item in raw_subs] if isinstance(raw_subs, list) else []
        return ProductSpec(
            sku_id=self.sku_id,
            name=self.name,
            brand=self.brand,
            category=self.category,
            price_clp=self.price_clp,
            unit_margin_clp=self.unit_margin_clp,
            shelf_capacity=self.shelf_capacity,
            initial_stock=self.initial_stock,
            bay_id=self.bay_id,
            aisle=self.aisle,
            aisle_distance_m=self.aisle_distance_m,
            restock_seconds=self.restock_seconds,
            hourly_velocity=self.hourly_velocity,
            substitute_sku_ids=subs,
            image_slug=self.image_slug,
            image_url=self.image_url,
        )


class ScenarioSeqRow(Base):
    __tablename__ = "scenario_seq"

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scenario_id: Mapped[str] = mapped_column(Text, primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))


class InventoryStateRow(Base):
    __tablename__ = "inventory_state"
    __table_args__ = (
        CheckConstraint("erp_stock >= 0", name="ck_inv_erp_stock_nonneg"),
        CheckConstraint("accounting_stock >= 0", name="ck_inv_accounting_stock_nonneg"),
        CheckConstraint("observed_shelf_stock >= 0", name="ck_inv_observed_shelf_nonneg"),
        CheckConstraint("pending_removals >= 0", name="ck_inv_pending_removals_nonneg"),
        CheckConstraint("active_cart_qty >= 0", name="ck_inv_active_cart_nonneg"),
        CheckConstraint("misplaced_qty >= 0", name="ck_inv_misplaced_nonneg"),
        CheckConstraint("backroom_stock >= 0", name="ck_inv_backroom_nonneg"),
        CheckConstraint("active_reservations >= 0", name="ck_inv_active_res_nonneg"),
        CheckConstraint("available_online >= 0", name="ck_inv_available_online_nonneg"),
    )

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scenario_id: Mapped[str] = mapped_column(Text, primary_key=True)
    sku_id: Mapped[str] = mapped_column(Text, primary_key=True)
    erp_stock: Mapped[int] = mapped_column(Integer, nullable=False)
    accounting_stock: Mapped[int] = mapped_column(Integer, nullable=False)
    observed_shelf_stock: Mapped[int] = mapped_column(Integer, nullable=False)
    pending_removals: Mapped[int] = mapped_column(Integer, nullable=False)
    active_cart_qty: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    misplaced_qty: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    backroom_stock: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    active_reservations: Mapped[int] = mapped_column(Integer, nullable=False)
    available_online: Mapped[int] = mapped_column(Integer, nullable=False)
    estimated_cart_stock: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        server_default=text("0.0"),
    )
    stockout_probability: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        server_default=text("0.0"),
    )
    updated_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    def to_contract(self) -> SkuInventoryState:
        return SkuInventoryState(
            scenario_id=cast("ScenarioId", self.scenario_id),
            sku_id=self.sku_id,
            erp_stock=self.erp_stock,
            accounting_stock=self.accounting_stock,
            observed_shelf_stock=self.observed_shelf_stock,
            pending_removals=self.pending_removals,
            active_cart_qty=self.active_cart_qty,
            misplaced_qty=self.misplaced_qty,
            backroom_stock=self.backroom_stock,
            active_reservations=self.active_reservations,
            available_online=self.available_online,
            estimated_cart_stock=self.estimated_cart_stock,
            stockout_probability=self.stockout_probability,
            updated_at_ms=self.updated_at_ms,
        )


class ProcessedEventRow(Base):
    __tablename__ = "processed_events"
    __table_args__ = (
        Index("idx_processed_events_ws_scenario", "workspace_id", "scenario_id"),
    )

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scenario_id: Mapped[str] = mapped_column(Text, nullable=False)
    sku_id: Mapped[str] = mapped_column(Text, nullable=False)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    response_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)


class PendingRemovalLotRow(Base):
    __tablename__ = "pending_removal_lots"
    __table_args__ = (
        CheckConstraint("remaining_qty >= 0", name="ck_lots_remaining_qty_nonneg"),
        Index("idx_pending_lots_fifo", "workspace_id", "scenario_id", "sku_id", "created_at_ms"),
    )

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    lot_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scenario_id: Mapped[str] = mapped_column(Text, nullable=False)
    sku_id: Mapped[str] = mapped_column(Text, nullable=False)
    remaining_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    created_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    alerted: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    cart_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    lot_state: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'IN_CART'"))


class MisplacedItemRow(Base):
    __tablename__ = "misplaced_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_misplaced_quantity_pos"),
        Index(
            "idx_misplaced_scenario_status",
            "workspace_id",
            "scenario_id",
            "status",
            "created_at_ms",
        ),
    )

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    drop_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scenario_id: Mapped[str] = mapped_column(Text, nullable=False)
    sku_id: Mapped[str] = mapped_column(Text, nullable=False)
    product_name: Mapped[str] = mapped_column(Text, nullable=False)
    home_bay_id: Mapped[str] = mapped_column(Text, nullable=False)
    found_zone_id: Mapped[str] = mapped_column(Text, nullable=False)
    found_label: Mapped[str] = mapped_column(Text, nullable=False)
    pos_x: Mapped[float] = mapped_column(Float, nullable=False)
    pos_y: Mapped[float] = mapped_column(Float, nullable=False, server_default=text("0.0"))
    pos_z: Mapped[float] = mapped_column(Float, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    recovered_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    def to_contract(self) -> MisplacedItem:
        misplaced_status: Literal["MISPLACED", "RETRIEVAL_DISPATCHED", "RECOVERED"] = (
            "RETRIEVAL_DISPATCHED"
            if self.status == "RETRIEVAL_DISPATCHED"
            else ("RECOVERED" if self.status == "RECOVERED" else "MISPLACED")
        )
        return MisplacedItem(
            drop_id=self.drop_id,
            scenario_id=cast("ScenarioId", self.scenario_id),
            sku_id=self.sku_id,
            product_name=self.product_name,
            home_bay_id=self.home_bay_id,
            found_zone_id=self.found_zone_id,
            found_label=self.found_label,
            position=Vec3(x=self.pos_x, y=self.pos_y, z=self.pos_z),
            quantity=self.quantity,
            status=misplaced_status,
            created_at_ms=self.created_at_ms,
        )


class AlertRow(Base):
    __tablename__ = "alerts"
    __table_args__ = (
        Index("idx_alerts_scenario_created", "workspace_id", "scenario_id", desc("created_at_ms")),
    )

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    alert_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scenario_id: Mapped[str] = mapped_column(Text, nullable=False)
    sku_id: Mapped[str] = mapped_column(Text, nullable=False)
    product_name: Mapped[str] = mapped_column(Text, nullable=False)
    bay_id: Mapped[str] = mapped_column(Text, nullable=False)
    alert_kind: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    resolved_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    def to_contract(self) -> ReconciliationAlert:
        return ReconciliationAlert(
            alert_id=self.alert_id,
            scenario_id=cast("ScenarioId", self.scenario_id),
            sku_id=self.sku_id,
            product_name=self.product_name,
            bay_id=self.bay_id,
            alert_kind=cast("AlertKind", self.alert_kind),
            status=cast("AlertStatus", self.status),
            quantity=self.quantity,
            confidence=self.confidence,
            message=self.message,
            created_at_ms=self.created_at_ms,
            resolved_at_ms=self.resolved_at_ms,
            resolution_note=self.resolution_note,
        )


class AbMetricsRow(Base):
    __tablename__ = "ab_metrics"

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scenario_id: Mapped[str] = mapped_column(Text, primary_key=True)
    erp_blind_stockouts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    erp_lost_revenue_clp: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    goodstock_rescued_sales: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    goodstock_rescued_revenue_clp: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    prevented_online_oversells: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    completed_restocks: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    engine_latency_ms: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        server_default=text("0.0"),
    )

    def to_contract(self) -> ABMetrics:
        return ABMetrics(
            scenario_id=cast("ScenarioId", self.scenario_id),
            erp_blind_stockouts=self.erp_blind_stockouts,
            erp_lost_revenue_clp=self.erp_lost_revenue_clp,
            goodstock_rescued_sales=self.goodstock_rescued_sales,
            goodstock_rescued_revenue_clp=self.goodstock_rescued_revenue_clp,
            prevented_online_oversells=self.prevented_online_oversells,
            completed_restocks=self.completed_restocks,
            engine_latency_ms=self.engine_latency_ms,
        )


class RestockAssignmentRow(Base):
    __tablename__ = "restock_assignments"

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scenario_id: Mapped[str] = mapped_column(Text, primary_key=True)
    sku_id: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    dispatched_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    def to_status(self) -> AssignmentStatus:
        if self.status == "DISPATCHED":
            return "DISPATCHED"
        if self.status == "RESTOCKING":
            return "RESTOCKING"
        return "IDLE"


class StoreSettingsRow(Base):
    __tablename__ = "store_settings"

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    scenario_id: Mapped[str] = mapped_column(Text, primary_key=True)
    reconciliation_window_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    low_confidence_threshold: Mapped[float] = mapped_column(Float, nullable=False)
    shopper_sim_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("0"),
    )
    updated_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    def to_schema(self) -> StoreSettings:
        return StoreSettings(
            scenario_id=cast("ScenarioId", self.scenario_id),
            reconciliation_window_seconds=self.reconciliation_window_seconds,
            low_confidence_threshold=self.low_confidence_threshold,
            shopper_sim_enabled=bool(self.shopper_sim_enabled),
            updated_at_ms=self.updated_at_ms,
        )


class MetricsHistoryRow(Base):
    __tablename__ = "metrics_history"
    __table_args__ = (
        Index("idx_metrics_history_scenario_id", "workspace_id", "scenario_id", desc("id")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(Text, nullable=False)
    scenario_id: Mapped[str] = mapped_column(Text, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    ts_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    erp_blind_stockouts: Mapped[int] = mapped_column(Integer, nullable=False)
    erp_lost_revenue_clp: Mapped[int] = mapped_column(Integer, nullable=False)
    goodstock_rescued_revenue_clp: Mapped[int] = mapped_column(Integer, nullable=False)
    completed_restocks: Mapped[int] = mapped_column(Integer, nullable=False)
    total_cbar_clp: Mapped[int] = mapped_column(Integer, nullable=False)

    def to_schema(self) -> MetricsHistoryPoint:
        return MetricsHistoryPoint(
            scenario_id=cast("ScenarioId", self.scenario_id),
            seq=self.seq,
            ts_ms=self.ts_ms,
            erp_blind_stockouts=self.erp_blind_stockouts,
            erp_lost_revenue_clp=self.erp_lost_revenue_clp,
            goodstock_rescued_revenue_clp=self.goodstock_rescued_revenue_clp,
            completed_restocks=self.completed_restocks,
            total_cbar_clp=self.total_cbar_clp,
        )


class OperatorSessionRow(Base):
    __tablename__ = "operator_sessions"
    __table_args__ = (
        CheckConstraint("role IN ('SUPERVISOR', 'RESTOCKER')", name="ck_operator_sessions_role"),
    )

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    session_id: Mapped[str] = mapped_column(Text, primary_key=True)
    operator_name: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    store_name: Mapped[str] = mapped_column(Text, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("1"))
    updated_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    def to_schema(self) -> OperatorSession:
        role: OperatorRole = "RESTOCKER" if self.role == "RESTOCKER" else "SUPERVISOR"
        active = bool(self.active)
        return OperatorSession(
            session_id=self.session_id,
            operator_name=self.operator_name,
            role=role,
            store_name=self.store_name,
            active=active,
            access_state=resolve_access_state(role, active),
            capabilities=resolve_capabilities(role, active),
            updated_at_ms=self.updated_at_ms,
        )


class McpWorkspaceConfigRow(Base):
    __tablename__ = "mcp_workspace_configs"
    __table_args__ = (
        Index(
            "idx_mcp_configs_token_hash",
            "token_hash",
            unique=True,
            sqlite_where=text("token_hash IS NOT NULL"),
        ),
    )

    workspace_id: Mapped[str] = mapped_column(Text, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("1"))
    token_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_prefix: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_created_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_used_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_calls: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    permissions_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    def to_schema(self) -> McpConfigResponse:
        try:
            permissions = McpPermissions.model_validate_json(self.permissions_json)
        except ValueError:
            permissions = default_mcp_permissions()
        return McpConfigResponse(
            workspace_id=self.workspace_id,
            enabled=bool(self.enabled),
            has_token=self.token_hash is not None,
            token_prefix=self.token_prefix,
            token_created_at_ms=self.token_created_at_ms,
            last_used_at_ms=self.last_used_at_ms,
            total_calls=self.total_calls,
            permissions=permissions,
            active_tools=summarize_active_mcp_tools(permissions),
            updated_at_ms=self.updated_at_ms,
        )
