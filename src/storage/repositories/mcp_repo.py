import hashlib
import secrets

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import DEFAULT_WORKSPACE_ID
from src.domain.mcp_policy import default_mcp_permissions, summarize_active_mcp_tools
from src.domain.schemas import McpConfigResponse, McpTokenRotatedResponse, UpdateMcpConfigRequest
from src.storage.models import McpWorkspaceConfigRow


def hash_mcp_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_mcp_token() -> tuple[str, str, str]:
    raw_token = f"gsk_{secrets.token_urlsafe(32)}"
    token_hash = hash_mcp_token(raw_token)
    token_prefix = f"{raw_token[:12]}..."
    return raw_token, token_hash, token_prefix


class McpRepository:
    def default_config(self, workspace_id: str) -> McpConfigResponse:
        permissions = default_mcp_permissions()
        return McpConfigResponse(
            workspace_id=workspace_id,
            enabled=True,
            has_token=False,
            token_prefix=None,
            token_created_at_ms=None,
            last_used_at_ms=None,
            total_calls=0,
            permissions=permissions,
            active_tools=summarize_active_mcp_tools(permissions),
            updated_at_ms=0,
        )

    async def seed_config(
        self,
        session: AsyncSession,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        default_json = default_mcp_permissions().model_dump_json()
        await session.execute(
            sqlite_insert(McpWorkspaceConfigRow)
            .values(
                workspace_id=workspace_id,
                enabled=True,
                token_hash=None,
                token_prefix=None,
                token_created_at_ms=None,
                last_used_at_ms=None,
                total_calls=0,
                permissions_json=default_json,
                updated_at_ms=now_ms,
            )
            .on_conflict_do_nothing(index_elements=[McpWorkspaceConfigRow.workspace_id])
        )

    async def get_config(
        self,
        session: AsyncSession,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> McpConfigResponse:
        row = await session.get(McpWorkspaceConfigRow, workspace_id)
        if row is None:
            return self.default_config(workspace_id)
        return row.to_schema()

    async def update_config(
        self,
        session: AsyncSession,
        request: UpdateMcpConfigRequest,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> McpConfigResponse:
        permissions_json = request.permissions.model_dump_json()
        stmt = sqlite_insert(McpWorkspaceConfigRow).values(
            workspace_id=workspace_id,
            enabled=request.enabled,
            token_hash=None,
            token_prefix=None,
            token_created_at_ms=None,
            last_used_at_ms=None,
            total_calls=0,
            permissions_json=permissions_json,
            updated_at_ms=now_ms,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[McpWorkspaceConfigRow.workspace_id],
            set_={
                "enabled": stmt.excluded.enabled,
                "permissions_json": stmt.excluded.permissions_json,
                "updated_at_ms": stmt.excluded.updated_at_ms,
            },
        )
        await session.execute(stmt)
        row = await session.get(McpWorkspaceConfigRow, workspace_id)
        assert row is not None
        return row.to_schema()

    async def rotate_token(
        self,
        session: AsyncSession,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> McpTokenRotatedResponse:
        raw_token, token_hash, token_prefix = generate_mcp_token()
        default_json = default_mcp_permissions().model_dump_json()
        stmt = sqlite_insert(McpWorkspaceConfigRow).values(
            workspace_id=workspace_id,
            enabled=True,
            token_hash=token_hash,
            token_prefix=token_prefix,
            token_created_at_ms=now_ms,
            last_used_at_ms=None,
            total_calls=0,
            permissions_json=default_json,
            updated_at_ms=now_ms,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[McpWorkspaceConfigRow.workspace_id],
            set_={
                "enabled": True,
                "token_hash": stmt.excluded.token_hash,
                "token_prefix": stmt.excluded.token_prefix,
                "token_created_at_ms": stmt.excluded.token_created_at_ms,
                "updated_at_ms": stmt.excluded.updated_at_ms,
            },
        )
        await session.execute(stmt)
        row = await session.get(McpWorkspaceConfigRow, workspace_id)
        assert row is not None
        return McpTokenRotatedResponse(token=raw_token, config=row.to_schema())

    async def revoke_token(
        self,
        session: AsyncSession,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> McpConfigResponse:
        row = await session.get(McpWorkspaceConfigRow, workspace_id)
        if row is None:
            return self.default_config(workspace_id)
        row.token_hash = None
        row.token_prefix = None
        row.token_created_at_ms = None
        row.updated_at_ms = now_ms
        await session.flush()
        return row.to_schema()

    async def find_by_token(
        self,
        session: AsyncSession,
        raw_token: str,
        now_ms: int,
        *,
        record_usage: bool = False,
    ) -> tuple[str, McpConfigResponse] | None:
        cleaned = raw_token.strip()
        if not cleaned:
            return None
        digest = hash_mcp_token(cleaned)
        row = (
            await session.execute(
                select(McpWorkspaceConfigRow).where(McpWorkspaceConfigRow.token_hash == digest)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        if record_usage and bool(row.enabled):
            row.last_used_at_ms = now_ms
            row.total_calls = int(row.total_calls) + 1
            await session.flush()
        return (row.workspace_id, row.to_schema())
