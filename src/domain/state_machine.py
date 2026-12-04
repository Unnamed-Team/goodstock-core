from typing import assert_never

from pydantic import BaseModel, ConfigDict

from src.domain.exceptions import (
    AlertAlreadyResolvedError,
    InsufficientOnlineStockError,
    InvalidStateTransitionError,
)
from src.domain.schemas import PendingAlertSpec
from src.gen.contracts import (
    AlertStatus,
    HumanResolutionAction,
    ProductSpec,
    ReconciliationAlert,
    ScenarioId,
    SkuInventoryState,
    StoreEventPayload,
)


class TransitionOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    next_state: SkuInventoryState
    matched_pending_removals: int = 0
    new_pending_removal_qty: int = 0
    alert_spec: PendingAlertSpec | None = None
    erp_blind_stockout_delta: int = 0
    prevented_oversell_delta: int = 0


DEFAULT_ONLINE_SAFETY_BUFFER = 2


def compute_available_online(
    accounting_stock: int,
    observed_shelf_stock: int,
    pending_removals: int,
    active_reservations: int,
    backroom_stock: int = 0,
    safety_buffer: int = DEFAULT_ONLINE_SAFETY_BUFFER,
) -> int:
    effective_shelf = min(observed_shelf_stock, max(0, accounting_stock - pending_removals))
    total_free_physical = effective_shelf + max(0, backroom_stock)
    applied_buffer = safety_buffer if total_free_physical > safety_buffer else 0
    return max(0, total_free_physical - active_reservations - applied_buffer)


def _resolve_stockout_probability(
    previous_shelf_stock: int,
    next_shelf_stock: int,
    previous_probability: float,
) -> float:
    if next_shelf_stock == 0:
        return 1.0
    if previous_shelf_stock == 0:
        return 0.0
    return min(1.0, max(0.0, previous_probability))


def build_initial_inventory_state(
    scenario_id: ScenarioId,
    product: ProductSpec,
    now_ms: int,
) -> SkuInventoryState:
    initial_accounting = max(0, product.initial_stock)
    initial_shelf = min(max(0, product.shelf_capacity), initial_accounting)
    initial_backroom = max(0, product.shelf_capacity * 2)
    available = compute_available_online(
        accounting_stock=initial_accounting,
        observed_shelf_stock=initial_shelf,
        pending_removals=0,
        active_reservations=0,
        backroom_stock=initial_backroom,
    )
    return SkuInventoryState(
        scenario_id=scenario_id,
        sku_id=product.sku_id,
        erp_stock=initial_accounting,
        accounting_stock=initial_accounting,
        observed_shelf_stock=initial_shelf,
        pending_removals=0,
        active_cart_qty=0,
        misplaced_qty=0,
        backroom_stock=initial_backroom,
        active_reservations=0,
        available_online=available,
        estimated_cart_stock=0.0,
        stockout_probability=1.0 if initial_shelf == 0 else 0.0,
        updated_at_ms=now_ms,
    )


