from fastapi import APIRouter

from src.api.dependencies import RuntimeDep
from src.domain.schemas import WorkspaceSessionResponse

router = APIRouter()


@router.post(
    "/api/workspaces",
    response_model=WorkspaceSessionResponse,
    tags=["session"],
    operation_id="create_workspace_session",
    summary="create_anonymous_workspace_session",
    description="mutates:sqlite+ram; provisions an isolated anonymous simulation workspace",
)
async def create_workspace(runtime: RuntimeDep) -> WorkspaceSessionResponse:
    return await runtime.create_workspace()
