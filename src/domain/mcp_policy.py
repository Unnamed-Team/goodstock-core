from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type McpAccessLevel = Literal["off", "read", "read_write"]
type McpReadOnlyLevel = Literal["off", "read"]
type McpModuleId = Literal[
    "catalog",
    "inventory",
    "restock",
    "alerts",
    "metrics",
    "store_layout",
    "settings",
]
type McpToolMode = Literal["read", "write", "delete"]


class McpPermissions(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:mcp_workspace_permissions"},
    )

    catalog: McpAccessLevel = Field(
        default="read_write",
        description="enum:McpAccessLevel; catalog_read_and_write",
    )
    allow_catalog_delete: bool = Field(
        default=False,
        description="bool:allow_catalog_delete_via_mcp",
    )
    inventory: McpAccessLevel = Field(
        default="read",
        description="enum:McpAccessLevel; inventory_read_and_stock_adjust",
    )
    restock: McpAccessLevel = Field(
        default="read",
        description="enum:McpAccessLevel; restock_queue_and_dispatch",
    )
    alerts: McpAccessLevel = Field(
        default="read",
        description="enum:McpAccessLevel; alerts_read_and_resolution",
    )
    metrics: McpReadOnlyLevel = Field(
        default="read",
        description="enum:McpReadOnlyLevel; store_metrics_and_history",
    )
    store_layout: McpReadOnlyLevel = Field(
        default="read",
        description="enum:McpReadOnlyLevel; store_aisles_bays_cameras",
    )
    settings: McpAccessLevel = Field(
        default="off",
        description="enum:McpAccessLevel; store_operational_settings",
    )


class McpToolSummary(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"description": "schema:mcp_tool_summary"},
    )

    name: str = Field(description="id:mcp_tool_name")
    module: McpModuleId = Field(description="enum:McpModuleId")
    mode: McpToolMode = Field(description="enum:McpToolMode")
    description: str = Field(description="text:mcp_tool_description")


@dataclass(frozen=True, slots=True)
class McpToolSpec:
    name: str
    module: McpModuleId
    mode: McpToolMode
    description: str


