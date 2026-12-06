from src.gen.contracts import (
    AlertReviewRequest,
    CatalogContract,
    ScenarioId,
    StoreEventPayload,
)
from src.storage.repository import InventoryRepository

FORBIDDEN_ACCUSATORY_TERMS: tuple[str, ...] = (
    "robo",
    "hurto",
    "ladrón",
    "ladron",
    "sustracción",
)


def _make_event(
    event_id: str,
    sku_id: str,
    event_type: str,
    quantity: int,
    scenario_id: ScenarioId = "sim_lider",
    confidence: float = 0.95,
    timestamp_ms: int = 1_000_000,
) -> StoreEventPayload:
    return StoreEventPayload.model_validate(
        {
            "event_id": event_id,
            "scenario_id": scenario_id,
            "sku_id": sku_id,
            "event_type": event_type,
            "quantity": quantity,
            "confidence": confidence,
            "timestamp_ms": timestamp_ms,
        }
    )


async def test_case1_no_double_discount_on_physical_purchase(
    repo: InventoryRepository,
) -> None:
    sku_id = "SKU-PAN-COMPLETO"
    initial = (await repo.get_inventory_map("sim_lider"))[sku_id]

    removal_res = await repo.apply_event(
        _make_event("evt-c1-rem", sku_id, "SHELF_REMOVAL", 3, timestamp_ms=1_000_000),
        now_ms=1_000_000,
    )
    assert removal_res.deduplicated is False
    assert removal_res.state.accounting_stock == initial.accounting_stock
    assert removal_res.state.observed_shelf_stock == initial.observed_shelf_stock - 3
    assert removal_res.state.pending_removals == 3
    assert removal_res.state.available_online == initial.available_online - 3

    sale_res = await repo.apply_event(
        _make_event("evt-c1-pos", sku_id, "POS_SALE", 3, timestamp_ms=1_005_000),
        now_ms=1_005_000,
    )
    assert sale_res.deduplicated is False
    assert sale_res.state.accounting_stock == initial.accounting_stock - 3
    assert sale_res.state.erp_stock == initial.erp_stock - 3
    assert sale_res.state.observed_shelf_stock == initial.observed_shelf_stock - 3
    assert sale_res.state.available_online == initial.available_online - 3
    assert sale_res.state.pending_removals == 0


async def test_case2_no_double_discount_on_online_order(
    repo: InventoryRepository,
) -> None:
    sku_id = "SKU-VIENESA-5UN"
    initial = (await repo.get_inventory_map("sim_lider"))[sku_id]

    reserve_res = await repo.apply_event(
        _make_event("evt-c2-res", sku_id, "ORDER_RESERVED", 4, timestamp_ms=1_000_000),
        now_ms=1_000_000,
    )
    assert reserve_res.deduplicated is False
    assert reserve_res.state.accounting_stock == initial.accounting_stock
    assert reserve_res.state.observed_shelf_stock == initial.observed_shelf_stock
    assert reserve_res.state.active_reservations == 4
    assert reserve_res.state.available_online == initial.available_online - 4

    deliver_res = await repo.apply_event(
        _make_event("evt-c2-del", sku_id, "ORDER_DELIVERED", 4, timestamp_ms=1_010_000),
        now_ms=1_010_000,
    )
    assert deliver_res.deduplicated is False
    assert deliver_res.state.backroom_stock == initial.backroom_stock - 4
    assert deliver_res.state.accounting_stock == initial.accounting_stock
    assert deliver_res.state.erp_stock == initial.erp_stock
    assert deliver_res.state.observed_shelf_stock == initial.observed_shelf_stock
    assert deliver_res.state.available_online == initial.available_online - 4
    assert deliver_res.state.active_reservations == 0


async def test_case3_shelf_return_releases_availability(
    repo: InventoryRepository,
) -> None:
    sku_id = "SKU-PALTA-HASS"
    initial = (await repo.get_inventory_map("sim_lider"))[sku_id]

    rem_res = await repo.apply_event(
        _make_event("evt-c3-rem", sku_id, "SHELF_REMOVAL", 2, timestamp_ms=1_000_000),
        now_ms=1_000_000,
    )
    assert rem_res.state.observed_shelf_stock == initial.observed_shelf_stock - 2
    assert rem_res.state.pending_removals == 2
    assert rem_res.state.available_online == initial.available_online - 2

    ret_res = await repo.apply_event(
        _make_event("evt-c3-ret", sku_id, "SHELF_RETURN", 2, timestamp_ms=1_002_000),
        now_ms=1_002_000,
    )
    assert ret_res.state.observed_shelf_stock == initial.observed_shelf_stock
    assert ret_res.state.available_online == initial.available_online
    assert ret_res.state.accounting_stock == initial.accounting_stock
    assert ret_res.state.pending_removals == 0


