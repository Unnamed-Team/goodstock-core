from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

import mcp.types as types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from src.api.dependencies import GoodStockRuntime
from src.domain.mcp_policy import McpPermissions
from src.domain.schemas import ApiErrorResponse, McpConfigResponse
from src.mcp.tools import build_allowed_tools, execute_mcp_tool


@dataclass(frozen=True, slots=True)
class McpRequestScope:
    workspace_id: str
    config: McpConfigResponse


_mcp_scope_var: ContextVar[McpRequestScope | None] = ContextVar(
    "goodstock_mcp_request_scope",
    default=None,
)


def _extract_mcp_token(scope: Scope) -> str | None:
    raw_headers = scope.get("headers") or ()
    for key_bytes, val_bytes in raw_headers:
        if bytes(key_bytes).lower() == b"authorization":
            raw_header = bytes(val_bytes).decode("latin-1").strip()
            if raw_header.lower().startswith("bearer "):
                token = str(raw_header[7:]).strip()
                if token:
                    return token
    raw_query_obj = scope.get("query_string", b"")
    raw_query = bytes(raw_query_obj).decode("latin-1") if raw_query_obj else ""
    if raw_query:
        parsed = parse_qs(raw_query)
        token_list = parsed.get("token")
        if token_list:
            candidate = str(token_list[0]).strip()
            if candidate:
                return candidate
    return None


def _available_prompts(permissions: McpPermissions) -> list[types.Prompt]:
    prompts: list[types.Prompt] = []
    if permissions.inventory != "off" or permissions.restock != "off":
        prompts.append(
            types.Prompt(
                name="diagnostico_quiebres",
                description=(
                    "Analiza quiebres inminentes y prioriza acciones de reposición en sala."
                ),
                arguments=[
                    types.PromptArgument(
                        name="scenario_id",
                        description="Escenario objetivo (sim_lider o live_camera).",
                        required=False,
                    )
                ],
            )
        )
    if permissions.alerts != "off":
        prompts.append(
            types.Prompt(
                name="auditoria_alertas",
                description=(
                    "Revisa alertas de conciliación pendientes y productos fuera de góndola."
                ),
                arguments=[],
            )
        )
    if permissions.metrics != "off":
        prompts.append(
            types.Prompt(
                name="resumen_ejecutivo_tienda",
                description=(
                    "Genera un resumen ejecutivo de ventas rescatadas, pérdidas evitadas "
                    "y riesgo actual."
                ),
                arguments=[],
            )
        )
    return prompts


class GoodStockMcpHub:
    def __init__(self, runtime: GoodStockRuntime) -> None:
        self._runtime: GoodStockRuntime = runtime
        self.server: Server[Any] = Server(
            "goodstock-mcp",
            version="1.0.0",
            title="GoodStock Store Operations MCP",
            instructions=(
                "Servidor MCP oficial de GoodStock para consultar y administrar catálogo, "
                "stock en sala y bodega, cola de reposiciones, alertas y métricas."
            ),
            on_list_tools=self._on_list_tools,
            on_call_tool=self._on_call_tool,
            on_list_prompts=self._on_list_prompts,
            on_get_prompt=self._on_get_prompt,
        )
        self.session_manager: StreamableHTTPSessionManager = StreamableHTTPSessionManager(
            app=self.server,
            json_response=True,
            stateless=True,
        )

    async def _on_list_tools(
        self,
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        request_scope = _mcp_scope_var.get()
        if request_scope is None:
            return types.ListToolsResult(tools=[])
        return types.ListToolsResult(
            tools=build_allowed_tools(request_scope.config.permissions)
        )

    async def _on_call_tool(
        self,
        _ctx: ServerRequestContext[Any],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        request_scope = _mcp_scope_var.get()
        if request_scope is None:
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text="No hay contexto autenticado de tienda para ejecutar la herramienta.",
                    )
                ],
                is_error=True,
            )
        return await execute_mcp_tool(
            runtime=self._runtime,
            workspace_id=request_scope.workspace_id,
            permissions=request_scope.config.permissions,
            tool_name=params.name,
            arguments=params.arguments,
        )

    async def _on_list_prompts(
        self,
        _ctx: ServerRequestContext[Any],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListPromptsResult:
        request_scope = _mcp_scope_var.get()
        if request_scope is None:
            return types.ListPromptsResult(prompts=[])
        return types.ListPromptsResult(
            prompts=_available_prompts(request_scope.config.permissions)
        )

    async def _on_get_prompt(
        self,
        _ctx: ServerRequestContext[Any],
        params: types.GetPromptRequestParams,
    ) -> types.GetPromptResult:
        scenario = "sim_lider"
        if params.arguments and "scenario_id" in params.arguments:
            scenario = params.arguments["scenario_id"]
        prompt_texts: dict[str, str] = {
            "diagnostico_quiebres": (
                f"Usa get_low_stock_products y list_restock_queue para el escenario '{scenario}'. "
                "Resume los 5 SKUs más urgentes, cuánto hay en bodega y el riesgo comercial (CBAR)."
            ),
            "auditoria_alertas": (
                "Usa list_alerts y list_misplaced_items para identificar diferencias abiertas "
                "entre góndola y sistema, explicando cada caso por pasillo."
            ),
            "resumen_ejecutivo_tienda": (
                "Usa get_store_metrics, get_metrics_history y list_restock_queue para elaborar un "
                "reporte breve de ingresos rescatados, quiebres evitados y focos críticos."
            ),
        }
        prompt_body = prompt_texts.get(
            params.name,
            (
                "Consulta los recursos y herramientas disponibles de GoodStock para "
                "ayudar al Supervisor."
            ),
        )
        return types.GetPromptResult(
            description=f"Prompt operativo: {params.name}",
            messages=[
                types.PromptMessage(
                    role="user",
                    content=types.TextContent(type="text", text=prompt_body),
                )
            ],
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        raw_token = _extract_mcp_token(scope)
        if raw_token is None:
            err = ApiErrorResponse(
                error_code="MCP_UNAUTHORIZED",
                message="Falta el token MCP. Envía Authorization: Bearer <token> o ?token=<token>.",
            )
            await JSONResponse(err.model_dump(mode="json"), status_code=401)(
                scope,
                receive,
                send,
            )
            return

        record_usage = str(scope.get("method", "GET")).upper() == "POST"
        auth = await self._runtime.repo.authenticate_mcp_token(
            raw_token,
            record_usage=record_usage,
        )
        if auth is None:
            err = ApiErrorResponse(
                error_code="MCP_UNAUTHORIZED",
                message="El token MCP es inválido, expiró o fue revocado.",
            )
            await JSONResponse(err.model_dump(mode="json"), status_code=401)(
                scope,
                receive,
                send,
            )
            return

        workspace_id, config = auth
        if not config.enabled:
            err = ApiErrorResponse(
                error_code="MCP_DISABLED",
                message="El servidor MCP de esta tienda está en pausa.",
            )
            await JSONResponse(err.model_dump(mode="json"), status_code=403)(
                scope,
                receive,
                send,
            )
            return

        await self._runtime.ensure_workspace_ready(workspace_id)
        ctx_token = _mcp_scope_var.set(
            McpRequestScope(workspace_id=workspace_id, config=config)
        )
        try:
            await self.session_manager.handle_request(scope, receive, send)
        finally:
            _mcp_scope_var.reset(ctx_token)
