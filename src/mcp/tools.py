from collections.abc import Awaitable, Callable
from typing import Any, Literal

import mcp.types as types
import orjson
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.api.dependencies import GoodStockRuntime
from src.domain.exceptions import GoodStockDomainError, SkuNotFoundError
from src.domain.mcp_policy import (
    MCP_TOOL_BY_NAME,
    MCP_TOOL_SPECS,
    McpPermissions,
    McpToolSpec,
    is_mcp_tool_allowed,
)
from src.domain.schemas import (
    CreateProductRequest,
    UpdateProductRequest,
    UpdateStoreSettingsRequest,
)
from src.gen.contracts import (
    AlertReviewRequest,
    AlertStatus,
    HumanResolutionAction,
    ScenarioId,
)

type ToolHandler = Callable[
    [GoodStockRuntime, str, dict[str, Any]],
    Awaitable[dict[str, Any]],
]


class _ScenarioInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId = Field(
        default="sim_lider",
        description="Escenario objetivo: 'sim_lider' (sala principal) o 'live_camera'.",
    )


class _GetProductInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str = Field(min_length=1, max_length=64, description="Código SKU del producto.")
    scenario_id: ScenarioId = Field(default="sim_lider")


class _CreateProductInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120, description="Nombre del producto.")
    brand: str = Field(min_length=1, max_length=64, description="Marca del producto.")
    category: str = Field(min_length=1, max_length=64, description="Categoría en tienda.")
    price_clp: int = Field(ge=1, le=10_000_000, description="Precio de venta unitario en CLP.")
    unit_margin_clp: int | None = Field(
        default=None,
        ge=0,
        le=10_000_000,
        description="Margen bruto unitario en CLP. Si se omite se calcula como 35% del precio.",
    )
    shelf_capacity: int = Field(ge=1, le=500, description="Capacidad máxima visible en góndola.")
    initial_stock: int | None = Field(
        default=None,
        ge=0,
        le=500,
        description="Stock inicial en góndola.",
    )
    backroom_stock: int | None = Field(
        default=None,
        ge=0,
        le=2000,
        description="Stock inicial en trastienda/bodega.",
    )
    bay_id: str = Field(
        min_length=1,
        max_length=32,
        description="ID de la bahía o góndola donde se ubica (consultar get_store_layout).",
    )
    sku_id: str | None = Field(
        default=None,
        max_length=64,
        description="Código SKU personalizado opcional.",
    )
    aisle: str | None = Field(default=None, max_length=64)
    aisle_distance_m: float | None = Field(default=None, ge=0.0, le=500.0)
    restock_seconds: int = Field(default=40, ge=5, le=600)
    hourly_velocity: float = Field(default=8.0, ge=0.1, le=500.0)
    substitute_sku_ids: list[str] = Field(default_factory=list)
    scenario_id: ScenarioId = Field(default="sim_lider")


class _UpdateProductInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str = Field(min_length=1, max_length=64, description="Código SKU a modificar.")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    brand: str | None = Field(default=None, min_length=1, max_length=64)
    category: str | None = Field(default=None, min_length=1, max_length=64)
    price_clp: int | None = Field(default=None, ge=1, le=10_000_000)
    unit_margin_clp: int | None = Field(default=None, ge=0, le=10_000_000)
    shelf_capacity: int | None = Field(default=None, ge=1, le=500)
    bay_id: str | None = Field(default=None, min_length=1, max_length=32)
    aisle: str | None = Field(default=None, max_length=64)
    aisle_distance_m: float | None = Field(default=None, ge=0.0, le=500.0)
    restock_seconds: int | None = Field(default=None, ge=5, le=600)
    hourly_velocity: float | None = Field(default=None, ge=0.1, le=500.0)
    substitute_sku_ids: list[str] | None = Field(default=None)
    scenario_id: ScenarioId = Field(default="sim_lider")