async def test_case3_order_cancellation_releases_availability(
    repo: InventoryRepository,
) -> None:
    sku_id = "SKU-TOMATE-GRANEL"
    initial = (await repo.get_inventory_map("sim_lider"))[sku_id]

    res_out = await repo.apply_event(
        _make_event("evt-c3-ores", sku_id, "ORDER_RESERVED", 3, timestamp_ms=1_000_000),
        now_ms=1_000_000,
    )
    assert res_out.state.active_reservations == 3
    assert res_out.state.available_online == initial.available_online - 3

    cancel_out = await repo.apply_event(
        _make_event("evt-c3-ocan", sku_id, "ORDER_CANCELLED", 3, timestamp_ms=1_003_000),
        now_ms=1_003_000,
    )
    assert cancel_out.state.available_online == initial.available_online
    assert cancel_out.state.accounting_stock == initial.accounting_stock
    assert cancel_out.state.observed_shelf_stock == initial.observed_shelf_stock
    assert cancel_out.state.active_reservations == 0


async def test_case4_expired_removal_window_alert_and_approve_adjustment(
    repo: InventoryRepository,
    catalog: CatalogContract,
) -> None:
    sku_id = "SKU-MAYO-KRAFT"
    initial = (await repo.get_inventory_map("sim_lider"))[sku_id]
    start_ms = 1_000_000
    expired_ms = start_ms + catalog.reconciliation_window_seconds * 1000 + 1_000

    await repo.apply_event(
        _make_event("evt-c4-approve", sku_id, "SHELF_REMOVAL", 2, timestamp_ms=start_ms),
        now_ms=start_ms,
    )

    alerts = await repo.sweep_expired_removals("sim_lider", now_ms=expired_ms)
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.alert_kind == "UNRECONCILED_REMOVAL_WINDOW"
    assert alert.status == "PENDING_REVIEW"
    assert alert.sku_id == sku_id
    assert alert.quantity == 2

    lowered_message = alert.message.lower()
    for term in FORBIDDEN_ACCUSATORY_TERMS:
        assert term not in lowered_message

    after_sweep = (await repo.get_inventory_map("sim_lider"))[sku_id]
    assert after_sweep.accounting_stock == initial.accounting_stock
    assert after_sweep.erp_stock == initial.erp_stock
    assert after_sweep.pending_removals == 2

    duplicate_sweep = await repo.sweep_expired_removals("sim_lider", now_ms=expired_ms + 5_000)
    assert duplicate_sweep == []

    resolved_alert, next_state, _seq = await repo.review_alert(
        alert.alert_id,
        AlertReviewRequest(
            scenario_id="sim_lider",
            action="APPROVE_ADJUSTMENT",
            note="Ajuste verificado en conteo físico.",
        ),
        now_ms=expired_ms + 10_000,
    )
    assert resolved_alert.status == "APPROVED_ADJUSTMENT"
    assert resolved_alert.resolved_at_ms == expired_ms + 10_000
    assert resolved_alert.resolution_note == "Ajuste verificado en conteo físico."
    assert next_state.accounting_stock == initial.accounting_stock - 2
    assert next_state.erp_stock == initial.erp_stock - 2
    assert next_state.observed_shelf_stock == initial.observed_shelf_stock - 2
    assert next_state.pending_removals == 0
    assert next_state.available_online == initial.available_online - 2


