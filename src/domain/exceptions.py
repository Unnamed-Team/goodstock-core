from src.domain.permissions import (
    CAPABILITY_LABELS,
    OperatorAccessState,
    OperatorCapability,
    OperatorRole,
)


class GoodStockDomainError(Exception):
    error_code: str
    status_code: int
    message: str
    details: dict[str, str | int | float]

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        status_code: int,
        details: dict[str, str | int | float] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code
        self.message = message
        self.details = dict(details) if details is not None else {}


class InsufficientOnlineStockError(GoodStockDomainError):
    sku_id: str
    requested: int
    available: int

    def __init__(
        self,
        sku_id: str,
        requested: int,
        available: int,
        message: str | None = None,
    ) -> None:
        resolved_message = (
            message
            if message is not None
            else (
                f"No queda stock suficiente: solicitado {requested}, "
                f"disponible {available}."
            )
        )
        super().__init__(
            resolved_message,
            error_code="INSUFFICIENT_ONLINE_STOCK",
            status_code=409,
            details={
                "sku_id": sku_id,
                "requested": requested,
                "available": available,
            },
        )
        self.sku_id = sku_id
        self.requested = requested
        self.available = available


class InvalidStateTransitionError(GoodStockDomainError):
    def __init__(
        self,
        message: str,
        details: dict[str, str | int | float] | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code="INVALID_STATE_TRANSITION",
            status_code=422,
            details=details,
        )


class SkuNotFoundError(GoodStockDomainError):
    sku_id: str

    def __init__(
        self,
        sku_id: str = "",
        message: str | None = None,
        details: dict[str, str | int | float] | None = None,
    ) -> None:
        is_free_text = " " in sku_id
        merged_details: dict[str, str | int | float] = {}
        if sku_id and not is_free_text:
            merged_details["sku_id"] = sku_id
        if details is not None:
            merged_details.update(details)
        if message is not None:
            resolved_message = message
        elif is_free_text:
            resolved_message = sku_id
        elif sku_id:
            resolved_message = "No se encontró el producto solicitado."
        else:
            resolved_message = "No se encontró el producto solicitado."
        super().__init__(
            resolved_message,
            error_code="SKU_NOT_FOUND",
            status_code=404,
            details=merged_details,
        )
        raw_sku = merged_details.get("sku_id", "" if is_free_text else sku_id)
        self.sku_id = str(raw_sku)


class AlertNotFoundError(GoodStockDomainError):
    alert_id: str

    def __init__(
        self,
        alert_id: str = "",
        message: str | None = None,
        details: dict[str, str | int | float] | None = None,
    ) -> None:
        is_free_text = " " in alert_id
        merged_details: dict[str, str | int | float] = {}
        if alert_id and not is_free_text:
            merged_details["alert_id"] = alert_id
        if details is not None:
            merged_details.update(details)
        if message is not None:
            resolved_message = message
        elif is_free_text:
            resolved_message = alert_id
        elif alert_id:
            resolved_message = "No se encontró la alerta solicitada."
        else:
            resolved_message = "No se encontró la alerta solicitada."
        super().__init__(
            resolved_message,
            error_code="ALERT_NOT_FOUND",
            status_code=404,
            details=merged_details,
        )
        raw_alert = merged_details.get("alert_id", "" if is_free_text else alert_id)
        self.alert_id = str(raw_alert)


class AlertAlreadyResolvedError(GoodStockDomainError):
    alert_id: str

    def __init__(
        self,
        alert_id: str = "",
        message: str | None = None,
        details: dict[str, str | int | float] | None = None,
    ) -> None:
        is_free_text = " " in alert_id
        merged_details: dict[str, str | int | float] = {}
        if alert_id and not is_free_text:
            merged_details["alert_id"] = alert_id
        if details is not None:
            merged_details.update(details)
        if message is not None:
            resolved_message = message
        elif is_free_text:
            resolved_message = alert_id
        elif alert_id:
            resolved_message = "Esta alerta ya fue resuelta."
        else:
            resolved_message = "Esta alerta ya fue resuelta."
        super().__init__(
            resolved_message,
            error_code="ALERT_ALREADY_RESOLVED",
            status_code=409,
            details=merged_details,
        )
        raw_alert = merged_details.get("alert_id", "" if is_free_text else alert_id)
        self.alert_id = str(raw_alert)