class _DeleteProductInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str = Field(min_length=1, max_length=64, description="Código SKU a eliminar.")
    scenario_id: ScenarioId = Field(default="sim_lider")


class _InventorySnapshotInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId = Field(default="sim_lider")
    search: str | None = Field(
        default=None,
        max_length=80,
        description="Filtro opcional por nombre, SKU, marca o pasillo.",
    )


class _LowStockInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId = Field(default="sim_lider")
    threshold_ratio: float = Field(
        default=0.45,
        ge=0.05,
        le=1.0,
        description="Razón máxima observada/capacidad para considerar stock bajo.",
    )


class _AdjustProductStockInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str = Field(min_length=1, max_length=64)
    observed_shelf_stock: int | None = Field(
        default=None,
        ge=0,
        le=500,
        description="Nuevo stock observado en góndola.",
    )
    backroom_stock: int | None = Field(
        default=None,
        ge=0,
        le=2000,
        description="Nuevo stock disponible en trastienda/bodega.",
    )
    scenario_id: ScenarioId = Field(default="sim_lider")


class _RestockQueueInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId = Field(default="sim_lider")
    only_pending: bool = Field(
        default=True,
        description="Si es true, filtra tareas con unidades por reponer o en curso.",
    )


class _RestockActionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: str = Field(min_length=1, max_length=64)
    scenario_id: ScenarioId = Field(default="sim_lider")


class _ListAlertsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId = Field(default="sim_lider")
    status: Literal[
        "ALL",
        "PENDING_REVIEW",
        "APPROVED_ADJUSTMENT",
        "RETURNED_TO_SHELF",
        "DISMISSED",
    ] = Field(default="PENDING_REVIEW")


class _ResolveAlertInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alert_id: str = Field(min_length=1, max_length=64)
    action: HumanResolutionAction = Field(
        description="MARK_RETURNED, APPROVE_ADJUSTMENT o DISMISS.",
    )
    note: str = Field(default="", max_length=240)
    scenario_id: ScenarioId = Field(default="sim_lider")


class _UpdateSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: ScenarioId = Field(default="sim_lider")
    reconciliation_window_seconds: int | None = Field(default=None, ge=5, le=3600)
    low_confidence_threshold: float | None = Field(default=None, ge=0.05, le=0.99)
    shopper_sim_enabled: bool | None = Field(default=None)


TOOL_INPUT_MODELS: dict[str, type[BaseModel]] = {
    "list_products": _ScenarioInput,
    "get_product": _GetProductInput,
    "create_product": _CreateProductInput,
    "update_product": _UpdateProductInput,
    "delete_product": _DeleteProductInput,
    "get_inventory_snapshot": _InventorySnapshotInput,
    "get_low_stock_products": _LowStockInput,
    "get_active_carts": _ScenarioInput,
    "adjust_product_stock": _AdjustProductStockInput,
    "list_restock_queue": _RestockQueueInput,
    "dispatch_restock": _RestockActionInput,
    "cancel_restock_dispatch": _RestockActionInput,
    "list_alerts": _ListAlertsInput,
    "list_misplaced_items": _ScenarioInput,
    "resolve_alert": _ResolveAlertInput,
    "get_store_metrics": _ScenarioInput,
    "get_metrics_history": _ScenarioInput,
    "get_store_layout": _ScenarioInput,
    "get_store_settings": _ScenarioInput,
    "update_store_settings": _UpdateSettingsInput,
}


def _clean_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    return dict(model_cls.model_json_schema())


def _tool_annotations(spec: McpToolSpec) -> types.ToolAnnotations:
    return types.ToolAnnotations(
        read_only_hint=spec.mode == "read",
        destructive_hint=spec.mode == "delete",
        idempotent_hint=spec.mode == "read",
        open_world_hint=False,
    )


