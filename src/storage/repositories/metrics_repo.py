from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import DEFAULT_WORKSPACE_ID
from src.domain.schemas import MetricsHistoryPoint
from src.gen.contracts import ABMetrics, ScenarioId
from src.storage.models import AbMetricsRow, MetricsHistoryRow


class MetricsRepository:
    @staticmethod
    def default_metrics(scenario_id: ScenarioId) -> ABMetrics:
        return ABMetrics(
            scenario_id=scenario_id,
            erp_blind_stockouts=0,
            erp_lost_revenue_clp=0,
            goodstock_rescued_sales=0,
            goodstock_rescued_revenue_clp=0,
            prevented_online_oversells=0,
            completed_restocks=0,
            engine_latency_ms=0.0,
        )

    async def seed_scenario(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        await session.execute(
            sqlite_insert(AbMetricsRow)
            .values(workspace_id=workspace_id, scenario_id=scenario_id)
            .on_conflict_do_nothing(
                index_elements=[AbMetricsRow.workspace_id, AbMetricsRow.scenario_id]
            )
        )

    async def load_metrics(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> ABMetrics:
        row = await session.get(AbMetricsRow, (workspace_id, scenario_id))
        if row is None:
            return self.default_metrics(scenario_id)
        return row.to_contract()

    async def increment(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        *,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
        completed_restocks: int = 0,
        erp_blind_stockouts: int = 0,
        erp_lost_revenue_clp: int = 0,
        prevented_online_oversells: int = 0,
        goodstock_rescued_sales: int = 0,
        goodstock_rescued_revenue_clp: int = 0,
    ) -> ABMetrics:
        row = await session.get(AbMetricsRow, (workspace_id, scenario_id))
        if row is None:
            row = AbMetricsRow(workspace_id=workspace_id, scenario_id=scenario_id)
            session.add(row)
        row.completed_restocks += completed_restocks
        row.erp_blind_stockouts += erp_blind_stockouts
        row.erp_lost_revenue_clp += erp_lost_revenue_clp
        row.prevented_online_oversells += prevented_online_oversells
        row.goodstock_rescued_sales += goodstock_rescued_sales
        row.goodstock_rescued_revenue_clp += goodstock_rescued_revenue_clp
        await session.flush()
        return row.to_contract()

    async def update_engine_latency(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        engine_latency_ms: float,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        row = await session.get(AbMetricsRow, (workspace_id, scenario_id))
        if row is None:
            row = AbMetricsRow(workspace_id=workspace_id, scenario_id=scenario_id)
            session.add(row)
        row.engine_latency_ms = max(0.0, float(engine_latency_ms))

    async def list_history(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> list[MetricsHistoryPoint]:
        stmt = (
            select(MetricsHistoryRow)
            .where(
                MetricsHistoryRow.workspace_id == workspace_id,
                MetricsHistoryRow.scenario_id == scenario_id,
            )
            .order_by(MetricsHistoryRow.id.desc())
            .limit(60)
        )
        rows = (await session.execute(stmt)).scalars().all()
        return [row.to_schema() for row in reversed(rows)]

    async def record_snapshot(
        self,
        session: AsyncSession,
        scenario_id: ScenarioId,
        seq: int,
        total_cbar_clp: int,
        now_ms: int,
        workspace_id: str = DEFAULT_WORKSPACE_ID,
    ) -> None:
        latest_seq_stmt = (
            select(MetricsHistoryRow.seq)
            .where(
                MetricsHistoryRow.workspace_id == workspace_id,
                MetricsHistoryRow.scenario_id == scenario_id,
            )
            .order_by(MetricsHistoryRow.id.desc())
            .limit(1)
        )
        latest_seq = (await session.execute(latest_seq_stmt)).scalar_one_or_none()
        if latest_seq == seq:
            return

        metrics = await self.load_metrics(session, scenario_id, workspace_id)
        session.add(
            MetricsHistoryRow(
                workspace_id=workspace_id,
                scenario_id=scenario_id,
                seq=seq,
                ts_ms=now_ms,
                erp_blind_stockouts=metrics.erp_blind_stockouts,
                erp_lost_revenue_clp=metrics.erp_lost_revenue_clp,
                goodstock_rescued_revenue_clp=metrics.goodstock_rescued_revenue_clp,
                completed_restocks=metrics.completed_restocks,
                total_cbar_clp=max(0, total_cbar_clp),
            )
        )
        await session.flush()

        keep_ids_stmt = (
            select(MetricsHistoryRow.id)
            .where(
                MetricsHistoryRow.workspace_id == workspace_id,
                MetricsHistoryRow.scenario_id == scenario_id,
            )
            .order_by(MetricsHistoryRow.id.desc())
            .limit(60)
        )
        await session.execute(
            delete(MetricsHistoryRow).where(
                MetricsHistoryRow.workspace_id == workspace_id,
                MetricsHistoryRow.scenario_id == scenario_id,
                MetricsHistoryRow.id.not_in(keep_ids_stmt),
            )
        )