class ScenarioNotFoundError(GoodStockDomainError):
    scenario_id: str

    def __init__(
        self,
        scenario_id: str = "",
        message: str | None = None,
        details: dict[str, str | int | float] | None = None,
    ) -> None:
        is_free_text = " " in scenario_id
        merged_details: dict[str, str | int | float] = {}
        if scenario_id and not is_free_text:
            merged_details["scenario_id"] = scenario_id
        if details is not None:
            merged_details.update(details)
        if message is not None:
            resolved_message = message
        elif is_free_text:
            resolved_message = scenario_id
        elif scenario_id:
            resolved_message = "La tienda o vista solicitada no está disponible."
        else:
            resolved_message = "La tienda o vista solicitada no está disponible."
        super().__init__(
            resolved_message,
            error_code="SCENARIO_NOT_FOUND",
            status_code=404,
            details=merged_details,
        )
        raw_scenario = merged_details.get("scenario_id", "" if is_free_text else scenario_id)
        self.scenario_id = str(raw_scenario)


class InvalidWorkspaceIdError(GoodStockDomainError):
    workspace_id: str

    def __init__(self, workspace_id: str) -> None:
        super().__init__(
            "El identificador de sesión de trabajo no es válido.",
            error_code="INVALID_WORKSPACE_ID",
            status_code=422,
            details={"workspace_id": workspace_id[:64]},
        )
        self.workspace_id = workspace_id


class DuplicateSkuError(GoodStockDomainError):
    sku_id: str

    def __init__(self, sku_id: str) -> None:
        super().__init__(
            f"Ya existe un producto con el SKU {sku_id}.",
            error_code="DUPLICATE_SKU",
            status_code=409,
            details={"sku_id": sku_id},
        )
        self.sku_id = sku_id


class InvalidMediaUploadError(GoodStockDomainError):
    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(
            message,
            error_code="INVALID_MEDIA_UPLOAD",
            status_code=status_code,
        )


class InsufficientRolePermissionError(GoodStockDomainError):
    capability: OperatorCapability
    current_role: OperatorRole
    access_state: OperatorAccessState

    def __init__(
        self,
        capability: OperatorCapability,
        current_role: OperatorRole,
        access_state: OperatorAccessState,
    ) -> None:
        action_label = CAPABILITY_LABELS.get(capability, capability)
        if access_state == "SHIFT_PAUSED":
            message = (
                f"El turno está en pausa y no permite {action_label}. "
                "Reanuda tu turno en Sesión para continuar."
            )
        else:
            message = f"El rol Reponedor no tiene permiso para {action_label}."
        super().__init__(
            message,
            error_code="FORBIDDEN_ROLE_ACTION",
            status_code=403,
            details={
                "capability": capability,
                "current_role": current_role,
                "access_state": access_state,
            },
        )
        self.capability = capability
        self.current_role = current_role
        self.access_state = access_state


class McpUnauthorizedError(GoodStockDomainError):
    def __init__(
        self,
        message: str = "Token de acceso MCP inválido o ausente.",
    ) -> None:
        super().__init__(
            message,
            error_code="MCP_UNAUTHORIZED",
            status_code=401,
        )


class McpDisabledError(GoodStockDomainError):
    def __init__(
        self,
        message: str = "El servidor MCP de esta tienda se encuentra en pausa.",
    ) -> None:
        super().__init__(
            message,
            error_code="MCP_DISABLED",
            status_code=403,
        )
