from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import DEFAULT_WORKSPACE_ID
from src.domain.exceptions import AlertNotFoundError
from src.domain.state_machine import build_expired_window_alert
from src.gen.contracts import ProductSpec, ReconciliationAlert, ScenarioId
from src.storage.models import AlertRow, PendingRemovalLotRow


class AlertsRepository:
    async def list_alerts(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[ReconciliationAlert]:
        stmt = (
            select(AlertRow)
            .where(
                AlertRow.workspace_id == workspace_id,
                AlertRow.scenario_id == scenario_id,
            )
            .order_by(AlertRow.created_at_ms.desc(), AlertRow.alert_id.desc())
        )
        rows = (await session.execute(stmt)).scalars().all()
        return [row.to_contract() for row in rows]

    async def insert_alert(
        self,
        session: AsyncSession,
        alert: ReconciliationAlert,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        session.add(
            AlertRow(
                workspace_id=workspace_id,
                alert_id=alert.alert_id,
                scenario_id=alert.scenario_id,
                sku_id=alert.sku_id,
                product_name=alert.product_name,
                bay_id=alert.bay_id,
                alert_kind=alert.alert_kind,
                status=alert.status,
                quantity=alert.quantity,
                confidence=alert.confidence,
                message=alert.message,
                created_at_ms=alert.created_at_ms,
                resolved_at_ms=alert.resolved_at_ms,
                resolution_note=alert.resolution_note,
            )
        )

    async def require_alert(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        alert_id: str,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> AlertRow:
        stmt = select(AlertRow).where(
            AlertRow.workspace_id == workspace_id,
            AlertRow.alert_id == alert_id,
            AlertRow.scenario_id == scenario_id,
        )
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None:
            raise AlertNotFoundError(alert_id)
        return row

    async def sweep_expired_lots(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        products_by_sku: dict[str, ProductSpec],
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[ReconciliationAlert]:
        stmt = (
            select(PendingRemovalLotRow)
            .where(
                PendingRemovalLotRow.workspace_id == workspace_id,
                PendingRemovalLotRow.scenario_id == scenario_id,
                PendingRemovalLotRow.expires_at_ms <= now_ms,
                PendingRemovalLotRow.remaining_qty > 0,
                PendingRemovalLotRow.alerted == 0,
            )
            .order_by(PendingRemovalLotRow.created_at_ms.asc(), PendingRemovalLotRow.lot_id.asc())
        )
        rows = (await session.execute(stmt)).scalars().all()
        if not rows:
            return []

        created_alerts: list[ReconciliationAlert] = []
        for row in rows:
            product = products_by_sku.get(row.sku_id)
            if product is None:
                continue
            row.alerted = 1
            alert = build_expired_window_alert(
                scenario_id=scenario_id,
                product=product,
                alert_id=f"alert:{uuid4().hex[:12]}",
                quantity=row.remaining_qty,
                confidence=row.confidence,
                now_ms=now_ms,
            )
            await self.insert_alert(session, alert, workspace_id)
            created_alerts.append(alert)
        return created_alerts