def apply_store_event(
    current: SkuInventoryState,
    event: StoreEventPayload,
    product: ProductSpec,
    low_confidence_threshold: float,
    now_ms: int,
) -> TransitionOutcome:
    if event.sku_id != current.sku_id or event.sku_id != product.sku_id:
        raise InvalidStateTransitionError(
            f"Discrepancia de SKU en evento {event.event_id}: "
            f"estado={current.sku_id}, evento={event.sku_id}, producto={product.sku_id}.",
            details={"state_sku_id": current.sku_id, "event_sku_id": event.sku_id},
        )
    if event.scenario_id != current.scenario_id:
        raise InvalidStateTransitionError(
            f"Discrepancia de escenario en evento {event.event_id}: "
            f"estado={current.scenario_id}, evento={event.scenario_id}.",
            details={
                "state_scenario_id": current.scenario_id,
                "event_scenario_id": event.scenario_id,
            },
        )

    qty = event.quantity
    next_erp = current.erp_stock
    next_accounting = current.accounting_stock
    next_observed = current.observed_shelf_stock
    effective_cart = max(
        current.active_cart_qty,
        max(0, current.pending_removals - current.misplaced_qty),
    )
    next_active_cart = effective_cart
    next_misplaced = current.misplaced_qty
    next_pending = next_active_cart + next_misplaced
    next_backroom = current.backroom_stock
    next_reservations = current.active_reservations
    matched_pending = 0
    new_pending_qty = 0
    alert_spec: PendingAlertSpec | None = None
    blind_stockout_delta = 0

    match event.event_type:
        case "SHELF_REMOVAL":
            if current.observed_shelf_stock < qty:
                raise InvalidStateTransitionError(
                    f"Stock en góndola insuficiente para retiro de {product.sku_id}: "
                    f"observado={current.observed_shelf_stock}, solicitado={qty}.",
                    details={
                        "sku_id": current.sku_id,
                        "observed_shelf_stock": current.observed_shelf_stock,
                        "requested": qty,
                    },
                )
            next_observed = current.observed_shelf_stock - qty
            next_active_cart = effective_cart + qty
            next_pending = next_active_cart + next_misplaced
            new_pending_qty = qty
            if event.confidence < low_confidence_threshold:
                alert_spec = PendingAlertSpec(
                    alert_kind="LOW_CONFIDENCE_VISION",
                    quantity=qty,
                    confidence=event.confidence,
                    message=(
                        f"Detección visual con confianza reducida ({event.confidence:.0%}) "
                        f"al registrar retiro de {qty} un. de {product.name} en góndola. "
                        "Requiere verificación operativa."
                    ),
                )

        case "SHELF_RETURN":
            matched_pending = min(qty, effective_cart)
            next_active_cart = effective_cart - matched_pending
            next_pending = next_active_cart + next_misplaced
            next_observed = min(
                max(0, product.shelf_capacity),
                current.observed_shelf_stock + qty,
            )

        case "ITEM_MISPLACED":
            if effective_cart < qty:
                raise InvalidStateTransitionError(
                    f"Stock en carro insuficiente para abandono disperso de {product.sku_id}: "
                    f"en_carro={effective_cart}, solicitado={qty}.",
                    details={
                        "sku_id": current.sku_id,
                        "active_cart_qty": effective_cart,
                        "requested": qty,
                    },
                )
            next_active_cart = effective_cart - qty
            next_misplaced = current.misplaced_qty + qty
            next_pending = next_active_cart + next_misplaced

        case "MISPLACED_RECOVERED":
            if current.misplaced_qty < qty:
                raise InvalidStateTransitionError(
                    f"Stock disperso insuficiente para recuperación de {product.sku_id}: "
                    f"disperso={current.misplaced_qty}, solicitado={qty}.",
                    details={
                        "sku_id": current.sku_id,
                        "misplaced_qty": current.misplaced_qty,
                        "requested": qty,
                    },
                )
            matched_pending = qty
            next_misplaced = current.misplaced_qty - qty
            next_pending = next_active_cart + next_misplaced
            safe_cap = max(0, product.shelf_capacity)
            next_observed = min(safe_cap, current.observed_shelf_stock + qty)
            overflow = max(0, current.observed_shelf_stock + qty - safe_cap)
            next_backroom = current.backroom_stock + overflow

        case "POS_SALE":
            matched_pending = min(qty, effective_cart)
            unmatched = qty - matched_pending
            if current.accounting_stock < qty or current.observed_shelf_stock < unmatched:
                raise InvalidStateTransitionError(
                    f"Stock insuficiente para venta POS de {product.sku_id}: "
                    f"contable={current.accounting_stock}, "
                    f"góndola={current.observed_shelf_stock}, "
                    f"pendientes={effective_cart}, cantidad={qty}.",
                    details={
                        "sku_id": current.sku_id,
                        "accounting_stock": current.accounting_stock,
                        "observed_shelf_stock": current.observed_shelf_stock,
                        "pending_removals": effective_cart,
                        "requested": qty,
                    },
                )
            next_active_cart = effective_cart - matched_pending
            next_pending = next_active_cart + next_misplaced
            next_observed = current.observed_shelf_stock - unmatched
            next_accounting = current.accounting_stock - qty
            next_erp = max(0, current.erp_stock - qty)

        case "ORDER_RESERVED":
            if current.available_online < qty:
                raise InsufficientOnlineStockError(
                    sku_id=current.sku_id,
                    requested=qty,
                    available=current.available_online,
                )
            next_reservations = current.active_reservations + qty

        case "ORDER_DELIVERED":
            if current.active_reservations < qty:
                raise InvalidStateTransitionError(
                    f"Reservas activas insuficientes para despacho de {product.sku_id}: "
                    f"reservas={current.active_reservations}, solicitado={qty}.",
                    details={
                        "sku_id": current.sku_id,
                        "active_reservations": current.active_reservations,
                        "requested": qty,
                    },
                )
            next_reservations = current.active_reservations - qty
            from_backroom = min(qty, current.backroom_stock)
            from_shelf = qty - from_backroom
            next_backroom = current.backroom_stock - from_backroom
            next_accounting = max(0, current.accounting_stock - from_shelf)
            next_erp = max(0, current.erp_stock - from_shelf)
            next_observed = max(0, current.observed_shelf_stock - from_shelf)

        case "ORDER_CANCELLED":
            if current.active_reservations < qty:
                raise InvalidStateTransitionError(
                    f"Reservas activas insuficientes para cancelación de {product.sku_id}: "
                    f"reservas={current.active_reservations}, solicitado={qty}.",
                    details={
                        "sku_id": current.sku_id,
                        "active_reservations": current.active_reservations,
                        "requested": qty,
                    },
                )
            next_reservations = current.active_reservations - qty

        case "RESTOCK_COMPLETED" | "SHELF_REPLENISH":
            added = event.quantity
            next_shelf = min(
                max(0, product.shelf_capacity),
                current.observed_shelf_stock + added,
            )
            actual_added = max(0, next_shelf - current.observed_shelf_stock)
            next_accounting = current.accounting_stock + actual_added
            next_erp = current.erp_stock + actual_added
            next_backroom = max(0, current.backroom_stock - actual_added)
            next_observed = next_shelf

        case "PHANTOM_INJECTED":
            removed = min(qty, current.observed_shelf_stock)
            next_observed = current.observed_shelf_stock - removed
            alert_spec = PendingAlertSpec(
                alert_kind="PHANTOM_STOCK_DETECTED",
                quantity=max(1, removed),
                confidence=event.confidence,
                message=(
                    f"Divergencia de inventario detectada en {product.name}: "
                    f"ERP registra {next_erp} un. mientras en góndola se observan "
                    f"{next_observed} un. Requiere conciliación operativa."
                ),
            )
            if next_observed == 0 and current.erp_stock > 0:
                blind_stockout_delta = 1

        case "HUMAN_ADJUSTMENT":
            raise InvalidStateTransitionError(
                "Los eventos HUMAN_ADJUSTMENT deben procesarse mediante "
                "apply_human_alert_resolution.",
                details={"sku_id": current.sku_id, "event_id": event.event_id},
            )

        case _ as unreachable:
            assert_never(unreachable)

    next_available = compute_available_online(
        accounting_stock=next_accounting,
        observed_shelf_stock=next_observed,
        pending_removals=next_pending,
        active_reservations=next_reservations,
        backroom_stock=next_backroom,
    )
    next_state = SkuInventoryState(
        scenario_id=current.scenario_id,
        sku_id=current.sku_id,
        erp_stock=next_erp,
        accounting_stock=next_accounting,
        observed_shelf_stock=next_observed,
        pending_removals=next_pending,
        active_cart_qty=next_active_cart,
        misplaced_qty=next_misplaced,
        backroom_stock=next_backroom,
        active_reservations=next_reservations,
        available_online=next_available,
        estimated_cart_stock=float(next_pending),
        stockout_probability=_resolve_stockout_probability(
            previous_shelf_stock=current.observed_shelf_stock,
            next_shelf_stock=next_observed,
            previous_probability=current.stockout_probability,
        ),
        updated_at_ms=now_ms,
    )
    return TransitionOutcome(
        next_state=next_state,
        matched_pending_removals=matched_pending,
        new_pending_removal_qty=new_pending_qty,
        alert_spec=alert_spec,
        erp_blind_stockout_delta=blind_stockout_delta,
        prevented_oversell_delta=0,
    )


