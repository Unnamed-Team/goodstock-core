from uuid import uuid4

from fastapi import APIRouter

from src.api.dependencies import RuntimeDep, ScenarioPath, now_ms
from src.domain.schemas import ApiErrorResponse, RushSimulationResponse, ScenarioResetResponse
from src.gen.contracts import StoreEventPayload

router = APIRouter()


def _split_quantity(total: int, max_chunk: int) -> list[int]:
    if total <= 0:
        return []
    chunks: list[int] = []
    remaining = total
    while remaining > 0:
        step = min(max_chunk, remaining)
        chunks.append(step)
        remaining -= step
    return chunks


@router.post(
    "/api/scenarios/{scenario_id}/reset",
    response_model=ScenarioResetResponse,
    tags=["scenarios"],
    operation_id="reset_scenario",
    summary="reset_scenario_state",
    description=(
        "mutates:truncates_scenario_tables+reseeds_catalog; "
        "side_effects=cancels_workers+recompute_engine+ws_broadcast(SCENARIO_RESET)"
    ),
    responses={
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    },
)
async def reset_scenario(
    runtime: RuntimeDep,
    scenario_id: ScenarioPath,
) -> ScenarioResetResponse:
    await runtime.shopper_sim.cancel_scenario_workers(scenario_id)
    response = await runtime.repo.reset_scenario(scenario_id)
    runtime.shopper_sim.reset_carts(scenario_id)
    runtime.particle_filter.reset(scenario_id)
    await runtime.recompute_and_broadcast(scenario_id, "SCENARIO_RESET")
    return response


@router.post(
    "/api/scenarios/{scenario_id}/simulate-rush",
    response_model=RushSimulationResponse,
    tags=["scenarios"],
    operation_id="simulate_rush_scenario",
    summary="simulate_rush_hour_burst",
    description=(
        "mutates:ingests_synthetic_shelf_removals; "
        "side_effects=recompute_engine+ws_broadcast(INVENTORY_UPDATED)"
    ),
    responses={
        404: {"model": ApiErrorResponse, "description": "error_code:SCENARIO_NOT_FOUND"},
    },
)
async def simulate_rush(
    runtime: RuntimeDep,
    scenario_id: ScenarioPath,
) -> RushSimulationResponse:
    ts = now_ms()
    rush_token = uuid4().hex[:10]
    inventory_map = await runtime.repo.get_inventory_map(scenario_id)
    planned_events: list[StoreEventPayload] = []
    event_idx = 0

    pan_state = inventory_map.get("SKU-PAN-COMPLETO")
    if pan_state is not None and pan_state.observed_shelf_stock > 1:
        pan_drop = pan_state.observed_shelf_stock - 1
        for chunk in _split_quantity(pan_drop, 5):
            event_idx += 1
            planned_events.append(
                StoreEventPayload(
                    event_id=f"rush-{rush_token}-{event_idx}",
                    scenario_id=scenario_id,
                    sku_id="SKU-PAN-COMPLETO",
                    event_type="SHELF_REMOVAL",
                    quantity=chunk,
                    confidence=0.94,
                    camera_id="CAM-PASILLO-01",
                    timestamp_ms=ts + event_idx * 50,
                )
            )

    companion_plan: tuple[tuple[str, int, int, str], ...] = (
        ("SKU-VIENESA-5UN", 6, 7, "CAM-PASILLO-01"),
        ("SKU-PALTA-HASS", 4, 5, "CAM-PASILLO-02"),
        ("SKU-TOMATE-GRANEL", 4, 7, "CAM-PASILLO-02"),
    )
    for sku_id, desired_drop, floor_stock, camera_id in companion_plan:
        state = inventory_map.get(sku_id)
        if state is not None and state.observed_shelf_stock > floor_stock:
            actual_drop = min(desired_drop, state.observed_shelf_stock - floor_stock)
            if actual_drop > 0:
                event_idx += 1
                planned_events.append(
                    StoreEventPayload(
                        event_id=f"rush-{rush_token}-{event_idx}",
                        scenario_id=scenario_id,
                        sku_id=sku_id,
                        event_type="SHELF_REMOVAL",
                        quantity=actual_drop,
                        confidence=0.91,
                        camera_id=camera_id,
                        timestamp_ms=ts + event_idx * 50,
                    )
                )

    low_conf_target = "SKU-MAYO-KRAFT"
    mayo_state = inventory_map.get(low_conf_target)
    if mayo_state is not None and mayo_state.observed_shelf_stock > 0:
        low_conf_qty = min(2, mayo_state.observed_shelf_stock)
        event_idx += 1
        planned_events.append(
            StoreEventPayload(
                event_id=f"rush-{rush_token}-{event_idx}",
                scenario_id=scenario_id,
                sku_id=low_conf_target,
                event_type="SHELF_REMOVAL",
                quantity=low_conf_qty,
                confidence=0.48,
                camera_id="CAM-PASILLO-02",
                timestamp_ms=ts + event_idx * 50,
            )
        )

    events_applied = 0
    for event in planned_events:
        ingest_result = await runtime.repo.apply_event(event)
        if not ingest_result.deduplicated:
            events_applied += 1

    tasks = await runtime.recompute_engine(scenario_id)
    await runtime.broadcast_frame(scenario_id, "INVENTORY_UPDATED")
    top_task_sku_id = tasks[0].sku_id if tasks else None
    seq = await runtime.repo.get_seq(scenario_id)
    return RushSimulationResponse(
        scenario_id=scenario_id,
        events_applied=events_applied,
        seq=seq,
        top_task_sku_id=top_task_sku_id,
    )
