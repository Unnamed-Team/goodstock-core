from collections.abc import Mapping
from typing import Literal

from src.gen.contracts import HumanResolutionAction

type OperatorRole = Literal["SUPERVISOR", "RESTOCKER"]
type OperatorAccessState = Literal["SUPERVISOR_ACTIVE", "RESTOCKER_ACTIVE", "SHIFT_PAUSED"]
type OperatorCapability = Literal[
    "restock:dispatch",
    "alerts:confirm_return",
    "alerts:approve_adjustment",
    "alerts:dismiss",
    "catalog:create",
    "catalog:update",
    "catalog:delete",
    "catalog:upload_media",
    "settings:update",
    "scenarios:simulate",
    "scenarios:reset",
    "session:edit_store",
    "mcp:manage",
]

ALL_CAPABILITIES: tuple[OperatorCapability, ...] = (
    "restock:dispatch",
    "alerts:confirm_return",
    "alerts:approve_adjustment",
    "alerts:dismiss",
    "catalog:create",
    "catalog:update",
    "catalog:delete",
    "catalog:upload_media",
    "settings:update",
    "scenarios:simulate",
    "scenarios:reset",
    "session:edit_store",
    "mcp:manage",
)

CAPABILITIES_BY_STATE: Mapping[OperatorAccessState, tuple[OperatorCapability, ...]] = {
    "SUPERVISOR_ACTIVE": ALL_CAPABILITIES,
    "RESTOCKER_ACTIVE": ("restock:dispatch", "alerts:confirm_return"),
    "SHIFT_PAUSED": (),
}

CAPABILITY_LABELS: Mapping[OperatorCapability, str] = {
    "restock:dispatch": "despachar o cancelar reposiciones",
    "alerts:confirm_return": "confirmar retorno de productos a góndola",
    "alerts:approve_adjustment": "aprobar ajustes contables en alertas",
    "alerts:dismiss": "descartar alertas de inventario",
    "catalog:create": "añadir nuevos productos al catálogo",
    "catalog:update": "editar productos o ajustar stock manual",
    "catalog:delete": "eliminar productos del catálogo",
    "catalog:upload_media": "subir o actualizar imágenes de productos",
    "settings:update": "modificar ajustes operativos de la sucursal",
    "scenarios:simulate": "ejecutar simulaciones operativas",
    "scenarios:reset": "restablecer la tienda de prueba",
    "session:edit_store": "modificar el nombre de la sucursal",
    "mcp:manage": "administrar el servidor MCP y los tokens de acceso",
}


def resolve_access_state(role: OperatorRole, active: bool) -> OperatorAccessState:
    if not active:
        return "SHIFT_PAUSED"
    if role == "RESTOCKER":
        return "RESTOCKER_ACTIVE"
    return "SUPERVISOR_ACTIVE"


def resolve_capabilities(role: OperatorRole, active: bool) -> list[OperatorCapability]:
    state = resolve_access_state(role, active)
    return list(CAPABILITIES_BY_STATE[state])


def has_capability_for_state(
    role: OperatorRole,
    active: bool,
    capability: OperatorCapability,
) -> bool:
    state = resolve_access_state(role, active)
    return capability in CAPABILITIES_BY_STATE[state]


def capability_for_alert_action(action: HumanResolutionAction) -> OperatorCapability:
    if action == "MARK_RETURNED":
        return "alerts:confirm_return"
    if action == "APPROVE_ADJUSTMENT":
        return "alerts:approve_adjustment"
    return "alerts:dismiss"