async def test_case4_human_review_mark_returned_and_dismiss(
    repo: InventoryRepository,
    catalog: CatalogContract,
) -> None:
    sku_return = "SKU-KETCHUP-JB"
    sku_dismiss = "SKU-QUESO-RALLADO"
    init_return = (await repo.get_inventory_map("sim_lider"))[sku_return]
    init_dismiss = (await repo.get_inventory_map("sim_lider"))[sku_dismiss]
    start_ms = 1_000_000
    expired_ms = start_ms + catalog.reconciliation_window_seconds * 1000 + 2_000

    await repo.apply_event(
        _make_event("evt-c4-ret", sku_return, "SHELF_REMOVAL", 2, timestamp_ms=start_ms),
        now_ms=start_ms,
    )
    await repo.apply_event(
        _make_event("evt-c4-dis", sku_dismiss, "SHELF_REMOVAL", 2, timestamp_ms=start_ms),
        now_ms=start_ms,
    )

    alerts = await repo.sweep_expired_removals("sim_lider", now_ms=expired_ms)
    assert len(alerts) == 2
    alerts_by_sku = {item.sku_id: item for item in alerts}

    for item in alerts:
        lowered = item.message.lower()
        for term in FORBIDDEN_ACCUSATORY_TERMS:
            assert term not in lowered

    ret_alert, ret_state, _ = await repo.review_alert(
        alerts_by_sku[sku_return].alert_id,
        AlertReviewRequest(
            scenario_id="sim_lider",
            action="MARK_RETURNED",
            note="Unidades reubicadas en góndola.",
        ),
        now_ms=expired_ms + 3_000,
    )
    assert ret_alert.status == "RETURNED_TO_SHELF"
    assert ret_state.accounting_stock == init_return.accounting_stock
    assert ret_state.observed_shelf_stock == init_return.observed_shelf_stock
    assert ret_state.pending_removals == 0
    assert ret_state.available_online == init_return.available_online

    dis_alert, dis_state, _ = await repo.review_alert(
        alerts_by_sku[sku_dismiss].alert_id,
        AlertReviewRequest(
            scenario_id="sim_lider",
            action="DISMISS",
            note="Falsa lectura descartada por operador.",
        ),
        now_ms=expired_ms + 4_000,
    )
    assert dis_alert.status == "DISMISSED"
    assert dis_state.accounting_stock == init_dismiss.accounting_stock
    assert dis_state.erp_stock == init_dismiss.erp_stock
    assert dis_state.pending_removals == 0


async def test_scenario_isolation_sim_lider_does_not_affect_live_camera(
    repo: InventoryRepository,
    catalog: CatalogContract,
) -> None:
    live_inventory_before = await repo.get_inventory("live_camera")
    live_alerts_before = await repo.get_alerts("live_camera")
    live_metrics_before = await repo.get_metrics("live_camera")
    live_seq_before = await repo.get_seq("live_camera")

    await repo.apply_event(
        _make_event("iso-rem-1", "SKU-PAN-COMPLETO", "SHELF_REMOVAL", 5, timestamp_ms=1_000_000),
        now_ms=1_000_000,
    )
    await repo.apply_event(
        _make_event("iso-pos-1", "SKU-PAN-COMPLETO", "POS_SALE", 3, timestamp_ms=1_001_000),
        now_ms=1_001_000,
    )
    await repo.apply_event(
        _make_event(
            "iso-low-1",
            "SKU-MAYO-KRAFT",
            "SHELF_REMOVAL",
            2,
            confidence=0.45,
            timestamp_ms=1_002_000,
        ),
        now_ms=1_002_000,
    )
    await repo.apply_event(
        _make_event(
            "iso-ph-1",
            "SKU-PISCO-MISTRAL",
            "PHANTOM_INJECTED",
            10,
            timestamp_ms=1_003_000,
        ),
        now_ms=1_003_000,
    )
    await repo.sweep_expired_removals(
        "sim_lider",
        now_ms=1_000_000 + catalog.reconciliation_window_seconds * 1000 + 5_000,
    )

    assert await repo.get_inventory("live_camera") == live_inventory_before
    assert await repo.get_alerts("live_camera") == live_alerts_before
    assert await repo.get_metrics("live_camera") == live_metrics_before
    assert await repo.get_seq("live_camera") == live_seq_before

    await repo.reset_scenario("sim_lider", now_ms=2_000_000)

    assert await repo.get_inventory("live_camera") == live_inventory_before
    assert await repo.get_alerts("live_camera") == live_alerts_before
    assert await repo.get_metrics("live_camera") == live_metrics_before
    assert await repo.get_seq("live_camera") == live_seq_before


