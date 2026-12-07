from typing import Annotated

from fastapi import APIRouter, Depends, File, Path, UploadFile
from starlette.responses import FileResponse

from src.api.dependencies import RuntimeDep, WorkspaceIdDep, require_capability_dep
from src.domain.exceptions import SkuNotFoundError
from src.domain.schemas import ApiErrorResponse, ProductImageUploadResponse

router = APIRouter()


@router.post(
    "/api/media/products",
    response_model=ProductImageUploadResponse,
    tags=["inventory"],
    operation_id="upload_product_image",
    summary="upload_workspace_product_image",
    description="mutates:volume_media; stores validated WebP/PNG/JPEG scoped to workspace",
    responses={
        403: {
            "model": ApiErrorResponse,
            "description": "error_code:FORBIDDEN_ROLE_ACTION",
        },
        413: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_MEDIA_UPLOAD",
        },
        422: {
            "model": ApiErrorResponse,
            "description": "error_code:INVALID_MEDIA_UPLOAD|VALIDATION_ERROR",
        },
    },
    dependencies=[Depends(require_capability_dep("catalog:upload_media"))],
)
async def upload_product_image(
    runtime: RuntimeDep,
    workspace_id: WorkspaceIdDep,
    file: Annotated[UploadFile, File(description="binary:product_image_file")],
) -> ProductImageUploadResponse:
    effective_ws = await runtime.ensure_workspace_ready(workspace_id, "sim_lider")
    raw_bytes = await file.read()
    image_url, content_type, size_bytes = runtime.media_storage.save_product_image(
        effective_ws,
        raw_bytes,
        file.content_type,
    )
    return ProductImageUploadResponse(
        image_url=image_url,
        content_type=content_type,
        size_bytes=size_bytes,
    )


@router.get(
    "/api/media/products/{workspace_id}/{filename}",
    tags=["inventory"],
    operation_id="get_product_media_file",
    summary="serve_workspace_product_image",
    description="read_only; serves persisted uploaded product image with immutable cache",
    responses={
        404: {
            "model": ApiErrorResponse,
            "description": "error_code:SKU_NOT_FOUND",
        },
    },
)
async def get_product_media_file(
    runtime: RuntimeDep,
    workspace_id: Annotated[str, Path(min_length=1, max_length=64)],
    filename: Annotated[str, Path(min_length=1, max_length=80)],
) -> FileResponse:
    resolved = runtime.media_storage.resolve_product_image(workspace_id, filename)
    if resolved is None:
        raise SkuNotFoundError(message="La imagen solicitada no existe.")
    file_path, media_type = resolved
    return FileResponse(
        path=file_path,
        media_type=media_type,
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )
