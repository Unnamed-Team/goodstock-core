from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Header

from src.api.dependencies import RuntimeDep, WorkspaceIdDep
from src.domain.schemas import AcceptSubstituteResponse, ApiErrorResponse
from src.gen.contracts import (
    AcceptSubstituteRequest,
    CheckoutLineResult,
    CheckoutRequest,
    CheckoutResponse,
)

router = APIRouter()


@router.post(
    "/api/orders/checkout",
    response_model=CheckoutResponse,
    tags=["orders"],
    operation_id="checkout_order",
    summary="reserve_cart_or_offer_substitute",
    description=(
        "mutates:reservations+metrics; idempotency_header=Idempotency-Key; "
        "side_effects=recompute_engine+ws_broadcast(INVENTORY_UPDATED)"
    ),
    responses={
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:SCENARIO_NOT_FOUND|SKU_NOT_FOUND",
        },
        422: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_STATE_TRANSITION|VALIDATION_ERROR",
        },
    },
)
async def checkout_order(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    payload: CheckoutRequest,
    idempotency_key: Annotated[
        str | None,
        Header(alias="Idempotency-Key", description="idempotency:optional_client_order_key"),
    ] = None,
) -> CheckoutResponse:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, payload.scenario_id)
    cleaned_key = idempotency_key.strip() if idempotency_key else ""
    order_id = cleaned_key if cleaned_key else str(uuid4())
    cart_sku_ids = [item.sku_id for item in payload.items]
    results: list[CheckoutLineResult] = []
    all_reserved = True

    for idx, item in enumerate(payload.items):
        line_key = f"{order_id}:{idx}:{item.sku_id}"
        reserved, _state, _seq, _dedup = await runtime.repo.reserve_checkout_item(
            scenario_id=payload.scenario_id,
            idempotency_key=line_key,
            sku_id=item.sku_id,
            quantity=item.quantity,
            workspace_id=effective_ws,
        )
        if reserved:
            results.append(
                CheckoutLineResult(
                    sku_id=item.sku_id,
                    requested_qty=item.quantity,
                    reserved_qty=item.quantity,
                    status="RESERVED",
                    rescue_offer=None,
                )
            )
        else:
            all_reserved = False
            inventory_map = await runtime.repo.get_inventory_map(
                payload.scenario_id, effective_ws
            )
            engines = await runtime.get_workspace_engines(
                effective_ws, payload.scenario_id
            )
            offer = await engines.rescue_agent.recommend(
                item.sku_id,
                cart_sku_ids,
                inventory_map,
            )
            if offer is not None:
                results.append(
                    CheckoutLineResult(
                        sku_id=item.sku_id,
                        requested_qty=item.quantity,
                        reserved_qty=0,
                        status="RESCUE_OFFERED",
                        rescue_offer=offer,
                    )
                )
            else:
                results.append(
                    CheckoutLineResult(
                        sku_id=item.sku_id,
                        requested_qty=item.quantity,
                        reserved_qty=0,
                        status="OUT_OF_STOCK",
                        rescue_offer=None,
                    )
                )

    await runtime.recompute_and_broadcast(effective_ws, payload.scenario_id, "INVENTORY_UPDATED")
    inventory_seq = await runtime.repo.get_seq(payload.scenario_id, effective_ws)
    return CheckoutResponse(
        order_id=order_id,
        scenario_id=payload.scenario_id,
        approved=all_reserved and len(results) > 0,
        results=results,
        inventory_seq=inventory_seq,
    )


@router.post(
    "/api/orders/substitute",
    response_model=AcceptSubstituteResponse,
    tags=["orders"],
    operation_id="accept_order_substitute",
    summary="accept_checkout_rescue_substitute",
    description=(
        "mutates:reservations+rescued_metrics; idempotent_on=order_id+substitute_sku_id; "
        "side_effects=recompute_engine+ws_broadcast(INVENTORY_UPDATED)"
    ),
    responses={
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:SCENARIO_NOT_FOUND|SKU_NOT_FOUND",
        },
        422: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_STATE_TRANSITION|VALIDATION_ERROR",
        },
    },
)
async def accept_substitute(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    payload: AcceptSubstituteRequest,
) -> AcceptSubstituteResponse:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, payload.scenario_id)
    response = await runtime.repo.record_substitute_accepted(payload, workspace_id=effective_ws)
    await runtime.recompute_and_broadcast(effective_ws, payload.scenario_id, "INVENTORY_UPDATED")
    return response
