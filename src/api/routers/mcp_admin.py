from fastapi import APIRouter, Depends

from src.api.dependencies import RuntimeDep, WorkspaceIdDep, require_capability_dep
from src.domain.schemas import (
    ApiErrorResponse,
    McpConfigResponse,
    McpTokenRotatedResponse,
    UpdateMcpConfigRequest,
)

router = APIRouter()


@router.get(
    "/api/mcp/config",
    response_model=McpConfigResponse,
    tags=["mcp"],
    operation_id="get_mcp_config",
    summary="get_workspace_mcp_config",
    description="read_only; returns active MCP toggles, tool summary, and redacted token metadata",
)
async def get_mcp_config(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
) -> McpConfigResponse:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id)
    return await runtime.repo.get_mcp_config(effective_ws)


@router.put(
    "/api/mcp/config",
    response_model=McpConfigResponse,
    tags=["mcp"],
    operation_id="update_mcp_config",
    summary="update_workspace_mcp_config",
    description="mutates:sqlite; persists workspace MCP enabled toggle and module access levels",
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
    },
    dependencies=[Depends(require_capability_dep("mcp:manage"))],
)
async def put_mcp_config(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    payload: UpdateMcpConfigRequest,
) -> McpConfigResponse:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id)
    return await runtime.repo.update_mcp_config(payload, workspace_id=effective_ws)


@router.post(
    "/api/mcp/token",
    response_model=McpTokenRotatedResponse,
    status_code=201,
    tags=["mcp"],
    operation_id="rotate_mcp_token",
    summary="generate_or_rotate_mcp_token",
    description=(
        "mutates:sqlite; creates or replaces the single active MCP Bearer token for workspace"
    ),
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
    },
    dependencies=[Depends(require_capability_dep("mcp:manage"))],
)
async def post_rotate_mcp_token(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
) -> McpTokenRotatedResponse:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id)
    return await runtime.repo.rotate_mcp_token(workspace_id=effective_ws)


@router.delete(
    "/api/mcp/token",
    response_model=McpConfigResponse,
    tags=["mcp"],
    operation_id="revoke_mcp_token",
    summary="revoke_workspace_mcp_token",
    description="mutates:sqlite; revokes active MCP token without altering module permissions",
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
    },
    dependencies=[Depends(require_capability_dep("mcp:manage"))],
)
async def delete_mcp_token(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
) -> McpConfigResponse:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id)
    return await runtime.repo.revoke_mcp_token(workspace_id=effective_ws)