MCP_TOOL_SPECS: tuple[McpToolSpec, ...] = (
    McpToolSpec(
        name="list_products",
        module="catalog",
        mode="read",
        description=(
            "Lista los productos del catálogo con SKU, precio CLP, margen, pasillo, "
            "capacidad y sustitutos."
        ),
    ),
    McpToolSpec(
        name="get_product",
        module="catalog",
        mode="read",
        description=(
            "Obtiene la ficha completa de un producto por su SKU y su estado de "
            "inventario en sala."
        ),
    ),
    McpToolSpec(
        name="create_product",
        module="catalog",
        mode="write",
        description=(
            "Añade un nuevo producto al catálogo de la tienda e inicializa su stock "
            "en sala y bodega."
        ),
    ),
    McpToolSpec(
        name="update_product",
        module="catalog",
        mode="write",
        description=(
            "Modifica nombre, marca, categoría, precio, margen, capacidad o ubicación "
            "de un producto."
        ),
    ),
    McpToolSpec(
        name="delete_product",
        module="catalog",
        mode="delete",
        description="Elimina permanentemente un producto del catálogo y sus registros operativos.",
    ),
    McpToolSpec(
        name="get_inventory_snapshot",
        module="inventory",
        mode="read",
        description=(
            "Consulta el stock actual por SKU: góndola, bodega, carros activos, "
            "dispersos y ATP online."
        ),
    ),
    McpToolSpec(
        name="get_low_stock_products",
        module="inventory",
        mode="read",
        description=(
            "Filtra los productos con stock bajo o quiebre en góndola junto con su "
            "reserva en bodega."
        ),
    ),
    McpToolSpec(
        name="get_active_carts",
        module="inventory",
        mode="read",
        description=(
            "Lista los carros de clientes detectados actualmente en la sala con su "
            "detalle de ítems."
        ),
    ),
    McpToolSpec(
        name="adjust_product_stock",
        module="inventory",
        mode="write",
        description=(
            "Ajusta manualmente el stock observado en góndola y/o reserva en bodega "
            "de un SKU."
        ),
    ),
    McpToolSpec(
        name="list_restock_queue",
        module="restock",
        mode="read",
        description=(
            "Obtiene la cola priorizada de reposiciones con urgencia, unidades "
            "requeridas y CBAR en riesgo."
        ),
    ),
    McpToolSpec(
        name="dispatch_restock",
        module="restock",
        mode="write",
        description="Despacha una reposición desde bodega a góndola para el SKU indicado.",
    ),
    McpToolSpec(
        name="cancel_restock_dispatch",
        module="restock",
        mode="write",
        description="Cancela un despacho de reposición en curso y devuelve el SKU a estado IDLE.",
    ),
    McpToolSpec(
        name="list_alerts",
        module="alerts",
        mode="read",
        description=(
            "Lista las alertas de conciliación (pendientes o resueltas) con tipo, "
            "confianza y detalle."
        ),
    ),
    McpToolSpec(
        name="list_misplaced_items",
        module="alerts",
        mode="read",
        description=(
            "Lista los productos detectados fuera de su góndola original y su estado "
            "de recuperación."
        ),
    ),
    McpToolSpec(
        name="resolve_alert",
        module="alerts",
        mode="write",
        description=(
            "Resuelve una alerta pendiente (MARK_RETURNED, APPROVE_ADJUSTMENT o "
            "DISMISS) con nota opcional."
        ),
    ),
    McpToolSpec(
        name="get_store_metrics",
        module="metrics",
        mode="read",
        description=(
            "Consulta indicadores A/B de la tienda: quiebres ciegos evitados, ingresos "
            "rescatados y reposiciones."
        ),
    ),
    McpToolSpec(
        name="get_metrics_history",
        module="metrics",
        mode="read",
        description="Devuelve la evolución temporal de métricas operativas de la sucursal.",
    ),
    McpToolSpec(
        name="get_store_layout",
        module="store_layout",
        mode="read",
        description=(
            "Devuelve pasillos, bahías, cámaras, origen de bodega y SKUs asignados a "
            "cada ubicación."
        ),
    ),
    McpToolSpec(
        name="get_store_settings",
        module="settings",
        mode="read",
        description=(
            "Consulta ventana de conciliación, umbral de confianza de cámaras y "
            "tráfico automático."
        ),
    ),
    McpToolSpec(
        name="update_store_settings",
        module="settings",
        mode="write",
        description=(
            "Actualiza los parámetros operativos de conciliación y tráfico automático "
            "de la sucursal."
        ),
    ),
)

MCP_TOOL_BY_NAME: dict[str, McpToolSpec] = {spec.name: spec for spec in MCP_TOOL_SPECS}


def default_mcp_permissions() -> McpPermissions:
    return McpPermissions()


def _module_level(permissions: McpPermissions, module: McpModuleId) -> McpAccessLevel:
    if module == "catalog":
        return permissions.catalog
    if module == "inventory":
        return permissions.inventory
    if module == "restock":
        return permissions.restock
    if module == "alerts":
        return permissions.alerts
    if module == "metrics":
        return permissions.metrics
    if module == "store_layout":
        return permissions.store_layout
    return permissions.settings


def is_mcp_tool_allowed(spec: McpToolSpec, permissions: McpPermissions) -> bool:
    if spec.mode == "delete":
        return spec.module == "catalog" and permissions.allow_catalog_delete
    level = _module_level(permissions, spec.module)
    if level == "off":
        return False
    if spec.mode == "read":
        return True
    return level == "read_write"


def summarize_active_mcp_tools(permissions: McpPermissions) -> list[McpToolSummary]:
    return [
        McpToolSummary(
            name=spec.name,
            module=spec.module,
            mode=spec.mode,
            description=spec.description,
        )
        for spec in MCP_TOOL_SPECS
        if is_mcp_tool_allowed(spec, permissions)
    ]