def build_allowed_tools(permissions: McpPermissions) -> list[types.Tool]:
    tools: list[types.Tool] = []
    for spec in MCP_TOOL_SPECS:
        if not is_mcp_tool_allowed(spec, permissions):
            continue
        input_model = TOOL_INPUT_MODELS[spec.name]
        tools.append(
            types.Tool(
                name=spec.name,
                description=spec.description,
                input_schema=_clean_schema(input_model),
                annotations=_tool_annotations(spec),
            )
        )
    return tools


async def _find_product_or_raise(
    runtime: GoodStockRuntime,
    effective_ws: str,
    scenario_id: ScenarioId,
    sku_id: str,
) -> Any:
    products = await runtime.repo.list_products(effective_ws, scenario_id)
    for product in products:
        if product.sku_id == sku_id:
            return product
    raise SkuNotFoundError(sku_id)


async def _handle_list_products(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _ScenarioInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    products = await runtime.repo.list_products(effective_ws, args.scenario_id)
    return {
        "scenario_id": args.scenario_id,
        "count": len(products),
        "products": [item.model_dump(mode="json") for item in products],
    }


async def _handle_get_product(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _GetProductInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    product = await _find_product_or_raise(
        runtime,
        effective_ws,
        args.scenario_id,
        args.sku_id,
    )
    inv_map = await runtime.repo.get_inventory_map(args.scenario_id, effective_ws)
    inv_state = inv_map.get(args.sku_id)
    return {
        "scenario_id": args.scenario_id,
        "product": product.model_dump(mode="json"),
        "inventory": inv_state.model_dump(mode="json") if inv_state is not None else None,
    }


async def _handle_create_product(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _CreateProductInput.model_validate(raw_args)
    request = CreateProductRequest(
        sku_id=args.sku_id,
        name=args.name,
        brand=args.brand,
        category=args.category,
        price_clp=args.price_clp,
        unit_margin_clp=args.unit_margin_clp,
        shelf_capacity=args.shelf_capacity,
        initial_stock=args.initial_stock,
        backroom_stock=args.backroom_stock,
        bay_id=args.bay_id,
        aisle=args.aisle,
        aisle_distance_m=args.aisle_distance_m,
        restock_seconds=args.restock_seconds,
        hourly_velocity=args.hourly_velocity,
        substitute_sku_ids=args.substitute_sku_ids,
        image_url="",
        scenario_id=args.scenario_id,
    )
    result = await runtime.create_product(workspace_id, request)
    return result.model_dump(mode="json")


async def _handle_update_product(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _UpdateProductInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    existing = await _find_product_or_raise(
        runtime,
        effective_ws,
        args.scenario_id,
        args.sku_id,
    )
    request = UpdateProductRequest(
        name=args.name if args.name is not None else existing.name,
        brand=args.brand if args.brand is not None else existing.brand,
        category=args.category if args.category is not None else existing.category,
        price_clp=args.price_clp if args.price_clp is not None else existing.price_clp,
        unit_margin_clp=(
            args.unit_margin_clp
            if args.unit_margin_clp is not None
            else existing.unit_margin_clp
        ),
        shelf_capacity=(
            args.shelf_capacity
            if args.shelf_capacity is not None
            else existing.shelf_capacity
        ),
        bay_id=args.bay_id if args.bay_id is not None else existing.bay_id,
        aisle=args.aisle if args.aisle is not None else existing.aisle,
        aisle_distance_m=(
            args.aisle_distance_m
            if args.aisle_distance_m is not None
            else existing.aisle_distance_m
        ),
        restock_seconds=(
            args.restock_seconds
            if args.restock_seconds is not None
            else existing.restock_seconds
        ),
        hourly_velocity=(
            args.hourly_velocity
            if args.hourly_velocity is not None
            else existing.hourly_velocity
        ),
        substitute_sku_ids=(
            args.substitute_sku_ids
            if args.substitute_sku_ids is not None
            else list(existing.substitute_sku_ids)
        ),
        image_url=existing.image_url,
        observed_shelf_stock=None,
        backroom_stock=None,
        scenario_id=args.scenario_id,
    )
    result = await runtime.update_product(workspace_id, args.sku_id, request)
    return result.model_dump(mode="json")


async def _handle_delete_product(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _DeleteProductInput.model_validate(raw_args)
    result = await runtime.delete_product(workspace_id, args.sku_id, args.scenario_id)
    return result.model_dump(mode="json")


async def _handle_get_inventory_snapshot(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _InventorySnapshotInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    products = await runtime.repo.list_products(effective_ws, args.scenario_id)
    states = await runtime.repo.get_inventory(args.scenario_id, effective_ws)
    products_by_sku = {item.sku_id: item for item in products}
    needle = args.search.strip().lower() if args.search else ""

    rows: list[dict[str, Any]] = []
    for state in states:
        product = products_by_sku.get(state.sku_id)
        if needle:
            haystack = " ".join(
                [
                    state.sku_id,
                    product.name if product is not None else "",
                    product.brand if product is not None else "",
                    product.aisle if product is not None else "",
                ]
            ).lower()
            if needle not in haystack:
                continue
        rows.append(
            {
                "sku_id": state.sku_id,
                "name": product.name if product is not None else state.sku_id,
                "aisle": product.aisle if product is not None else "",
                "shelf_capacity": product.shelf_capacity if product is not None else 0,
                "price_clp": product.price_clp if product is not None else 0,
                **state.model_dump(mode="json"),
            }
        )
    return {
        "scenario_id": args.scenario_id,
        "count": len(rows),
        "items": rows,
    }


async def _handle_get_low_stock_products(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _LowStockInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    products = await runtime.repo.list_products(effective_ws, args.scenario_id)
    states = await runtime.repo.get_inventory(args.scenario_id, effective_ws)
    products_by_sku = {item.sku_id: item for item in products}

    low_items: list[dict[str, Any]] = []
    for state in states:
        product = products_by_sku.get(state.sku_id)
        if product is None or product.shelf_capacity <= 0:
            continue
        ratio = state.observed_shelf_stock / product.shelf_capacity
        if ratio <= args.threshold_ratio:
            low_items.append(
                {
                    "sku_id": product.sku_id,
                    "name": product.name,
                    "aisle": product.aisle,
                    "observed_shelf_stock": state.observed_shelf_stock,
                    "shelf_capacity": product.shelf_capacity,
                    "backroom_stock": state.backroom_stock,
                    "available_online": state.available_online,
                    "fill_ratio": round(ratio, 3),
                }
            )
    low_items.sort(key=lambda item: float(item["fill_ratio"]))
    return {
        "scenario_id": args.scenario_id,
        "threshold_ratio": args.threshold_ratio,
        "count": len(low_items),
        "items": low_items,
    }


async def _handle_get_active_carts(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _ScenarioInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    carts = runtime.shopper_sim.get_active_carts(args.scenario_id, effective_ws)
    return {
        "scenario_id": args.scenario_id,
        "count": len(carts),
        "carts": [cart.model_dump(mode="json") for cart in carts],
    }


async def _handle_adjust_product_stock(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _AdjustProductStockInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    existing = await _find_product_or_raise(
        runtime,
        effective_ws,
        args.scenario_id,
        args.sku_id,
    )
    request = UpdateProductRequest(
        name=existing.name,
        brand=existing.brand,
        category=existing.category,
        price_clp=existing.price_clp,
        unit_margin_clp=existing.unit_margin_clp,
        shelf_capacity=existing.shelf_capacity,
        bay_id=existing.bay_id,
        aisle=existing.aisle,
        aisle_distance_m=existing.aisle_distance_m,
        restock_seconds=existing.restock_seconds,
        hourly_velocity=existing.hourly_velocity,
        substitute_sku_ids=list(existing.substitute_sku_ids),
        image_url=existing.image_url,
        observed_shelf_stock=args.observed_shelf_stock,
        backroom_stock=args.backroom_stock,
        scenario_id=args.scenario_id,
    )
    result = await runtime.update_product(workspace_id, args.sku_id, request)
    return result.model_dump(mode="json")


async def _handle_list_restock_queue(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _RestockQueueInput.model_validate(raw_args)
    tasks = await runtime.get_tasks(workspace_id, args.scenario_id)
    if args.only_pending:
        tasks = [
            task
            for task in tasks
            if task.units_to_restock > 0 or task.assignment_status != "IDLE"
        ]
    return {
        "scenario_id": args.scenario_id,
        "count": len(tasks),
        "tasks": [task.model_dump(mode="json") for task in tasks],
    }


async def _handle_dispatch_restock(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _RestockActionInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    response = await runtime.repo.dispatch_restock(
        args.scenario_id,
        args.sku_id,
        workspace_id=effective_ws,
    )
    await runtime.recompute_and_broadcast(effective_ws, args.scenario_id, "INVENTORY_UPDATED")
    runtime.shopper_sim.schedule_restock_worker(args.scenario_id, args.sku_id, effective_ws)
    return response.model_dump(mode="json")


async def _handle_cancel_restock_dispatch(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _RestockActionInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    await runtime.shopper_sim.cancel_restock_worker(args.scenario_id, args.sku_id, effective_ws)
    response = await runtime.repo.cancel_restock_dispatch(
        args.scenario_id,
        args.sku_id,
        workspace_id=effective_ws,
    )
    await runtime.recompute_and_broadcast(effective_ws, args.scenario_id, "INVENTORY_UPDATED")
    return response.model_dump(mode="json")


async def _handle_list_alerts(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _ListAlertsInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    alerts = await runtime.repo.get_alerts(args.scenario_id, effective_ws)
    if args.status != "ALL":
        target_status: AlertStatus = args.status
        alerts = [alert for alert in alerts if alert.status == target_status]
    return {
        "scenario_id": args.scenario_id,
        "count": len(alerts),
        "alerts": [alert.model_dump(mode="json") for alert in alerts],
    }


async def _handle_list_misplaced_items(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _ScenarioInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    items = await runtime.repo.get_misplaced_items(args.scenario_id, effective_ws)
    return {
        "scenario_id": args.scenario_id,
        "count": len(items),
        "items": [item.model_dump(mode="json") for item in items],
    }


async def _handle_resolve_alert(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _ResolveAlertInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    req = AlertReviewRequest(
        scenario_id=args.scenario_id,
        action=args.action,
        note=args.note,
    )
    alert, state, seq = await runtime.repo.review_alert(
        args.alert_id,
        req,
        workspace_id=effective_ws,
    )
    await runtime.recompute_and_broadcast(effective_ws, args.scenario_id, "ALERT_UPDATED")
    return {
        "alert": alert.model_dump(mode="json"),
        "state": state.model_dump(mode="json"),
        "seq": seq,
    }


async def _handle_get_store_metrics(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _ScenarioInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    metrics = await runtime.repo.get_metrics(args.scenario_id, effective_ws)
    return metrics.model_dump(mode="json")


async def _handle_get_metrics_history(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _ScenarioInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    history = await runtime.repo.get_metrics_history(args.scenario_id, effective_ws)
    return {
        "scenario_id": args.scenario_id,
        "count": len(history),
        "points": [point.model_dump(mode="json") for point in history],
    }


async def _handle_get_store_layout(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _ScenarioInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    products = await runtime.repo.list_products(effective_ws, args.scenario_id)
    bays_skus: dict[str, list[str]] = {}
    for product in products:
        bays_skus.setdefault(product.bay_id, []).append(product.sku_id)

    layout = runtime.anchors.model_dump(mode="json")
    for bay_obj in layout.get("bays", []):
        if isinstance(bay_obj, dict):
            bay_id = str(bay_obj.get("bay_id", ""))
            bay_obj["sku_ids"] = bays_skus.get(bay_id, [])
    return layout


async def _handle_get_store_settings(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _ScenarioInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    settings = await runtime.repo.get_settings(args.scenario_id, effective_ws)
    return settings.model_dump(mode="json")


async def _handle_update_store_settings(
    runtime: GoodStockRuntime,
    workspace_id: str,
    raw_args: dict[str, Any],
) -> dict[str, Any]:
    args = _UpdateSettingsInput.model_validate(raw_args)
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, args.scenario_id)
    current = await runtime.repo.get_settings(args.scenario_id, effective_ws)
    request = UpdateStoreSettingsRequest(
        scenario_id=args.scenario_id,
        reconciliation_window_seconds=(
            args.reconciliation_window_seconds
            if args.reconciliation_window_seconds is not None
            else current.reconciliation_window_seconds
        ),
        low_confidence_threshold=(
            args.low_confidence_threshold
            if args.low_confidence_threshold is not None
            else current.low_confidence_threshold
        ),
        shopper_sim_enabled=(
            args.shopper_sim_enabled
            if args.shopper_sim_enabled is not None
            else current.shopper_sim_enabled
        ),
    )
    updated = await runtime.repo.update_settings(request, workspace_id=effective_ws)
    return updated.model_dump(mode="json")


TOOL_HANDLERS: dict[str, ToolHandler] = {
    "list_products": _handle_list_products,
    "get_product": _handle_get_product,
    "create_product": _handle_create_product,
    "update_product": _handle_update_product,
    "delete_product": _handle_delete_product,
    "get_inventory_snapshot": _handle_get_inventory_snapshot,
    "get_low_stock_products": _handle_get_low_stock_products,
    "get_active_carts": _handle_get_active_carts,
    "adjust_product_stock": _handle_adjust_product_stock,
    "list_restock_queue": _handle_list_restock_queue,
    "dispatch_restock": _handle_dispatch_restock,
    "cancel_restock_dispatch": _handle_cancel_restock_dispatch,
    "list_alerts": _handle_list_alerts,
    "list_misplaced_items": _handle_list_misplaced_items,
    "resolve_alert": _handle_resolve_alert,
    "get_store_metrics": _handle_get_store_metrics,
    "get_metrics_history": _handle_get_metrics_history,
    "get_store_layout": _handle_get_store_layout,
    "get_store_settings": _handle_get_store_settings,
    "update_store_settings": _handle_update_store_settings,
}


def _error_result(message: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)],
        is_error=True,
    )


async def execute_mcp_tool(
    runtime: GoodStockRuntime,
    workspace_id: str,
    permissions: McpPermissions,
    tool_name: str,
    arguments: dict[str, Any] | None,
) -> types.CallToolResult:
    spec = MCP_TOOL_BY_NAME.get(tool_name)
    if spec is None:
        return _error_result(f"La herramienta '{tool_name}' no existe en GoodStock MCP.")
    if not is_mcp_tool_allowed(spec, permissions):
        return _error_result(
            f"Permiso denegado: la herramienta '{tool_name}' está bloqueada "
            "en la configuración MCP actual."
        )
    handler = TOOL_HANDLERS.get(tool_name)
    if handler is None:
        return _error_result(f"No hay manejador registrado para '{tool_name}'.")
    try:
        payload = await handler(runtime, workspace_id, arguments or {})
    except ValidationError as exc:
        return _error_result(f"Parámetros inválidos para '{tool_name}': {exc.errors()}")
    except GoodStockDomainError as exc:
        return _error_result(f"[{exc.error_code}] {exc.message}")
    text = orjson.dumps(payload, option=orjson.OPT_INDENT_2).decode("utf-8")
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=payload,
        is_error=False,
    )