def apply_human_alert_resolution(
    current: SkuInventoryState,
    alert: ReconciliationAlert,
    action: HumanResolutionAction,
    note: str,
    product: ProductSpec,
    now_ms: int,
) -> tuple[SkuInventoryState, ReconciliationAlert]:
    if alert.status != "PENDING_REVIEW":
        raise AlertAlreadyResolvedError(
            alert_id=alert.alert_id,
            details={"alert_id": alert.alert_id, "status": alert.status},
        )
    if alert.sku_id != current.sku_id or alert.sku_id != product.sku_id:
        raise InvalidStateTransitionError(
            f"Discrepancia de SKU al resolver alerta {alert.alert_id}: "
            f"estado={current.sku_id}, alerta={alert.sku_id}, producto={product.sku_id}.",
            details={"state_sku_id": current.sku_id, "alert_sku_id": alert.sku_id},
        )
    if alert.scenario_id != current.scenario_id:
        raise InvalidStateTransitionError(
            f"Discrepancia de escenario al resolver alerta {alert.alert_id}: "
            f"estado={current.scenario_id}, alerta={alert.scenario_id}.",
            details={
                "state_scenario_id": current.scenario_id,
                "alert_scenario_id": alert.scenario_id,
            },
        )

    qty = max(0, alert.quantity)
    is_removal_alert = alert.alert_kind in (
        "UNRECONCILED_REMOVAL_WINDOW",
        "LOW_CONFIDENCE_VISION",
        "MISPLACED_STOCK_DETECTED",
    )
    next_erp = current.erp_stock
    next_accounting = current.accounting_stock
    next_observed = current.observed_shelf_stock
    effective_cart = max(
        current.active_cart_qty,
        max(0, current.pending_removals - current.misplaced_qty),
    )
    next_active_cart = effective_cart
    next_misplaced = current.misplaced_qty
    next_pending = next_active_cart + next_misplaced
    next_status: AlertStatus

    def _deduct_pending(amount: int) -> None:
        nonlocal next_active_cart, next_misplaced, next_pending
        if alert.alert_kind == "MISPLACED_STOCK_DETECTED":
            take_misplaced = min(amount, next_misplaced)
            next_misplaced -= take_misplaced
            rem = amount - take_misplaced
            next_active_cart = max(0, next_active_cart - rem)
        else:
            take_cart = min(amount, next_active_cart)
            next_active_cart -= take_cart
            rem = amount - take_cart
            next_misplaced = max(0, next_misplaced - rem)
        next_pending = next_active_cart + next_misplaced

    match action:
        case "APPROVE_ADJUSTMENT":
            if is_removal_alert:
                _deduct_pending(min(qty, next_pending))
            next_accounting = max(0, current.accounting_stock - qty)
            next_erp = max(0, current.erp_stock - qty)
            next_status = "APPROVED_ADJUSTMENT"

        case "MARK_RETURNED":
            if is_removal_alert:
                _deduct_pending(min(qty, next_pending))
            next_observed = min(
                max(0, product.shelf_capacity),
                current.observed_shelf_stock + qty,
            )
            next_status = "RETURNED_TO_SHELF"

        case "DISMISS":
            if is_removal_alert:
                _deduct_pending(min(qty, next_pending))
            next_status = "DISMISSED"

        case _ as unreachable:
            assert_never(unreachable)

    next_available = compute_available_online(
        accounting_stock=next_accounting,
        observed_shelf_stock=next_observed,
        pending_removals=next_pending,
        active_reservations=current.active_reservations,
        backroom_stock=current.backroom_stock,
    )
    next_state = SkuInventoryState(
        scenario_id=current.scenario_id,
        sku_id=current.sku_id,
        erp_stock=next_erp,
        accounting_stock=next_accounting,
        observed_shelf_stock=next_observed,
        pending_removals=next_pending,
        active_cart_qty=next_active_cart,
        misplaced_qty=next_misplaced,
        backroom_stock=current.backroom_stock,
        active_reservations=current.active_reservations,
        available_online=next_available,
        estimated_cart_stock=float(next_pending),
        stockout_probability=_resolve_stockout_probability(
            previous_shelf_stock=current.observed_shelf_stock,
            next_shelf_stock=next_observed,
            previous_probability=current.stockout_probability,
        ),
        updated_at_ms=now_ms,
    )
    cleaned_note = note.strip()
    resolved_alert = alert.model_copy(
        update={
            "status": next_status,
            "resolved_at_ms": now_ms,
            "resolution_note": cleaned_note if cleaned_note else None,
        }
    )
    return next_state, resolved_alert


def build_expired_window_alert(
    scenario_id: ScenarioId,
    product: ProductSpec,
    alert_id: str,
    quantity: int,
    confidence: float,
    now_ms: int,
) -> ReconciliationAlert:
    safe_qty = max(1, quantity)
    safe_confidence = min(1.0, max(0.0, confidence))
    return ReconciliationAlert(
        alert_id=alert_id,
        scenario_id=scenario_id,
        sku_id=product.sku_id,
        product_name=product.name,
        bay_id=product.bay_id,
        alert_kind="UNRECONCILED_REMOVAL_WINDOW",
        status="PENDING_REVIEW",
        quantity=safe_qty,
        confidence=safe_confidence,
        message=(
            f"Ventana de conciliación expirada para {safe_qty} un. de {product.name} "
            f"({product.bay_id}) sin registro en caja ni retorno a góndola. "
            "Requiere revisión operativa."
        ),
        created_at_ms=now_ms,
        resolved_at_ms=None,
        resolution_note=None,
    )