async def test_captive_cart_misplaced_drop_pos_sale_and_recovery_invariants(
    repo: InventoryRepository,
    catalog: CatalogContract,
) -> None:
    from src.engine.dark_inventory import ParticleFilterEngine
    from src.gen.contracts import Vec3

    sku_id = "SKU-LECHE-COLUN"
    initial = (await repo.get_inventory_map("sim_lider"))[sku_id]

    rem_res = await repo.apply_event(
        StoreEventPayload(
            event_id="cart-pick-1",
            scenario_id="sim_lider",
            sku_id=sku_id,
            event_type="SHELF_REMOVAL",
            quantity=3,
            confidence=0.96,
            cart_id="cart-sim-1",
            timestamp_ms=3_000_000,
        ),
        now_ms=3_000_000,
    )
    assert rem_res.state.observed_shelf_stock == initial.observed_shelf_stock - 3
    assert rem_res.state.active_cart_qty == 3
    assert rem_res.state.misplaced_qty == 0
    assert rem_res.state.pending_removals == 3
    assert rem_res.state.erp_stock == initial.erp_stock

    drop_res = await repo.apply_event(
        StoreEventPayload(
            event_id="cart-drop-1",
            scenario_id="sim_lider",
            sku_id=sku_id,
            event_type="ITEM_MISPLACED",
            quantity=1,
            confidence=0.94,
            cart_id="cart-sim-1",
            drop_id="drop-test-1",
            found_zone_id="DECOR-IZQ-N",
            found_label="Góndola lateral izquierda",
            position=Vec3(x=-4.4, y=0.0, z=2.9),
            timestamp_ms=3_001_000,
        ),
        now_ms=3_001_000,
    )
    assert drop_res.state.active_cart_qty == 2
    assert drop_res.state.misplaced_qty == 1
    assert drop_res.state.pending_removals == 3
    assert drop_res.state.accounting_stock == initial.accounting_stock

    misplaced_list = await repo.get_misplaced_items("sim_lider")
    assert len(misplaced_list) == 1
    assert misplaced_list[0].drop_id == "drop-test-1"
    assert misplaced_list[0].status == "MISPLACED"

    pos_res = await repo.apply_event(
        StoreEventPayload(
            event_id="cart-pos-1",
            scenario_id="sim_lider",
            sku_id=sku_id,
            event_type="POS_SALE",
            quantity=2,
            confidence=1.0,
            cart_id="cart-sim-1",
            timestamp_ms=3_002_000,
        ),
        now_ms=3_002_000,
    )
    assert pos_res.state.active_cart_qty == 0
    assert pos_res.state.misplaced_qty == 1
    assert pos_res.state.pending_removals == 1
    assert pos_res.state.accounting_stock == initial.accounting_stock - 2
    assert pos_res.state.erp_stock == initial.erp_stock - 2

    pf_cart = ParticleFilterEngine(catalog=catalog, seed=7)
    pf_misplaced = ParticleFilterEngine(catalog=catalog, seed=7)
    state_only_cart = pos_res.state.model_copy(
        update={
            "observed_shelf_stock": 5,
            "pending_removals": 4,
            "active_cart_qty": 4,
            "misplaced_qty": 0,
        }
    )
    state_with_misplaced = pos_res.state.model_copy(
        update={
            "observed_shelf_stock": 5,
            "pending_removals": 4,
            "active_cart_qty": 0,
            "misplaced_qty": 4,
        }
    )
    est_cart = pf_cart.estimate_batch("sim_lider", [state_only_cart])[sku_id]
    est_misplaced = pf_misplaced.estimate_batch("sim_lider", [state_with_misplaced])[sku_id]
    assert est_misplaced.stockout_probability >= est_cart.stockout_probability

    dispatched = await repo.mark_misplaced_dispatched("sim_lider", "drop-test-1")
    assert dispatched is not None
    assert dispatched.status == "RETRIEVAL_DISPATCHED"

    rec_res = await repo.apply_event(
        StoreEventPayload(
            event_id="cart-rec-1",
            scenario_id="sim_lider",
            sku_id=sku_id,
            event_type="MISPLACED_RECOVERED",
            quantity=1,
            confidence=1.0,
            drop_id="drop-test-1",
            timestamp_ms=3_003_000,
        ),
        now_ms=3_003_000,
    )
    assert rec_res.state.misplaced_qty == 0
    assert rec_res.state.pending_removals == 0
    assert rec_res.state.observed_shelf_stock == initial.observed_shelf_stock - 2
    assert await repo.get_misplaced_items("sim_lider") == []
